"""Persistent JSON state store for tracking handled games, messages, and rounds."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class StateStore:
    """Thread-safe JSON file store under the data directory."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {
                "last_bot_msg_id": 0,
                "last_group_msg_id": 0,
                "last_poll_at": None,
                "last_games_fingerprint": None,
                "games": {},
                "kv": {
                    "split_marks_last_completed_round": 1,
                },
                "history": [],
            }
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("games", {})
                raw.setdefault("kv", {})
                raw.setdefault("history", [])
                return raw
        except (OSError, json.JSONDecodeError):
            pass
        return {
            "last_bot_msg_id": 0,
            "last_group_msg_id": 0,
            "last_poll_at": None,
            "last_games_fingerprint": None,
            "games": {},
            "kv": {"split_marks_last_completed_round": 1},
            "history": [],
        }

    def _save_unlocked(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.get("kv", {}).get(key, default)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._data.setdefault("kv", {})[key] = value
            self._save_unlocked()

    def all_kv(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data.get("kv", {}))

    def get_game(self, slug: str) -> dict[str, Any] | None:
        with self._lock:
            val = self._data.get("games", {}).get(slug)
            return dict(val) if isinstance(val, dict) else None

    def set_game(self, slug: str, info: dict[str, Any]) -> None:
        with self._lock:
            entry = dict(info)
            entry["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._data.setdefault("games", {})[slug] = entry
            self._save_unlocked()

    def all_games(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data.get("games", {}))

    def record_poll(self, fingerprint: str | None = None) -> None:
        with self._lock:
            self._data["last_poll_at"] = datetime.now(timezone.utc).isoformat()
            if fingerprint is not None:
                self._data["last_games_fingerprint"] = fingerprint
            self._save_unlocked()

    def get_last_games_fingerprint(self) -> str | None:
        with self._lock:
            return self._data.get("last_games_fingerprint")

    def append_history(self, event: str, detail: dict[str, Any] | None = None) -> None:
        with self._lock:
            history = self._data.setdefault("history", [])
            history.append(
                {
                    "at": datetime.now(timezone.utc).isoformat(),
                    "event": event,
                    "detail": detail or {},
                }
            )
            if len(history) > 200:
                self._data["history"] = history[-200:]
            self._save_unlocked()
