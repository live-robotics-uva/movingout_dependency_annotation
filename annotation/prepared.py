"""Validate artifacts produced by offline Moving Out pre-annotation."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from .manifest import metadata_action_level, read_manifest

def _action_level(value: str) -> str:
    level = str(value).strip().lower()
    if level not in {"auto", "high", "low"}:
        raise ValueError("action_level must be 'auto', 'high', or 'low'")
    return level


def _has_transcript(manifest: dict[str, Any] | None) -> bool:
    # Empty legacy containers represent a successfully transcribed silent session.
    if manifest is None:
        return False
    if manifest.get("metadata") is not None and not isinstance(
        manifest["metadata"], dict
    ):
        raise ValueError("Invalid metadata: expected an object")
    recognized = False
    for key in ("conversations", "paragraphs", "segments"):
        rows = manifest.get(key)
        if rows is None:
            continue
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError(f"Invalid {key}: expected a list of objects")
        recognized = True
        for row in rows:
            if "time_range" in row:
                _validate_time_range(row["time_range"], key)
            for field in ("sentences", "sentence_annotations", "speech_annotations"):
                entries = row.get(field)
                if entries is None:
                    continue
                if not isinstance(entries, list) or not all(
                    isinstance(entry, dict) for entry in entries
                ):
                    raise ValueError(
                        f"Invalid {key}.{field}: expected a list of objects"
                    )
                for entry in entries:
                    if "time_range" in entry:
                        _validate_time_range(entry["time_range"], f"{key}.{field}")
                    for text_field in ("speaker", "text"):
                        if text_field in entry and not isinstance(
                            entry[text_field], str
                        ):
                            raise ValueError(
                                f"Invalid {key}.{field}.{text_field}: expected text"
                            )
    return recognized


def _validate_time_range(value: Any, field: str) -> None:
    try:
        if not isinstance(value, list) or len(value) != 2:
            raise ValueError
        start, end = (float(item) for item in value)
        if (
            not math.isfinite(start)
            or not math.isfinite(end)
            or start < 0
            or end < start
        ):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"Invalid {field}.time_range") from None


def _has_actions(manifest: dict[str, Any] | None) -> bool:
    if manifest is None or manifest.get("action_episodes") is None:
        return False
    actions = manifest["action_episodes"]
    if not isinstance(actions, list):
        raise ValueError("Invalid action_episodes: expected a list of objects")
    for row in actions:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("action_episode_id"), str)
            or not row["action_episode_id"]
        ):
            raise ValueError("Invalid action_episodes entry or action_episode_id")
        if row.get("agent") not in {"blue_agent", "red_agent"}:
            raise ValueError("Invalid action_episodes agent")
        _validate_time_range(row.get("time_range"), "action_episodes")
    metadata = manifest.get("metadata") or {}
    return bool(
        manifest["action_episodes"]
        or (
            isinstance(metadata, dict)
            and (
                metadata.get("action_episodes_source")
                or metadata.get("action_episodes_initialized") is True
            )
        )
    )


def _has_holding(manifest: dict[str, Any] | None) -> bool:
    if manifest is None or manifest.get("agent_holding_intervals") is None:
        return False
    rows = manifest["agent_holding_intervals"]
    if not isinstance(rows, list):
        raise ValueError("Invalid agent_holding_intervals: expected a list of objects")
    for row in rows:
        if not isinstance(row, dict) or row.get("agent") not in {
            "blue_agent",
            "red_agent",
        }:
            raise ValueError("Invalid agent_holding_intervals agent")
        if row.get("state") not in {"empty", "holding", "unknown"}:
            raise ValueError("Invalid agent_holding_intervals state")
        _validate_time_range(row.get("time_range"), "agent_holding_intervals")
        if float(row["time_range"][1]) <= float(row["time_range"][0]):
            raise ValueError("Invalid agent_holding_intervals.time_range")
    return bool(rows)


def _channel_paths(audio_anchor: Path) -> tuple[Path, Path] | None:
    red = audio_anchor.with_name(f"{audio_anchor.stem}_red.wav")
    blue = audio_anchor.with_name(f"{audio_anchor.stem}_blue.wav")
    if red.is_file() and blue.is_file():
        return red, blue
    mic1 = audio_anchor.with_name(f"{audio_anchor.stem}_mic1.wav")
    mic2 = audio_anchor.with_name(f"{audio_anchor.stem}_mic2.wav")
    if mic1.is_file() and mic2.is_file():
        return mic2, mic1  # Match red/blue order in collector stereo recordings.
    return None


def inspect_session(
    session_dir: Path,
    *,
    action_level: str = "auto",
    require_videos: bool = True,
) -> dict[str, Any]:
    """Inspect manifest fields and output files without reading the trajectory."""
    level = _action_level(action_level)
    directory = Path(session_dir).resolve()
    if not directory.is_dir():
        raise NotADirectoryError(f"Session directory not found: {directory}")
    stem = directory.name
    speech_path = directory / f"{stem}_speech.json"
    labeled_path = directory / f"{stem}_labeled.json"
    audio_anchor = directory / f"{stem}.wav"
    speech = read_manifest(speech_path) if speech_path.is_file() else None
    labeled = read_manifest(labeled_path) if labeled_path.is_file() else None
    _has_transcript(labeled)
    video_paths = {
        mode: directory / f"{stem}_{mode}_replay.mp4" for mode in ("full", "partial")
    }
    needs_speech = not _has_transcript(speech)
    needs_labeled_speech = labeled is None or not isinstance(
        labeled.get("conversations"), list
    )
    needs_actions = not _has_actions(labeled)
    needs_holding = not _has_holding(labeled)
    missing = []
    if needs_speech:
        missing.append("speech")
    if labeled is None:
        missing.append("labeled")
    elif needs_labeled_speech:
        missing.append("speech_fields")
    if needs_actions:
        missing.append("actions")
    if needs_holding:
        missing.append("holding")
    if require_videos:
        for mode, path in video_paths.items():
            if not path.is_file() or path.stat().st_size == 0:
                missing.append(f"video_{mode}")
    metadata = (labeled.get("metadata") or {}) if labeled is not None else {}
    return {
        "stem": stem,
        "session_dir": directory,
        "trajectory_path": directory / f"{stem}.json",
        "audio_anchor": audio_anchor,
        "audio_path": audio_anchor if audio_anchor.is_file() else None,
        "channel_audio_paths": _channel_paths(audio_anchor),
        "speech_path": speech_path,
        "labeled_path": labeled_path,
        "video_paths": video_paths,
        "manifest": labeled,
        "speech_manifest": speech,
        "needs_speech": needs_speech,
        "needs_labeled_speech": needs_labeled_speech,
        "needs_actions": needs_actions,
        "needs_holding": needs_holding,
        "missing": missing,
        "ready": not missing,
        "requested_action_level": level,
        "effective_action_level": (
            metadata_action_level(metadata) if isinstance(metadata, dict) else None
        ),
        "preserved_existing": _has_actions(labeled),
    }
