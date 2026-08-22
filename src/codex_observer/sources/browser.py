"""V3 Browser event adapter.

Reads user-enabled JSONL browser event streams and projects only safe action
metadata into the existing events table. Payload/body fields are never read.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from .. import PARSER_VERSION
from ..model import Event, RawRef, iso_z, parse_timestamp
from ..store import EventStore
from .probe import DEFAULT_BROWSER_EVENTS_CANDIDATES

_ACTIONS = {"goto", "navigate", "click", "fill", "select", "snapshot", "screenshot", "wait", "evaluate"}


def browser_candidate_paths(custom_paths: list[str] | None = None) -> list[str]:
    """Return user paths first, then the supported default locations."""
    return list(custom_paths or []) + [path for _category, path in DEFAULT_BROWSER_EVENTS_CANDIDATES]


def _safe_timestamp(value: object, fallback: str) -> tuple[str, str]:
    parsed = parse_timestamp(value)
    if parsed:
        return iso_z(parsed[0]), parsed[1]
    return fallback, "low"


def scan_browser_events(store: EventStore, directories: list[str]) -> tuple[int, int]:
    """Scan JSONL event files. Returns ``(inserted, skipped)``."""
    pending: list[Event] = []
    keys: list[str] = []
    for directory in directories:
        root = Path(os.path.abspath(os.path.expanduser(directory)))
        if not root.is_dir():
            continue
        # Isolate same-named files in different configured directories without
        # persisting their absolute paths.
        scope_prefix = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:12]
        for path in sorted(root.glob("*.jsonl")):
            try:
                stat = path.stat()
                file_identity = f"{stat.st_dev}:{stat.st_ino}"
                # Same-name replacement must not leave stale Browser facts.
                store.conn.execute(
                    "DELETE FROM events WHERE source='browser' AND raw_file=?"
                    " AND pair_scope LIKE ? AND file_identity<>?",
                    (path.name, f"browser:{scope_prefix}:%", file_identity),
                )
                with path.open("r", encoding="utf-8") as fh:
                    for line_no, raw in enumerate(fh, 1):
                        try:
                            data = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(data, dict):
                            continue
                        action = data.get("action")
                        if data.get("type") not in ("browser_action", "browser_event") or action not in _ACTIONS:
                            continue
                        now = iso_z(datetime.now(timezone.utc))
                        timestamp, timestamp_confidence = _safe_timestamp(data.get("timestamp"), now)
                        thread_id = data.get("thread_id") if isinstance(data.get("thread_id"), str) else None
                        turn_id = data.get("turn_id") if isinstance(data.get("turn_id"), str) else None
                        material = f"browser|{path.name}|{file_identity}|{line_no}"
                        pending.append(Event(
                            timestamp=timestamp, event_type="tool_call_finished", status="success",
                            confidence=1.0, timestamp_confidence=timestamp_confidence,
                            parser_version=PARSER_VERSION,
                            raw_ref=RawRef(file=path.name, line=line_no),
                            file_identity=file_identity,
                            pair_scope=f"browser:{scope_prefix}:{thread_id or path.name}",
                            source="browser", thread_id=thread_id, turn_id=turn_id,
                            tool_name=f"browser:{action}", tool_kind="browser",
                            duration_ms=data.get("duration_ms") if isinstance(data.get("duration_ms"), int) else None,
                        ))
                        keys.append(hashlib.sha256(material.encode()).hexdigest())
            except (OSError, UnicodeError):
                continue
    return store.insert_events(pending, keys)
