"""Serve prepared Moving Out sessions and store annotation edits."""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import re
import shutil
import tempfile
import threading
from email.parser import BytesParser
from email.policy import default as email_policy
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, urlparse

from .manifest import (
    DEFAULT_ACTION_WINDOW_TAIL_S,
    _conversations_from_sentences,
    _metadata_action_level,
    _normalize_action_episodes,
    _normalize_action_window,
    _normalize_conversations,
    _normalize_dependency_relations,
    _normalize_follow_label,
    _normalize_manifest_schema,
    _normalize_sentence_entry,
    _paragraphs_from_conversations,
    _sentence_end,
    _sentence_start,
    _sentences_from_paragraphs,
    atomic_write_manifest,
    read_manifest,
)
from .observation_mode import normalize_observation_mode
from .prepared import inspect_session
from .range_static_files import ByteRangeStaticFileMixin

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DATA = REPO_ROOT / "sample_data"
SAVED_DATASETS = REPO_ROOT / "saved_datasets"
EVAL_DATA = REPO_ROOT / "eval_data"
REQUIRED_SUFFIXES = ("_speech.json", "_labeled.json", "_full_replay.mp4", "_partial_replay.mp4")
SESSION_STEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
MAX_UPLOAD_BYTES = int(os.environ.get("WEB_VIZ_MAX_UPLOAD_MB", "128")) * 1024 * 1024
SESSION_IMPORT_LOCK = threading.Lock()
log = logging.getLogger(__name__)

def _session_stem_from_manifest_path(manifest_path: Path) -> str:
    """Canonical session id from any manifest path (e.g. *_speech.json, *_labeled.json, *_labeled_labeled...).

    Strips repeated ``_labeled`` suffixes (buggy legacy filenames) then optional ``_speech``.
    """
    name = manifest_path.stem
    while name.endswith("_labeled"):
        name = name[: -len("_labeled")]
    if name.endswith("_speech"):
        name = name[: -len("_speech")]
    return name

def _is_path_under(path: Path, directory: Path) -> bool:
    """True if ``path`` is inside ``directory`` (resolved)."""
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except ValueError:
        return False

def _session_dir(stem: str) -> Path:
    return SAVED_DATASETS / stem

def _session_file(stem: str, suffix: str) -> Path:
    return _session_dir(stem) / f"{stem}{suffix}"

def _speech_path_for_stem(stem: str) -> Path:
    return _session_file(stem, "_speech.json")

def _labeled_path_for_stem(stem: str) -> Path:
    return _session_file(stem, "_labeled.json")

def _alignment_key(time_range: list[Any], speaker: str, text: str) -> str:
    """Stable sentence key; must match web `makeSentenceKeyForEdit` and prior make_key logic."""
    start = float(time_range[0]) if time_range else 0.0
    end = float(time_range[1]) if len(time_range) > 1 else start
    text_preview = (text or "")[:30]
    return f"{start:.2f}_{end:.2f}_{speaker}_{text_preview}"

def _normalize_manifest_file(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    normalized = _normalize_manifest_schema(raw)
    new_text = json.dumps(normalized, indent=2, ensure_ascii=False) + "\n"
    if path.read_text(encoding="utf-8") != new_text:
        path.write_text(new_text, encoding="utf-8")
    return normalized

def _write_labeled_manifest(stem: str, data: dict[str, Any]) -> Path:
    return atomic_write_manifest(_labeled_path_for_stem(stem), data, normalize=True)

def _load_manifest_for_edit(manifest_path: Path) -> dict[str, Any]:
    """Load labeled manifest if it exists, otherwise the session speech manifest.

    Handles both schema v1 (segments) and v2 (paragraphs). If no paragraphs exist,
    converts from segments/speech_annotations structure.
    """
    stem = _session_stem_from_manifest_path(manifest_path)
    labeled = _labeled_path_for_stem(stem)
    if labeled.is_file():
        path = labeled
    else:
        speech = _speech_path_for_stem(stem)
        path = speech if speech.is_file() else manifest_path
    return _normalize_manifest_schema(json.loads(path.read_text(encoding="utf-8")))

def _load_original_model_labels(manifest_path: Path) -> dict[str, str]:
    """Load original model labels from the original *_speech.json file.

    Returns a dict mapping sentence_time_key -> model_label.
    The key is "start_end_speaker_textpreview" to uniquely identify sentences regardless
    of paragraph regrouping.

    This ensures we always compare against the original LLM output.
    """
    stem = _session_stem_from_manifest_path(manifest_path)
    original_path = _speech_path_for_stem(stem)

    if not original_path.is_file():
        print(f"[webviz] original file not found: {original_path}")
        return {}

    data = json.loads(original_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {}

    model_labels: dict[str, str] = {}

    # Get labels from legacy paragraphs if available.
    paragraphs = data.get("paragraphs") or []
    for par in paragraphs:
        for sent in par.get("sentences") or []:
            label = str(sent.get("communication_category", "")).strip()
            if label:
                key = _alignment_key(
                    sent.get("time_range", []),
                    str(sent.get("speaker", "")),
                    str(sent.get("text", "")),
                )
                model_labels[key] = label

    # Fallback: if no paragraphs but has segments (schema v1), convert
    if not paragraphs and data.get("segments"):
        for seg in data["segments"]:
            annotations = seg.get("speech_annotations") or []
            for ann in annotations:
                label = str(ann.get("communication_category", "")).strip()
                if label:
                    key = _alignment_key(
                        ann.get("time_range", []),
                        str(ann.get("speaker", "")),
                        str(ann.get("text", "")),
                    )
                    model_labels[key] = label

    print(f"[webviz] loaded {len(model_labels)} original model labels from {original_path.name}")
    return model_labels

def _apply_label_edits(
    manifest_path: Path,
    edits: list[dict[str, Any]],
    sentence_edits: list[dict[str, Any]] | None = None,
) -> tuple[Path, list[dict[str, Any]]]:
    """Apply sentence-level edits (including text/split/merge), regroup paragraphs, and return labeled manifest path and eval rows."""
    print(f"[webviz] _apply_label_edits: manifest={manifest_path}, edits_count={len(edits)}")

    # Load current state (either labeled or original); deep-copy paragraphs so regroup never aliases JSON
    base = _load_manifest_for_edit(manifest_path)
    paragraphs = copy.deepcopy(base.get("paragraphs") or [])
    print(f"[webviz] loaded manifest with {len(paragraphs)} paragraphs")

    # Always load original model labels from *_speech.json for comparison
    original_model_labels = _load_original_model_labels(manifest_path)
    print(f"[webviz] loaded {len(original_model_labels)} original model labels")

    # One list of edited sentences per original paragraph (preserves paragraph boundaries)
    per_paragraph_sents: list[list[dict[str, Any]]] = [[] for _ in range(len(paragraphs))]
    rows: list[dict[str, Any]] = []

    stem = _session_stem_from_manifest_path(manifest_path)
    source_name = f"{stem}_speech.json"

    # Lookups: stable sentence_key (preferred) and legacy (paragraph_index, sentence_index)
    edit_by_sentence_key: dict[str, dict[str, str]] = {}
    edit_map: dict[tuple[int, int], dict[str, str]] = {}
    for e in edits:
        print(f"[webviz] processing edit: {e}")
        sk = str(e.get("sentence_key", "")).strip()
        lbl = str(e.get("new_label", "")).strip()
        succ = str(e.get("new_success", "")).strip()
        patch: dict[str, str] = {}
        if lbl:
            patch["communication_category"] = lbl
        if succ:
            patch["success"] = succ
        if sk and patch:
            edit_by_sentence_key[sk] = patch
        try:
            p_idx = int(e.get("paragraph_index"))
            s_idx = int(e.get("sentence_index"))
        except (TypeError, ValueError) as exc:
            print(f"[webviz] skipping index edit due to invalid index: {exc}, edit={e}")
            continue
        if patch:
            edit_map[(p_idx, s_idx)] = patch
    print(
        f"[webviz] edit lookups: sentence_key={len(edit_by_sentence_key)}, "
        f"by_index={len(edit_map)}"
    )

    sentence_edits = sentence_edits or []
    structured_by_paragraph: dict[int, list[dict[str, Any]]] = {}
    for block in sentence_edits:
        try:
            p_idx = int(block.get("paragraph_index"))
        except (TypeError, ValueError):
            continue
        edited_sentences = block.get("edited_sentences") or []
        if not isinstance(edited_sentences, list):
            continue
        normalized_rows: list[dict[str, Any]] = []
        for entry in edited_sentences:
            if not isinstance(entry, dict):
                continue
            text = str(entry.get("text", "")).strip()
            speaker = str(entry.get("speaker", "")).strip()
            if not text:
                continue
            tr = entry.get("time_range") or []
            start = float(tr[0]) if len(tr) > 0 else 0.0
            end = float(tr[1]) if len(tr) > 1 else start
            normalized_rows.append({
                "speaker": speaker,
                "text": text,
                "time_range": [round(start, 2), round(end, 2)],
                "communication_category": str(entry.get("communication_category", "knowledge share")).strip() or "knowledge share",
                "success": str(entry.get("success", "unknown") or "unknown").strip() or "unknown",
                "is_filler_like": str(entry.get("communication_category", "")).strip().lower() == "confirmation",
                "original_sentence_key": str(entry.get("original_sentence_key", "")).strip(),
                "sentence_key": str(entry.get("sentence_key", "")).strip(),
            })
        structured_by_paragraph[p_idx] = normalized_rows

    # Apply edits and record ALL sentences for evaluation
    for p_idx, par in enumerate(paragraphs):
        if p_idx in structured_by_paragraph:
            edited_rows = structured_by_paragraph[p_idx]
            rebuilt: list[dict[str, Any]] = []
            for s_idx, sent in enumerate(edited_rows):
                sent = dict(sent)
                original_key = sent.pop("original_sentence_key", "") or sent.get("sentence_key", "")
                sent.pop("sentence_key", None)
                model_key = original_key or _alignment_key(
                    sent.get("time_range", []),
                    str(sent.get("speaker", "")),
                    str(sent.get("text", "")),
                )
                model_label = original_model_labels.get(model_key, str(sent.get("communication_category", "")).strip())
                row = {
                    "source": source_name,
                    "paragraph_index": p_idx,
                    "sentence_index": s_idx,
                    "time_range": sent.get("time_range", []),
                    "speaker": sent.get("speaker", ""),
                    "text": sent.get("text", ""),
                    "model_label": model_label,
                    "gold_label": str(sent.get("communication_category", "")).strip(),
                }
                rows.append(row)
                rebuilt.append(sent)
            per_paragraph_sents[p_idx] = rebuilt
            continue

        for s_idx, sent in enumerate(par.get("sentences") or []):
            sent = dict(sent)
            edit_key = (p_idx, s_idx)
            current_label = str(sent.get("communication_category", "")).strip()
            current_success = str(sent.get("success", "unknown") or "unknown").strip() or "unknown"

            # Get original model label using time-based key (from original *_speech.json)
            time_key = _alignment_key(
                sent.get("time_range", []),
                str(sent.get("speaker", "")),
                str(sent.get("text", "")),
            )
            # Model / pipeline source of truth is always *_speech.json (never a stale labeled file).
            model_label = original_model_labels.get(time_key, current_label)

            # Apply human edit: prefer stable sentence_key match (avoids UI/server index drift)
            if time_key in edit_by_sentence_key:
                patch = edit_by_sentence_key[time_key]
                gold_label = patch.get("communication_category", current_label)
                sent["communication_category"] = gold_label
                sent["success"] = patch.get("success", current_success)
                print(f"[webviz] edit applied by key: {time_key[:48]}… {model_label} -> {gold_label}")
            elif edit_key in edit_map:
                patch = edit_map[edit_key]
                gold_label = patch.get("communication_category", current_label)
                sent["communication_category"] = gold_label
                sent["success"] = patch.get("success", current_success)
                print(f"[webviz] edit applied by index: ({p_idx},{s_idx}) {model_label} -> {gold_label}")
            else:
                # Preserve accumulated human labels in *_labeled.json when saving
                # unrelated sentence edits. *_speech.json remains the model baseline
                # for metrics, not a reset source for the labeled copy.
                gold_label = current_label
                sent["success"] = current_success

            # Record eval row comparing original model vs human gold label
            row = {
                "source": source_name,
                "paragraph_index": p_idx,
                "sentence_index": s_idx,
                "time_range": sent.get("time_range", []),
                "speaker": sent.get("speaker", ""),
                "text": sent.get("text", ""),
                "model_label": model_label,  # Original LLM prediction
                "gold_label": gold_label,      # Human label (may be same as model if not edited)
            }
            rows.append(row)
            per_paragraph_sents[p_idx].append(sent)

    # Regroup ONLY within each original manifest paragraph. Global merge of same-label
    # sentences across different paragraphs incorrectly collapses e.g. multiple
    # "knowledge share" cards separated by a short "Synchronize low-level plan" line.
    def _regroup_sentences_in_order(sents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not sents:
            return []
        ordered = sorted(
            sents,
            key=lambda s: (
                float((s.get("time_range") or [0])[0] or 0.0),
                float((s.get("time_range") or [0, 0])[1] or 0.0),
                str(s.get("speaker", "")),
                str(s.get("text", ""))[:40],
            ),
        )
        out: list[dict[str, Any]] = []
        current: dict[str, Any] | None = None
        for sent in ordered:
            label = sent.get("communication_category", "")
            tr = sent.get("time_range") or [0, 0]
            start, end = float(tr[0] or 0.0), float(tr[1] or 0.0)
            if current is None or current["communication_category"] != label:
                if current is not None:
                    out.append(current)
                current = {
                    "time_range": [start, end],
                    "communication_category": label,
                    "sentences": [sent],
                }
            else:
                current["time_range"][1] = max(float(current["time_range"][1]), end)
                current.setdefault("sentences", []).append(sent)
        if current is not None:
            out.append(current)
        return out

    new_paragraphs: list[dict[str, Any]] = []
    for group in per_paragraph_sents:
        new_paragraphs.extend(_regroup_sentences_in_order(group))

    base["paragraphs"] = new_paragraphs
    base = _normalize_manifest_schema(base)
    print(f"[webviz] regrouped into {len(new_paragraphs)} paragraphs (within-paragraph only)")

    stem = _session_stem_from_manifest_path(manifest_path)
    labeled_path = _write_labeled_manifest(stem, base)
    print(f"[webviz] wrote labeled manifest to {labeled_path}")
    return labeled_path, rows

def _apply_conversation_edits(
    manifest_path: Path,
    conversation_edits: list[dict[str, Any]],
    conversation_ops: list[dict[str, Any]] | None = None,
) -> Path:
    """Apply v3 conversation-level edits and preserve conversation boundaries."""
    base = _load_manifest_for_edit(manifest_path)
    conversations = copy.deepcopy(base.get("conversations") or [])
    if not conversations:
        conversations = _conversations_from_sentences(
            _sentences_from_paragraphs(base.get("paragraphs") or [])
        )

    by_id: dict[str, dict[str, Any]] = {}
    by_index: dict[int, dict[str, Any]] = {}
    for edit in conversation_edits or []:
        if not isinstance(edit, dict):
            continue
        conv_id = str(edit.get("conversation_id", "")).strip()
        if conv_id:
            by_id[conv_id] = edit
        try:
            by_index[int(edit.get("conversation_index"))] = edit
        except (TypeError, ValueError):
            pass

    next_conversations: list[dict[str, Any]] = []
    for idx, conv in enumerate(conversations):
        conv = dict(conv)
        edit = by_id.get(str(conv.get("conversation_id", "")).strip()) or by_index.get(idx)
        if edit:
            if "follow_label" in edit:
                conv["follow_label"] = _normalize_follow_label(edit.get("follow_label"))
            if "collapsed" in edit:
                conv["collapsed"] = bool(edit.get("collapsed"))
            if "action_window" in edit:
                tr = conv.get("time_range") or [0, 0]
                conv["action_window"] = _normalize_action_window(
                    edit.get("action_window"),
                    float(tr[0] if len(tr) > 0 else 0.0),
                    float(tr[1] if len(tr) > 1 else (tr[0] if tr else 0.0)),
                )
            edited_sentences = edit.get("edited_sentences")
            if isinstance(edited_sentences, list):
                conv["sentences"] = [
                    _normalize_sentence_entry(sent)
                    for sent in edited_sentences
                    if isinstance(sent, dict) and str(sent.get("text", "")).strip()
                ]
        next_conversations.append(conv)

    if conversation_ops:
        next_conversations = _apply_conversation_structure_ops_to_list(
            next_conversations,
            conversation_ops,
        )
        base["conversations"] = _renumber_conversations(next_conversations)
    else:
        base["conversations"] = _normalize_conversations(next_conversations)
    base["paragraphs"] = _paragraphs_from_conversations(base["conversations"])
    base = _normalize_manifest_schema(base)
    stem = _session_stem_from_manifest_path(manifest_path)
    return _write_labeled_manifest(stem, base)

def _renumber_conversations(conversations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = _normalize_conversations(conversations)
    out: list[dict[str, Any]] = []
    for idx, conv in enumerate(normalized):
        conv = dict(conv)
        conv_id = f"conv_{idx:03d}"
        conv["conversation_id"] = conv_id
        for sent in conv.get("sentences") or []:
            sent["conversation_id"] = conv_id
        out.append(conv)
    return out

def _conversation_bounds(sentences: list[dict[str, Any]]) -> tuple[float, float]:
    if not sentences:
        return 0.0, 0.0
    start = min(_sentence_start(sent) for sent in sentences)
    end = max(_sentence_end(sent) for sent in sentences)
    return start, end

def _merge_conversation_pair(
    first: dict[str, Any],
    second: dict[str, Any],
) -> dict[str, Any]:
    sentences = [
        _normalize_sentence_entry(sent)
        for sent in (first.get("sentences") or []) + (second.get("sentences") or [])
        if isinstance(sent, dict) and str(sent.get("text", "")).strip()
    ]
    sentences = sorted(sentences, key=lambda s: (_sentence_start(s), _sentence_end(s)))
    start, end = _conversation_bounds(sentences)
    windows = [
        w
        for w in (first.get("action_window"), second.get("action_window"))
        if isinstance(w, list) and len(w) >= 2
    ]
    if windows:
        action_window = [
            round(min(float(w[0]) for w in windows), 2),
            round(max(float(w[1]) for w in windows), 2),
        ]
    else:
        action_window = [round(start, 2), round(end + DEFAULT_ACTION_WINDOW_TAIL_S, 2)]
    left_label = _normalize_follow_label(first.get("follow_label"))
    right_label = _normalize_follow_label(second.get("follow_label"))
    follow_label = left_label if left_label == right_label else "unclear"
    return {
        "time_range": [round(start, 2), round(end, 2)],
        "action_window": action_window,
        "follow_label": follow_label,
        "sentences": sentences,
    }

def _split_conversation_at(
    conv: dict[str, Any],
    split_index: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    sentences = [
        _normalize_sentence_entry(sent)
        for sent in (conv.get("sentences") or [])
        if isinstance(sent, dict) and str(sent.get("text", "")).strip()
    ]
    if split_index <= 0 or split_index >= len(sentences):
        raise ValueError("split sentence_index must be between conversation sentences")
    left_sentences = sentences[:split_index]
    right_sentences = sentences[split_index:]
    left_start, left_end = _conversation_bounds(left_sentences)
    right_start, right_end = _conversation_bounds(right_sentences)
    left = {
        "time_range": [round(left_start, 2), round(left_end, 2)],
        "action_window": [round(left_start, 2), round(left_end + DEFAULT_ACTION_WINDOW_TAIL_S, 2)],
        "follow_label": _normalize_follow_label(conv.get("follow_label")),
        "sentences": left_sentences,
    }
    right = {
        "time_range": [round(right_start, 2), round(right_end, 2)],
        "action_window": [round(right_start, 2), round(right_end + DEFAULT_ACTION_WINDOW_TAIL_S, 2)],
        "follow_label": "unclear",
        "sentences": right_sentences,
    }
    return left, right

def _apply_conversation_structure_ops_to_list(
    conversations: list[dict[str, Any]],
    conversation_ops: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    out = _normalize_conversations(conversations)
    for op in conversation_ops or []:
        if not isinstance(op, dict):
            continue
        kind = str(op.get("type") or op.get("op") or "").strip().lower()
        try:
            idx = int(op.get("conversation_index"))
        except (TypeError, ValueError) as exc:
            raise ValueError("conversation_index must be an integer") from exc
        if idx < 0 or idx >= len(out):
            raise ValueError(f"conversation_index out of range: {idx}")

        if kind == "merge":
            direction = str(op.get("direction") or "next").strip().lower()
            if "target_index" in op:
                try:
                    target_idx = int(op.get("target_index"))
                except (TypeError, ValueError) as exc:
                    raise ValueError("target_index must be an integer") from exc
            elif direction == "previous":
                target_idx = idx - 1
            else:
                target_idx = idx + 1
            if target_idx < 0 or target_idx >= len(out):
                raise ValueError("Cannot merge: target conversation is out of range")
            if abs(target_idx - idx) != 1:
                raise ValueError("Only adjacent conversation episodes can be merged")
            first_idx, second_idx = sorted((idx, target_idx))
            merged = _merge_conversation_pair(out[first_idx], out[second_idx])
            out = out[:first_idx] + [merged] + out[second_idx + 1 :]
            continue

        if kind == "split":
            try:
                split_index = int(op.get("sentence_index"))
            except (TypeError, ValueError) as exc:
                raise ValueError("sentence_index must be an integer") from exc
            left, right = _split_conversation_at(out[idx], split_index)
            out = out[:idx] + [left, right] + out[idx + 1 :]
            continue

        raise ValueError(f"Unsupported conversation structure op: {kind}")
    return out

def _iter_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    if not path.is_file():
        return []
    def _gen() -> Iterable[dict[str, Any]]:
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    return _gen()

def _update_manifest_speakers(
    manifest_path: Path,
    speakers: dict[str, Any],
) -> Path:
    """Update ``metadata.speakers`` and rename sentence speakers in the resolved manifest JSON."""
    data = _load_manifest_for_edit(manifest_path)
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        data["metadata"] = metadata

    def _collect_current_speakers(manifest: dict[str, Any]) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()
        for conv in manifest.get("conversations") or []:
            for sent in conv.get("sentences") or []:
                spk = str(sent.get("speaker", "")).strip()
                if spk and spk not in seen:
                    seen.add(spk)
                    found.append(spk)
        if found:
            return found
        for par in manifest.get("paragraphs") or []:
            for sent in par.get("sentences") or []:
                spk = str(sent.get("speaker", "")).strip()
                if spk and spk not in seen:
                    seen.add(spk)
                    found.append(spk)
        if found:
            return found
        for seg in manifest.get("segments") or []:
            for ann in seg.get("speech_annotations") or []:
                spk = str(ann.get("speaker", "")).strip()
                if spk and spk not in seen:
                    seen.add(spk)
                    found.append(spk)
        return found

    def _normalize_slot_mapping(raw_speakers: dict[str, Any], fallback_labels: list[str]) -> dict[str, str]:
        mapping = {
            "Speaker 1": fallback_labels[0] if len(fallback_labels) > 0 else "blue_agent",
            "Speaker 2": fallback_labels[1] if len(fallback_labels) > 1 else "Unknown",
        }
        if "Speaker 1" in raw_speakers or "Speaker 2" in raw_speakers:
            if str(raw_speakers.get("Speaker 1", "")).strip():
                mapping["Speaker 1"] = str(raw_speakers.get("Speaker 1", "")).strip()
            if str(raw_speakers.get("Speaker 2", "")).strip():
                mapping["Speaker 2"] = str(raw_speakers.get("Speaker 2", "")).strip()
            return mapping
        if "Person 1" in raw_speakers or "Person 2" in raw_speakers:
            if str(raw_speakers.get("Person 1", "")).strip():
                mapping["Speaker 1"] = str(raw_speakers.get("Person 1", "")).strip()
            if str(raw_speakers.get("Person 2", "")).strip():
                mapping["Speaker 2"] = str(raw_speakers.get("Person 2", "")).strip()
            return mapping
        return mapping

    fallback_labels = _collect_current_speakers(data)
    current_mapping = _normalize_slot_mapping(metadata.get("speakers") or {}, fallback_labels)
    next_mapping = _normalize_slot_mapping(speakers, fallback_labels)

    rename_map = {
        current_mapping[slot]: next_mapping[slot]
        for slot in ("Speaker 1", "Speaker 2")
        if current_mapping.get(slot) and next_mapping.get(slot)
    }

    for par in data.get("paragraphs") or []:
        for sent in par.get("sentences") or []:
            speaker = str(sent.get("speaker", "")).strip()
            if speaker in rename_map:
                sent["speaker"] = rename_map[speaker]
    for conv in data.get("conversations") or []:
        for sent in conv.get("sentences") or []:
            speaker = str(sent.get("speaker", "")).strip()
            if speaker in rename_map:
                sent["speaker"] = rename_map[speaker]
    metadata["speakers"] = next_mapping
    data = _normalize_manifest_schema(data)

    stem = _session_stem_from_manifest_path(manifest_path)
    return _write_labeled_manifest(stem, data)

def _compute_metrics_for_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute metrics from a list of eval rows."""
    gold: list[str] = []
    pred: list[str] = []
    for row in rows:
        m = str(row.get("model_label", "")).strip()
        g = str(row.get("gold_label", "")).strip()
        if not g or not m:
            continue
        gold.append(g)
        pred.append(m)

    labels = sorted(set(gold) | set(pred))

    # If no labeled data yet, return baseline (100%)
    if not gold:
        per_class = {
            c: {"precision": 1.0, "recall": 1.0, "f1": 1.0, "support": 0}
            for c in labels
        }
        return {
            "accuracy": 1.0,
            "macro_f1": 1.0,
            "weighted_f1": 1.0,
            "total_sentences": 0,
            "disagreements": 0,
            "per_class": per_class,
        }

    confusion = {g: {p: 0 for p in labels} for g in labels}
    for g, p in zip(gold, pred):
        if g in confusion and p in confusion[g]:
            confusion[g][p] += 1
    per_class: dict[str, Any] = {}
    macro_f1_sum = 0.0
    weighted_f1_sum = 0.0
    n = len(gold)
    disagreements = 0
    for c in labels:
        tp = confusion[c][c]
        fp = sum(confusion[g][c] for g in labels if g != c)
        fn = sum(confusion[c][p] for p in labels if p != c)
        support = sum(confusion[c].values())
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        recall = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
        per_class[c] = {
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "support": support,
        }
        macro_f1_sum += f1
        weighted_f1_sum += f1 * support
        disagreements += fp + fn
    accuracy = sum(1 for g, p in zip(gold, pred) if g == p) / n
    macro_f1 = macro_f1_sum / len(labels)
    weighted_f1 = weighted_f1_sum / n
    return {
        "accuracy": accuracy,
        "macro_f1": macro_f1,
        "weighted_f1": weighted_f1,
        "total_sentences": n,
        "disagreements": disagreements,
        "per_class": per_class,
    }

def _metrics_from_files(files: list[Path]) -> dict[str, Any]:
    """Compute metrics from evaluation JSONL files.

    Baseline (no edits yet): 100% accuracy, F1=1.0 (model assumed correct).
    As human edits accumulate, metrics decrease based on disagreements.
    """
    all_rows: list[dict[str, Any]] = []
    for path in files:
        all_rows.extend(list(_iter_jsonl(path)))
    return _compute_metrics_for_rows(all_rows)

def _metrics_summary() -> dict[str, Any]:
    return _metrics_from_files([EVAL_DATA / "all_labels.jsonl"])

def _compute_metrics_labeled_vs_speech() -> dict[str, Any]:
    """For each session ``*_labeled.json``, align sentences with sibling ``*_speech.json`` and compute metrics.

    ``model_label`` = label from speech (LLM output); ``gold_label`` = label from labeled (human).
    """
    file_results: list[dict[str, Any]] = []
    all_rows: list[dict[str, Any]] = []

    labeled_files = sorted(SAVED_DATASETS.glob("*/*_labeled.json"))
    log.info(
        "compute-from-labeled: scanning %s (%d file(s) matching */*_labeled.json)",
        SAVED_DATASETS,
        len(labeled_files),
    )
    for lf in labeled_files:
        stem = _session_stem_from_manifest_path(lf)
        sp = _speech_path_for_stem(stem)
        rel_lf = str(lf.relative_to(REPO_ROOT))
        if not sp.is_file():
            err = f"missing {sp.name}"
            log.warning("compute-from-labeled skip stem=%s labeled=%s reason=%s", stem, rel_lf, err)
            file_results.append({
                "stem": stem,
                "labeled_file": rel_lf,
                "error": err,
                "pairs": 0,
            })
            continue

        try:
            speech_data = json.loads(sp.read_text(encoding="utf-8"))
            labeled_data = json.loads(lf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning(
                "compute-from-labeled skip stem=%s labeled=%s speech=%s: %s",
                stem,
                rel_lf,
                sp.name,
                exc,
            )
            file_results.append({"stem": stem, "error": str(exc), "pairs": 0})
            continue

        if not isinstance(speech_data, dict) or not isinstance(labeled_data, dict):
            log.warning(
                "compute-from-labeled skip stem=%s labeled=%s reason=invalid manifest root "
                "(speech dict=%s labeled dict=%s)",
                stem,
                rel_lf,
                isinstance(speech_data, dict),
                isinstance(labeled_data, dict),
            )
            file_results.append({"stem": stem, "error": "invalid manifest root", "pairs": 0})
            continue

        speech_data = _normalize_manifest_schema(speech_data)
        labeled_data = _normalize_manifest_schema(labeled_data)

        speech_sentence_map: dict[str, dict[str, str]] = {}
        for conv in speech_data.get("conversations") or []:
            for sent in conv.get("sentences") or []:
                k = _alignment_key(
                    sent.get("time_range", []),
                    str(sent.get("speaker", "")),
                    str(sent.get("text", "")),
                )
                if k:
                    speech_sentence_map[k] = {
                        "conversation_role": str(sent.get("conversation_role", "")).strip(),
                        "communication_function": str(sent.get("communication_function", "")).strip(),
                    }
        speech_conversations = {
            str(conv.get("conversation_id") or f"conv_{idx:03d}"): conv
            for idx, conv in enumerate(speech_data.get("conversations") or [])
        }

        file_rows: list[dict[str, Any]] = []
        labeled_with_category = 0
        unmatched_labeled = 0
        for c_idx, conv in enumerate(labeled_data.get("conversations") or []):
            conv_id = str(conv.get("conversation_id") or f"conv_{c_idx:03d}")
            speech_conv = speech_conversations.get(conv_id)
            gold_follow = _normalize_follow_label(conv.get("follow_label"))
            pred_follow = _normalize_follow_label(
                (speech_conv or {}).get("follow_label")
            )
            file_rows.append({
                "model_label": pred_follow,
                "gold_label": gold_follow,
                "source": f"{stem}_speech.json",
                "field": "follow_label",
                "conversation_index": c_idx,
            })
            for s_idx, sent in enumerate(conv.get("sentences") or []):
                k = _alignment_key(
                    sent.get("time_range", []),
                    str(sent.get("speaker", "")),
                    str(sent.get("text", "")),
                )
                labeled_with_category += 1
                pred_fields = speech_sentence_map.get(k)
                gold_role = str(sent.get("conversation_role", "")).strip()
                gold_function = str(sent.get("communication_function", "")).strip()
                if not pred_fields:
                    unmatched_labeled += 1
                    continue
                pred_role = pred_fields.get("conversation_role", "")
                pred_function = pred_fields.get("communication_function", "")
                if gold_role and pred_role:
                    file_rows.append({
                        "model_label": pred_role,
                        "gold_label": gold_role,
                        "source": f"{stem}_speech.json",
                        "field": "conversation_role",
                        "conversation_index": c_idx,
                        "sentence_index": s_idx,
                    })
                if gold_function and pred_function:
                    file_rows.append({
                        "model_label": pred_function,
                        "gold_label": gold_function,
                        "source": f"{stem}_speech.json",
                        "field": "communication_function",
                        "conversation_index": c_idx,
                        "sentence_index": s_idx,
                    })

        mfile = _compute_metrics_for_rows(file_rows)
        log.info(
            "compute-from-labeled stem=%s pairs=%d disagreements=%s acc=%s "
            "speech_keys=%d labeled_with_cat=%d unmatched_labeled=%d files=%s / %s",
            stem,
            len(file_rows),
            mfile.get("disagreements"),
            mfile.get("accuracy"),
            len(speech_sentence_map),
            labeled_with_category,
            unmatched_labeled,
            rel_lf,
            str(sp.relative_to(REPO_ROOT)),
        )
        file_results.append({
            "stem": stem,
            "labeled_file": rel_lf,
            "speech_file": str(sp.relative_to(REPO_ROOT)),
            "pairs": len(file_rows),
            "accuracy": mfile.get("accuracy"),
            "macro_f1": mfile.get("macro_f1"),
            "weighted_f1": mfile.get("weighted_f1"),
            "total_sentences": mfile.get("total_sentences"),
            "disagreements": mfile.get("disagreements"),
        })
        all_rows.extend(file_rows)

    aggregate = _compute_metrics_for_rows(all_rows)
    compared = sum(1 for f in file_results if not f.get("error"))
    skipped = len(file_results) - compared
    log.info(
        "compute-from-labeled done: labeled_files=%d compared=%d skipped=%d total_pairs=%s "
        "aggregate_acc=%s macro_f1=%s weighted_f1=%s",
        len(labeled_files),
        compared,
        skipped,
        aggregate.get("total_sentences"),
        aggregate.get("accuracy"),
        aggregate.get("macro_f1"),
        aggregate.get("weighted_f1"),
    )
    return {
        "aggregate": aggregate,
        "files": file_results,
        "labeled_files_found": len(labeled_files),
        "files_compared": compared,
        "files_skipped": skipped,
    }

def _read_dependency_graph_manifest(
    manifest_path: Path,
) -> tuple[dict[str, Any], Path]:
    """Read graph data without deriving status or changing its source file."""
    labeled_path = _labeled_path_for_stem(
        _session_stem_from_manifest_path(manifest_path)
    )
    source_path = labeled_path if labeled_path.is_file() else manifest_path
    manifest = read_manifest(source_path)
    # Schema-v3 annotations are already usable by the client. Re-normalizing
    # them would discard manual custom functions and node extension fields.
    if not isinstance(manifest.get("conversations"), list):
        manifest = _normalize_manifest_schema(manifest)
    return manifest, source_path

def _save_dependency_graph(
    manifest_path: Path,
    action_episodes: list[dict[str, Any]],
    dependency_relations: list[dict[str, Any]],
    conversations: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], Path]:
    stem = _session_stem_from_manifest_path(manifest_path)
    base = _load_manifest_for_edit(manifest_path)
    metadata = base.setdefault("metadata", {})
    metadata["action_episodes_source"] = "manual"
    if conversations is not None:
        base["conversations"] = _normalize_conversations(conversations)
    base["action_episodes"] = _normalize_action_episodes(action_episodes)
    base["dependency_relations"] = _normalize_dependency_relations(dependency_relations)
    labeled_path = _write_labeled_manifest(stem, base)
    return _normalize_manifest_file(labeled_path), labeled_path

def _repo_asset_path(path: Path) -> str:
    return str(Path(path).relative_to(REPO_ROOT)).replace("\\", "/")

def _prepared_job_payload(
    result: dict[str, Any],
    observation: str,
    action_level: str,
    overwrite_action_episodes: bool = False,
) -> dict[str, Any]:
    manifest = copy.deepcopy(result["manifest"])
    if not isinstance(manifest.get("conversations"), list):
        manifest = _normalize_manifest_schema(manifest)
    video_paths = {
        mode: _repo_asset_path(path)
        for mode, path in result["video_paths"].items()
    }
    metadata = manifest.get("metadata") or {}
    existing = result.get("used_existing_manifest", True)
    return {
        "status": "done",
        "step": "done",
        "error": None,
        "manifest_path": _repo_asset_path(result["labeled_path"]),
        "manifest": manifest,
        "video_path": video_paths[observation],
        "video_paths": video_paths,
        "stem": result["stem"],
        "observation": observation,
        "action_level": action_level,
        "requested_action_level": result.get("requested_action_level", action_level),
        "effective_action_level": result.get(
            "effective_action_level", _metadata_action_level(metadata)
        ),
        "action_episode_initialization": result.get(
            "action_episode_initialization", "preserved_existing"
        ),
        "preserved_existing": result.get("preserved_existing", existing),
        "used_existing_manifest": existing,
        "used_labeled_manifest": result.get("used_labeled_manifest", True),
        "overwrite_action_episodes": overwrite_action_episodes,
        "removed_action_relation_count": result.get("removed_action_relation_count", 0),
    }

def _parse_multipart_form(
    body: bytes,
    content_type: str,
) -> tuple[dict[str, tuple[str, bytes]], dict[str, str]]:
    files: dict[str, tuple[str, bytes]] = {}
    fields: dict[str, str] = {}
    raw_message = (
        f"Content-Type: {content_type}\r\n"
        "MIME-Version: 1.0\r\n"
        "\r\n"
    ).encode("utf-8") + body
    message = BytesParser(policy=email_policy).parsebytes(raw_message)
    if not message.is_multipart():
        return files, fields
    for part in message.iter_parts():
        if part.get_content_disposition() != "form-data":
            continue
        field_name = part.get_param("name", header="content-disposition") or ""
        if not field_name:
            continue
        payload = part.get_payload(decode=True) or b""
        file_name = part.get_filename()
        if file_name:
            files[str(field_name)] = (str(file_name), payload)
        else:
            fields[str(field_name)] = payload.decode("utf-8", errors="replace")
    return files, fields


def _editable_manifest_path(relative: str) -> Path:
    parts = Path(relative).parts
    if len(parts) == 3 and parts[0] == "saved_datasets" and SESSION_STEM.fullmatch(parts[1]):
        directory = SAVED_DATASETS / parts[1]
        labeled = directory / f"{directory.name}_labeled.json"
        if not directory.is_symlink() and labeled.is_file() and not labeled.is_symlink() and parts[2] == labeled.name:
            return labeled
    raise ValueError("Select the labeled manifest of an opened session.")


def _inspect_prepared_session(directory: Path) -> dict[str, Any]:
    if directory.is_symlink() or any(
        (directory / f"{directory.name}{suffix}").is_symlink() for suffix in REQUIRED_SUFFIXES
    ):
        raise ValueError("Session files must be regular files.")
    result = inspect_session(directory)
    if not result["ready"]:
        missing = ", ".join(result["missing"])
        raise ValueError(f"Session is not ready for annotation. Missing: {missing}")
    return result


def _list_sessions() -> list[dict[str, str]]:
    stems = set()
    for root in (SAMPLE_DATA, SAVED_DATASETS):
        if not root.is_dir():
            continue
        for folder in root.iterdir():
            stem = folder.name
            if SESSION_STEM.fullmatch(stem) and not folder.is_symlink() and all(
                (folder / f"{stem}{suffix}").is_file() for suffix in REQUIRED_SUFFIXES
            ):
                stems.add(stem)
    return [{"stem": stem} for stem in sorted(stems)]


def _install_session(stem: str, populate) -> dict[str, Any]:
    destination = SAVED_DATASETS / stem
    with SESSION_IMPORT_LOCK:
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("Session is already saved. Open it from Saved sessions.")
        SAVED_DATASETS.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".import-", dir=SAVED_DATASETS) as staging:
            directory = Path(staging) / stem
            directory.mkdir()
            populate(directory)
            _inspect_prepared_session(directory)
            directory.rename(destination)
    return _inspect_prepared_session(destination)


def _open_session(stem: str) -> dict[str, Any]:
    if not SESSION_STEM.fullmatch(stem):
        raise ValueError("Select a saved session.")
    destination = SAVED_DATASETS / stem
    if destination.exists() or destination.is_symlink():
        return _inspect_prepared_session(destination)

    source = SAMPLE_DATA / stem
    _inspect_prepared_session(source)

    def copy_sample(directory: Path) -> None:
        for suffix in REQUIRED_SUFFIXES:
            name = f"{stem}{suffix}"
            shutil.copyfile(source / name, directory / name)

    try:
        return _install_session(stem, copy_sample)
    except FileExistsError:
        return _inspect_prepared_session(destination)


def _import_session(parts: dict[str, tuple[str, bytes]]) -> dict[str, Any]:
    files: dict[str, bytes] = {}
    for field, (name, data) in parts.items():
        if field.startswith("session_file_"):
            filename = Path(name.replace("\\", "/")).name
            if filename in files:
                raise ValueError(f"Duplicate session file: {filename}")
            files[filename] = data
    labels = [name for name in files if name.endswith("_labeled.json")]
    if len(labels) != 1:
        raise ValueError("Choose a prepared session folder with one *_labeled.json file.")
    stem = labels[0].removesuffix("_labeled.json")
    if not SESSION_STEM.fullmatch(stem):
        raise ValueError("Invalid session name.")
    if (SAMPLE_DATA / stem).exists():
        raise FileExistsError("This session is included with the app. Open it from Saved sessions.")

    def write_upload(directory: Path) -> None:
        for suffix in REQUIRED_SUFFIXES:
            name = f"{stem}{suffix}"
            if name in files:
                (directory / name).write_bytes(files[name])

    return _install_session(stem, write_upload)


def _list_field(body: dict, name: str) -> list:
    value = body.get(name, [])
    if not isinstance(value, list):
        raise ValueError(f"{name} must be an array.")
    return value


class AnnotationHandler(ByteRangeStaticFileMixin, SimpleHTTPRequestHandler):
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".mp4": "video/mp4"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(REPO_ROOT), **kwargs)

    def send_head(self):
        path = Path(self.translate_path(self.path))
        if path == path.resolve():
            ui_files = (REPO_ROOT, REPO_ROOT / "index.html", REPO_ROOT / "prepared_sessions.js")
            if path in ui_files or any(
                _is_path_under(path, REPO_ROOT / name)
                for name in ("conversation_annotation", "dependency_parsing")
            ):
                return super().send_head()
            if path == SAMPLE_DATA / "index.json":
                return super().send_head()
            if path.parent.parent in (SAMPLE_DATA, SAVED_DATASETS) and SESSION_STEM.fullmatch(path.parent.name):
                if path.name in {f"{path.parent.name}{suffix}" for suffix in REQUIRED_SUFFIXES if suffix != "_speech.json"}:
                    return super().send_head()
        self.send_error(HTTPStatus.NOT_FOUND)
        return None

    def list_directory(self, path):
        self.send_error(HTTPStatus.NOT_FOUND)
        return None

    def _send_json(self, payload: dict, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        api = parsed.path.rstrip("/")
        try:
            if api == "/api/pipeline/health":
                self._send_json({"ok": True, "mode": "prepared_only"})
            elif api == "/api/sessions":
                self._send_json({"sessions": _list_sessions()})
            elif api == "/api/dependency/graph":
                relative = parse_qs(parsed.query).get("manifest_path", [""])[0]
                manifest, path = _read_dependency_graph_manifest(_editable_manifest_path(relative))
                self._send_json({
                    "ok": True, "manifest_path": _repo_asset_path(path), "manifest": manifest,
                    "action_episodes": manifest.get("action_episodes") or [],
                    "dependency_relations": manifest.get("dependency_relations") or [],
                    "agent_holding_intervals": manifest.get("agent_holding_intervals"),
                })
            elif api == "/api/metrics/summary":
                self._send_json(_metrics_summary())
            elif api == "/api/metrics/compute-from-labeled":
                self._send_json(_compute_metrics_labeled_vs_speech())
            elif api == "/api" or api.startswith("/api/"):
                self._send_json({"error": "Unknown endpoint."}, HTTPStatus.NOT_FOUND)
            else:
                super().do_GET()
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def do_POST(self) -> None:  # noqa: N802
        api = urlparse(self.path).path.rstrip("/")
        if api not in ("/api/pipeline/run", "/api/dependency/save", "/api/labels/update", "/api/speakers/update"):
            self._send_json({"error": "Unknown endpoint."}, HTTPStatus.NOT_FOUND)
            return
        length = self.headers.get("Content-Length", "0")
        if not length.isascii() or not length.isdecimal() or len(length) > 15:
            self._send_json({"error": "Invalid Content-Length."}, HTTPStatus.BAD_REQUEST)
            return
        if int(length) > MAX_UPLOAD_BYTES:
            self._send_json({"error": "The upload exceeds the server size limit."}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return
        try:
            raw = self.rfile.read(int(length))
            content_type = self.headers.get("Content-Type", "")
            if api == "/api/pipeline/run" and content_type.startswith("multipart/form-data"):
                files, fields = _parse_multipart_form(raw, content_type)
                observation = normalize_observation_mode(fields.get("observation"))
                self._send_json(_prepared_job_payload(_import_session(files), observation, "auto"))
                return
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("Expected a JSON object.")
            if api == "/api/pipeline/run":
                observation = normalize_observation_mode(body.get("observation"))
                result = _open_session(str(body.get("stem", "")))
                self._send_json(_prepared_job_payload(result, observation, "auto"))
            else:
                path = _editable_manifest_path(str(body.get("manifest_path", "")))
                self._send_json(self._save_annotation(api, path, body))
        except FileExistsError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
        except (FileNotFoundError, NotADirectoryError):
            self._send_json({"error": "Saved session not found."}, HTTPStatus.NOT_FOUND)
        except (ValueError, TypeError) as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except OSError:
            log.exception("Could not read or save session")
            self._send_json({"error": "Could not read or save the session."}, HTTPStatus.INTERNAL_SERVER_ERROR)

    @staticmethod
    def _save_annotation(api: str, path: Path, body: dict) -> dict:
        if api == "/api/dependency/save":
            if "action_episodes" not in body or "dependency_relations" not in body:
                raise ValueError("action_episodes and dependency_relations are required.")
            manifest, path = _save_dependency_graph(
                path, _list_field(body, "action_episodes"), _list_field(body, "dependency_relations"),
                conversations=_list_field(body, "conversations") if "conversations" in body else None,
            )
            return {
                "ok": True, "manifest_path": _repo_asset_path(path),
                "action_episodes": manifest.get("action_episodes") or [],
                "dependency_relations": manifest.get("dependency_relations") or [],
            }
        if api == "/api/speakers/update":
            speakers = body.get("speakers")
            if not isinstance(speakers, dict):
                raise ValueError("speakers must be an object.")
            path = _update_manifest_speakers(path, speakers)
        else:
            conversations = _list_field(body, "conversation_edits")
            ops = _list_field(body, "conversation_ops")
            if conversations or ops:
                path = _apply_conversation_edits(path, conversations, conversation_ops=ops)
            else:
                path, _ = _apply_label_edits(path, _list_field(body, "edits"), sentence_edits=_list_field(body, "sentence_edits"))
        return {"ok": True, "manifest_path": _repo_asset_path(path)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8000, type=int)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    with ThreadingHTTPServer((args.host, args.port), AnnotationHandler) as httpd:
        log.info("Open http://%s:%s/", args.host, httpd.server_address[1])
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
