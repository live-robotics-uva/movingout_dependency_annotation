"""Shared annotation schema helpers, independent of the web server."""

from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path
from typing import Any

INITIATING_CONVERSATION = "initiating_conversation"
RESPONSE = "response"
CONVERSATION_ROLES = {INITIATING_CONVERSATION, RESPONSE}
COMMUNICATION_FUNCTIONS = {
    "request_action",
    "ask_information",
    "share_information",
    "suggest_plan",
    "promise",
    "acknowledge",
    "refuse",
    "clarify",
    "revise_plan",
}
FOLLOW_LABELS = {"follow", "unfollow", "unclear"}
RESPONSE_MERGE_WINDOW_S = 3.0
DEFAULT_ACTION_WINDOW_TAIL_S = 5.0
ACTION_LEVELS = {"high", "low"}
DEPENDENCY_NODE_TYPES = {"action", "conversation", "speech"}


def _normalize_action_level(value: Any) -> str:
    text = str(value or "high").strip().lower().replace("-", "_")
    aliases = {
        "high": "high",
        "high_level": "high",
        "low": "low",
        "low_level": "low",
    }
    normalized = aliases.get(text)
    if normalized not in ACTION_LEVELS:
        raise ValueError("action_level must be 'low' or 'high'")
    return normalized


def _normalize_conversation_role(value: Any) -> str:
    role = str(value or "").strip()
    return role if role in CONVERSATION_ROLES else INITIATING_CONVERSATION


def _normalize_communication_function(value: Any, category: str = "") -> str:
    function = str(value or "").strip()
    if function in COMMUNICATION_FUNCTIONS:
        return function
    if str(category).strip().lower() == "confirmation":
        return "acknowledge"
    if str(category).strip().lower() == "knowledge share":
        return "share_information"
    return "share_information"


def _normalize_follow_label(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in FOLLOW_LABELS:
        return text
    if text in {"success", "succeed", "succeeded", "successful", "yes", "true"}:
        return "follow"
    if text in {"failure", "fail", "failed", "unsuccessful", "no", "false"}:
        return "unfollow"
    return "unclear"


def _normalize_agent_label(value: Any) -> str:
    text = str(value or "").strip().lower().replace(" ", "_")
    if text in {"red", "red_agent", "robot_2", "robot2", "speaker_2", "speaker 2"}:
        return "red_agent"
    return "blue_agent"


def _normalize_action_episodes(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            continue
        tr = entry.get("time_range") or [
            entry.get("start_s", entry.get("start")),
            entry.get("end_s", entry.get("end")),
        ]
        try:
            start = float(tr[0])
            end = float(tr[1])
        except (TypeError, ValueError, IndexError):
            continue
        if end < start:
            start, end = end, start
        agent = _normalize_agent_label(entry.get("agent"))
        fallback_id = f"{agent}_action_episode_{idx + 1:03d}"
        action_id = str(
            entry.get("action_episode_id") or entry.get("id") or fallback_id
        ).strip() or fallback_id
        if action_id in seen:
            action_id = f"{action_id}_{idx + 1:03d}"
        seen.add(action_id)
        normalized.append({
            "action_episode_id": action_id,
            "agent": agent,
            "time_range": [round(start, 2), round(end, 2)],
            "step_range": entry.get("step_range") if isinstance(entry.get("step_range"), list) else None,
            "title": str(entry.get("title") or f"{agent} action episode").strip(),
        })
    normalized.sort(
        key=lambda row: (
            str(row.get("agent", "")),
            float((row.get("time_range") or [0])[0] or 0.0),
            float((row.get("time_range") or [0, 0])[1] or 0.0),
        )
    )
    return normalized


def _dependency_relation_type(source_type: str, target_type: str) -> str:
    if source_type == "action" and target_type == "action":
        return ""
    if source_type == "speech" and target_type == "speech":
        return "speech_speech"
    if "action" in {source_type, target_type} and "speech" in {source_type, target_type}:
        return "action_speech"
    if source_type == "conversation" and target_type == "conversation":
        return "conversation_conversation"
    return "action_conversation"


def _normalize_dependency_relations(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_edges: set[tuple[str, str, str, str, str]] = set()
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            continue
        source_id = str(entry.get("source_id") or entry.get("from") or "").strip()
        target_id = str(entry.get("target_id") or entry.get("to") or "").strip()
        source_type = str(entry.get("source_type") or "").strip()
        target_type = str(entry.get("target_type") or "").strip()
        if source_type not in DEPENDENCY_NODE_TYPES or target_type not in DEPENDENCY_NODE_TYPES:
            continue
        if not source_id or not target_id or source_id == target_id:
            continue
        relation_type = _dependency_relation_type(source_type, target_type)
        if not relation_type:
            continue
        edge_key = (source_type, source_id, target_type, target_id, relation_type)
        if edge_key in seen_edges:
            continue
        seen_edges.add(edge_key)
        fallback_id = f"dep_rel_{idx + 1:03d}"
        relation_id = str(entry.get("relation_id") or entry.get("id") or fallback_id).strip() or fallback_id
        if relation_id in seen_ids:
            relation_id = f"{relation_id}_{idx + 1:03d}"
        seen_ids.add(relation_id)
        normalized_row = {
            "relation_id": relation_id,
            "source_id": source_id,
            "source_type": source_type,
            "target_id": target_id,
            "target_type": target_type,
            "relation_type": relation_type,
        }
        normalized.append(normalized_row)
    return normalized


def _normalize_sentence_entry(entry: dict[str, Any]) -> dict[str, Any]:
    sentence = dict(entry or {})
    sentence["speaker"] = str(sentence.get("speaker", "")).strip()
    sentence["text"] = str(sentence.get("text", "")).strip()
    raw_range = sentence.get("time_range") or []
    start = float(raw_range[0]) if len(raw_range) > 0 else 0.0
    end = float(raw_range[1]) if len(raw_range) > 1 else start
    sentence["time_range"] = [round(start, 2), round(end, 2)]
    sentence["communication_category"] = str(
        sentence.get("communication_category", "knowledge share")
    ).strip() or "knowledge share"
    raw_role = str(sentence.get("conversation_role") or "").strip()
    if raw_role:
        sentence["conversation_role"] = _normalize_conversation_role(raw_role)
    elif sentence["communication_category"].strip().lower() == "confirmation":
        sentence["conversation_role"] = RESPONSE
    else:
        sentence["conversation_role"] = INITIATING_CONVERSATION
    sentence["communication_function"] = _normalize_communication_function(
        sentence.get("communication_function"),
        sentence["communication_category"],
    )
    sentence["success"] = str(sentence.get("success", "unknown") or "unknown").strip() or "unknown"
    sentence["is_filler_like"] = bool(sentence.get("is_filler_like", False))
    return sentence


def _paragraphs_from_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    paragraphs: list[dict[str, Any]] = []
    for seg in segments or []:
        raw_annotations = seg.get("speech_annotations") or []
        sentences = [_normalize_sentence_entry(ann) for ann in raw_annotations if isinstance(ann, dict)]
        if not sentences:
            continue
        seg_range = seg.get("time_range") or []
        start = float(seg_range[0]) if len(seg_range) > 0 else sentences[0]["time_range"][0]
        end = float(seg_range[1]) if len(seg_range) > 1 else sentences[-1]["time_range"][1]
        paragraphs.append({
            "time_range": [round(start, 2), round(end, 2)],
            "communication_category": str(
                seg.get("communication_category")
                or sentences[0].get("communication_category")
                or "knowledge share"
            ).strip() or "knowledge share",
            "sentences": sentences,
        })
    return paragraphs


def _normalize_paragraphs(paragraphs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for par in paragraphs or []:
        raw_sentences = par.get("sentences") or par.get("speech_annotations") or []
        sentences = [_normalize_sentence_entry(sent) for sent in raw_sentences if isinstance(sent, dict)]
        if not sentences:
            continue
        par_range = par.get("time_range") or []
        start = float(par_range[0]) if len(par_range) > 0 else sentences[0]["time_range"][0]
        end = float(par_range[1]) if len(par_range) > 1 else sentences[-1]["time_range"][1]
        normalized.append({
            "time_range": [round(start, 2), round(end, 2)],
            "communication_category": str(
                par.get("communication_category")
                or sentences[0].get("communication_category")
                or "knowledge share"
            ).strip() or "knowledge share",
            "sentences": sentences,
        })
    return normalized


def _sentence_start(sentence: dict[str, Any]) -> float:
    tr = sentence.get("time_range") or [0, 0]
    return float(tr[0] if len(tr) > 0 else 0.0)


def _sentence_end(sentence: dict[str, Any]) -> float:
    tr = sentence.get("time_range") or [0, 0]
    return float(tr[1] if len(tr) > 1 else (tr[0] if tr else 0.0))


def _sentences_from_paragraphs(paragraphs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sentences: list[dict[str, Any]] = []
    for par in paragraphs or []:
        for sent in par.get("sentences") or []:
            sentences.append(_normalize_sentence_entry(sent))
    return sorted(sentences, key=lambda s: (_sentence_start(s), _sentence_end(s)))


def _conversations_from_sentences(sentences: list[dict[str, Any]]) -> list[dict[str, Any]]:
    conversations: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    def flush() -> None:
        nonlocal current
        if current is None:
            return
        idx = len(conversations)
        conv_id = f"conv_{idx:03d}"
        sents = current["sentences"]
        start = _sentence_start(sents[0])
        end = max(_sentence_end(s) for s in sents)
        for sent in sents:
            sent["conversation_id"] = conv_id
        has_initiating = any(
            s.get("conversation_role") == INITIATING_CONVERSATION for s in sents
        )
        conversations.append({
            "conversation_id": conv_id,
            "time_range": [round(start, 2), round(end, 2)],
            "action_window": [
                round(start, 2),
                round(end + DEFAULT_ACTION_WINDOW_TAIL_S, 2),
            ],
            "follow_label": "unclear",
            "collapsed": not has_initiating,
            "sentences": sents,
        })
        current = None

    for sentence in sorted(sentences, key=lambda s: (_sentence_start(s), _sentence_end(s))):
        sentence = _normalize_sentence_entry(sentence)
        role = sentence.get("conversation_role")
        if role == INITIATING_CONVERSATION:
            flush()
            current = {
                "has_initiating": True,
                "initiating_end": _sentence_end(sentence),
                "sentences": [sentence],
            }
            continue

        if current is None:
            current = {
                "has_initiating": False,
                "initiating_end": None,
                "sentences": [sentence],
            }
            continue

        start = _sentence_start(sentence)
        if current.get("has_initiating"):
            if start <= float(current.get("initiating_end") or start) + RESPONSE_MERGE_WINDOW_S:
                current["sentences"].append(sentence)
            else:
                flush()
                current = {
                    "has_initiating": False,
                    "initiating_end": None,
                    "sentences": [sentence],
                }
        else:
            if start <= _sentence_end(current["sentences"][-1]) + RESPONSE_MERGE_WINDOW_S:
                current["sentences"].append(sentence)
            else:
                flush()
                current = {
                    "has_initiating": False,
                    "initiating_end": None,
                    "sentences": [sentence],
                }
    flush()
    return conversations


def _normalize_action_window(
    raw: Any,
    conv_start: float,
    conv_end: float,
) -> list[float]:
    if isinstance(raw, list) and len(raw) >= 2:
        try:
            start = float(raw[0])
            end = float(raw[1])
            if end >= start:
                return [round(start, 2), round(end, 2)]
        except (TypeError, ValueError):
            pass
    return [round(conv_start, 2), round(conv_end + DEFAULT_ACTION_WINDOW_TAIL_S, 2)]


def _normalize_conversations(conversations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for idx, conv in enumerate(conversations or []):
        raw_sentences = conv.get("sentences") or conv.get("speech_annotations") or []
        sentences = [_normalize_sentence_entry(sent) for sent in raw_sentences if isinstance(sent, dict)]
        if not sentences:
            continue
        sentences = sorted(sentences, key=lambda s: (_sentence_start(s), _sentence_end(s)))
        start = _sentence_start(sentences[0])
        end = max(_sentence_end(sent) for sent in sentences)
        conv_range = conv.get("time_range") or []
        if len(conv_range) >= 2:
            try:
                start = float(conv_range[0])
                end = float(conv_range[1])
            except (TypeError, ValueError):
                pass
        conv_id = str(conv.get("conversation_id") or f"conv_{idx:03d}")
        for sent in sentences:
            sent["conversation_id"] = conv_id
        has_initiating = any(
            sent.get("conversation_role") == INITIATING_CONVERSATION
            for sent in sentences
        )
        collapsed = (not has_initiating) and bool(conv.get("collapsed", True))
        normalized.append({
            "conversation_id": conv_id,
            "time_range": [round(start, 2), round(end, 2)],
            "action_window": _normalize_action_window(conv.get("action_window"), start, end),
            "follow_label": _normalize_follow_label(
                conv.get("follow_label") or conv.get("success")
            ),
            "collapsed": collapsed,
            "sentences": sentences,
        })
    return normalized


def _paragraphs_from_conversations(conversations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    paragraphs: list[dict[str, Any]] = []
    for conv in conversations or []:
        sentences = [dict(s) for s in (conv.get("sentences") or [])]
        if not sentences:
            continue
        category = str(
            sentences[0].get("communication_category") or "knowledge share"
        ).strip() or "knowledge share"
        paragraphs.append({
            "time_range": conv.get("time_range") or sentences[0].get("time_range") or [0, 0],
            "communication_category": category,
            "follow_label": conv.get("follow_label", "unclear"),
            "action_window": conv.get("action_window"),
            "sentences": sentences,
        })
    return paragraphs


def _collect_manifest_speaker_labels(paragraphs: list[dict[str, Any]]) -> list[str]:
    seen: set[str] = set()
    labels: list[str] = []
    for par in paragraphs:
        for sent in par.get("sentences") or []:
            speaker = str(sent.get("speaker", "")).strip()
            if speaker and speaker not in seen:
                seen.add(speaker)
                labels.append(speaker)
    return labels


def _normalize_metadata_speakers(raw_speakers: Any, fallback_labels: list[str]) -> dict[str, str]:
    normalized = {
        "Speaker 1": fallback_labels[0] if fallback_labels else "blue_agent",
        "Speaker 2": fallback_labels[1] if len(fallback_labels) > 1 else "Unknown",
    }
    if not isinstance(raw_speakers, dict):
        return normalized
    if "Speaker 1" in raw_speakers or "Speaker 2" in raw_speakers:
        if str(raw_speakers.get("Speaker 1", "")).strip():
            normalized["Speaker 1"] = str(raw_speakers.get("Speaker 1")).strip()
        if str(raw_speakers.get("Speaker 2", "")).strip():
            normalized["Speaker 2"] = str(raw_speakers.get("Speaker 2")).strip()
        return normalized
    if "Person 1" in raw_speakers or "Person 2" in raw_speakers:
        if str(raw_speakers.get("Person 1", "")).strip():
            normalized["Speaker 1"] = str(raw_speakers.get("Person 1")).strip()
        if str(raw_speakers.get("Person 2", "")).strip():
            normalized["Speaker 2"] = str(raw_speakers.get("Person 2")).strip()
        return normalized
    return normalized


def _normalize_manifest_schema(data: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("Manifest must be a JSON object")

    normalized = copy.deepcopy(data)
    metadata = normalized.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    normalized["metadata"] = metadata
    metadata["schema_version"] = 3

    paragraphs = normalized.get("paragraphs") or []
    if not paragraphs and normalized.get("segments"):
        paragraphs = _paragraphs_from_segments(normalized.get("segments") or [])
    paragraphs = _normalize_paragraphs(paragraphs)
    conversations = normalized.get("conversations") or []
    if conversations:
        conversations = _normalize_conversations(conversations)
    else:
        conversations = _conversations_from_sentences(_sentences_from_paragraphs(paragraphs))
    normalized["conversations"] = conversations
    normalized["paragraphs"] = _paragraphs_from_conversations(conversations)
    metadata["response_merge_window_s"] = RESPONSE_MERGE_WINDOW_S
    metadata["default_action_window_tail_s"] = DEFAULT_ACTION_WINDOW_TAIL_S
    metadata["speakers"] = _normalize_metadata_speakers(
        metadata.get("speakers"),
        _collect_manifest_speaker_labels(normalized["paragraphs"]),
    )
    metadata.pop("dependency_relation_label_sets", None)
    normalized["action_episodes"] = _normalize_action_episodes(
        normalized.get("action_episodes")
    )
    normalized["dependency_relations"] = _normalize_dependency_relations(
        normalized.get("dependency_relations")
    )
    normalized.pop("segments", None)
    return normalized


def _metadata_action_level(metadata: dict[str, Any]) -> str | None:
    raw = str(metadata.get("action_level") or "").strip()
    if raw:
        try:
            return _normalize_action_level(raw)
        except ValueError:
            pass
    source = str(metadata.get("action_episodes_source") or "").lower()
    if "low_level" in source:
        return "low"
    if "high_level" in source or source.startswith("auto_default"):
        return "high"
    return None

# Keep private names as compatibility aliases for the web editing code.
normalize_manifest = _normalize_manifest_schema
normalize_action_level = _normalize_action_level
normalize_action_episodes = _normalize_action_episodes
normalize_dependency_relations = _normalize_dependency_relations
metadata_action_level = _metadata_action_level


def read_manifest(path: Path, *, normalize: bool = False) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Manifest must be a JSON object: {path}")
    return normalize_manifest(data) if normalize else data


def atomic_write_manifest(
    path: Path, data: dict[str, Any], *, normalize: bool = False
) -> Path:
    """Commit a complete JSON file, preserving existing fields by default."""
    path = Path(path)
    payload = normalize_manifest(data) if normalize else data
    if not isinstance(payload, dict):
        raise ValueError("Manifest must be a JSON object")
    text = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return path
