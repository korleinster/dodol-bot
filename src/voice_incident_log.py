"""Bounded, local JSONL evidence for a bot's Discord voice incidents.

This is deliberately separate from Docker stdout and accepts only a fixed
schema.  Voice payloads, exception text, and credentials never enter it.
"""
from __future__ import annotations

import json
import os
import stat
import time
import uuid
from pathlib import Path


PROCESS_ID = uuid.uuid4().hex  # Changes after os.execv even when the PID does not.
MAX_AGE_SECONDS = 14 * 24 * 60 * 60
MAX_BYTES = 2 * 1024 * 1024
_MAX_EVENT_BYTES = 1024
_KINDS = frozenset({"process_start", "boundary", "incident_start", "cleanup", "attempt", "attempt_outcome", "retry_exhausted", "incident_end"})
_STATUSES = frozenset({"missing", "disconnected", "wrong_channel", "unavailable", "connecting", "recovering", "connected", "exhausted", "unconfigured", "unknown"})
_TRIGGERS = frozenset({"external_voice_state", "websocket_closed", "websocket_timeout", "connect_timeout", "liveness_lost", "initial_connect", "runtime_unavailable", "channel_unavailable", "reconnect_exhausted", "configured_channel_removed", "none"})
_OUTCOMES = frozenset({"success", "failure", "unhealthy_client", "cleanup_timeout", "cleanup_failure", "cancelled", "recovered", "exhausted", "unconfigured", "unknown"})
_PATHS = frozenset({"ready", "keepalive", "playback", "other"})


def new_incident_id() -> str:
    return uuid.uuid4().hex


def _enum(value: str | None, allowed: frozenset[str]) -> str | None:
    return value if value in allowed else None


class VoiceIncidentLog:
    def __init__(self, bot_number: int, directory: str | Path | None = None):
        if type(bot_number) is not int or not 1 <= bot_number <= 9:
            raise ValueError("Unsupported bot number")
        root = Path(directory if directory is not None else os.getenv("BOT_RUNTIME_HEALTH_DIR", "/app/data"))
        self.path = root / f"voice-incidents-{bot_number:03d}.jsonl"
        self.bot_number = bot_number
        self._last_prune = 0.0

    def record(
        self, kind: str, *, guild_id: int | None = None, incident_id: str | None = None,
        boundary_id: str | None = None, status: str | None = None, trigger: str | None = None,
        outcome: str | None = None, close_code: int | None = None, attempt: int | None = None,
        client_present: bool | None = None,
        detection_path: str | None = None,
    ) -> None:
        """Append selected safe fields; an I/O failure cannot change recovery."""
        if kind not in _KINDS:
            return
        event = {"at_ms": int(time.time() * 1000), "kind": kind, "bot": self.bot_number, "process_id": PROCESS_ID}
        if type(guild_id) is int and guild_id > 0:
            event["guild_id"] = guild_id
        for key, value in (("incident_id", incident_id), ("boundary_id", boundary_id)):
            if isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value):
                event[key] = value
        for key, value, allowed in (("status", status, _STATUSES), ("trigger", trigger, _TRIGGERS), ("outcome", outcome, _OUTCOMES)):
            selected = _enum(value, allowed)
            if selected is not None:
                event[key] = selected
        selected_path = _enum(detection_path, _PATHS)
        if selected_path is not None:
            event["detection_path"] = selected_path
        # Null explicitly means that no numeric Discord code was available.
        if kind == "boundary" or kind == "incident_start" or kind == "attempt_outcome":
            event["close_code"] = close_code if type(close_code) is int and 1000 <= close_code <= 4999 else None
        if type(attempt) is int and 1 <= attempt <= 3:
            event["attempt"] = attempt
        if type(client_present) is bool:
            event["client_present"] = client_present
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            encoded = (json.dumps(event, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    return
                os.write(fd, encoded)
                oversized = os.fstat(fd).st_size > MAX_BYTES
            finally:
                os.close(fd)
            self.prune_if_due(force=oversized)
        except OSError:
            pass

    def prune_if_due(self, *, force: bool = False) -> None:
        if force or time.monotonic() - self._last_prune >= 300:
            self.prune(target_bytes=MAX_BYTES * 3 // 4 if force else MAX_BYTES)

    def prune(self, *, target_bytes: int = MAX_BYTES) -> None:
        """Prune time and bytes, including old incidents after a quiet period."""
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                size = info.st_size
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    return
                if size > MAX_BYTES * 2:
                    os.lseek(fd, size - MAX_BYTES * 2, os.SEEK_SET)
                data = os.read(fd, MAX_BYTES * 2)
            finally:
                os.close(fd)
            if size > MAX_BYTES * 2:
                data = data.partition(b"\n")[2]
            cutoff = int((time.time() - MAX_AGE_SECONDS) * 1000)
            kept = []
            for line in data.splitlines(keepends=True):
                if len(line) > _MAX_EVENT_BYTES or not line.endswith(b"\n"):
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(event, dict) and type(event.get("at_ms")) is int and event["at_ms"] >= cutoff and event["at_ms"] <= int(time.time() * 1000) + 60_000:
                    kept.append(line)
            total = 0
            recent = []
            for line in reversed(kept):
                if total + len(line) > target_bytes:
                    break
                recent.append(line)
                total += len(line)
            result = b"".join(reversed(recent))
            if result != data:
                temp = self.path.with_name(self.path.name + "." + uuid.uuid4().hex + ".tmp")
                try:
                    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                    try:
                        os.write(fd, result)
                    finally:
                        os.close(fd)
                    os.replace(temp, self.path)
                finally:
                    temp.unlink(missing_ok=True)
        except OSError:
            pass
        self._last_prune = time.monotonic()
