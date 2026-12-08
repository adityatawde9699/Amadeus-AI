"""
Persistent per-installation skill state: ``data/skills/skills.lock.json``.

Holds, for each skill name: whether it is enabled, which capabilities the
*user* granted, and — for installed skills — where it came from (repository,
path, ref, pinned commit), its content hash at approval time, license and scan
verdict.

Security properties:
* The file lives outside every skill directory, and only the skill command
  service writes it in response to user commands. A skill has no code path to
  modify its own grants.
* Writes are atomic (temp file + ``os.replace``) so a crash never leaves a
  half-written lock file.
* A corrupt file is moved aside and treated as empty (fail safe: nothing
  non-builtin is enabled, nothing sensitive is granted).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


logger = logging.getLogger(__name__)

LOCK_VERSION = 1


class SkillStateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {"version": LOCK_VERSION, "skills": {}}
        self._load()

    # ------------------------------------------------------------------
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or not isinstance(raw.get("skills"), dict):
                raise ValueError("unexpected lock file structure")  # noqa: TRY004 — caught below
            self._data = raw
        except (OSError, ValueError) as exc:
            backup = self.path.with_suffix(f".corrupt-{int(datetime.now(UTC).timestamp())}")
            logger.error("Skill lock file unreadable (%s) — moved to %s", exc, backup)  # noqa: TRY400
            with contextlib.suppress(OSError):
                self.path.replace(backup)
            self._data = {"version": LOCK_VERSION, "skills": {}}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".skills.lock.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=2, sort_keys=True)
                fh.write("\n")
            Path(tmp).replace(self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                Path(tmp).unlink()
            raise

    # ------------------------------------------------------------------
    def get(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._data["skills"].get(name)
            return dict(entry) if isinstance(entry, dict) else None

    def all(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._data["skills"].items() if isinstance(v, dict)}

    def update(self, name: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            entry = dict(self._data["skills"].get(name) or {})
            entry.update(fields)
            entry["updated_at"] = datetime.now(UTC).isoformat(timespec="seconds")
            self._data["skills"][name] = entry
            self._save()
            return dict(entry)

    def remove(self, name: str) -> None:
        with self._lock:
            if self._data["skills"].pop(name, None) is not None:
                self._save()

    # Convenience accessors -------------------------------------------
    def granted(self, name: str) -> set[str]:
        entry = self.get(name) or {}
        granted = entry.get("granted", [])
        return {str(c) for c in granted} if isinstance(granted, list) else set()

    def set_granted(self, name: str, capabilities: set[str]) -> None:
        self.update(name, granted=sorted(capabilities))
