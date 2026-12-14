"""Bounded server-side staging for confirmed admin actions with forms or uploads.

When an ``@site.action`` combines ``form=`` or file parameters with ``confirm=``,
validated form data and uploaded files are staged between the preview response
and the confirmation submit. Files are written to a private temporary directory
under random names (never derived from client filenames), bounded by entry count,
total byte budget, and TTL, and removed on confirm, cancel, expiry, or eviction.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import secrets
import shutil
import tempfile
import time
import weakref
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hinoki.admin.csrf import CONFIRM_TTL
from hinoki.admin.parts import Refusal
from hinoki.parsers import UploadedFile

DEFAULT_MAX_ENTRIES = 128
DEFAULT_MAX_BYTES = 32 * 1024 * 1024  # 32 MiB
_MISSING_FILE = "The uploaded file is no longer available. Submit the form again."


@dataclasses.dataclass(frozen=True, slots=True)
class StagedFile:
    """Metadata and private path for one staged upload."""

    name: str
    filename: str
    content_type: str
    size: int
    sha256: str
    path: Path

    def read_uploaded(self) -> UploadedFile:
        """Read and verify the staged file, returning an ``UploadedFile``."""
        try:
            content = self.path.read_bytes()
        except OSError:
            raise Refusal(_MISSING_FILE) from None
        digest = hashlib.sha256(content).hexdigest()
        if len(content) != self.size or digest != self.sha256:
            raise Refusal(_MISSING_FILE)
        return UploadedFile(
            name=self.name,
            filename=self.filename,
            content_type=self.content_type,
            content=content,
        )

    def unlink(self) -> None:
        self.path.unlink(missing_ok=True)


@dataclasses.dataclass(slots=True)
class StagedAction:
    """One pending confirmed action awaiting confirmation or cancellation."""

    stage_id: str
    subject: str
    action_key: str
    concrete_path: str
    data: Any
    files: dict[str, StagedFile | None]
    total_bytes: int
    expires_at: float

    def restore_files(self) -> dict[str, UploadedFile | None]:
        """Restore all staged files as ``UploadedFile`` instances."""
        return {
            name: (None if staged is None else staged.read_uploaded())
            for name, staged in self.files.items()
        }

    def cleanup(self) -> None:
        """Delete all temporary files owned by this staged action."""
        for staged in self.files.values():
            if staged is not None:
                staged.unlink()


def _write_private_file(directory: Path, upload: UploadedFile) -> StagedFile:
    """Persist ``upload`` under a random filename with owner-only permissions."""
    token = secrets.token_hex(16)
    file_path = directory / f"upload-{token}.bin"
    digest = hashlib.sha256(upload.content).hexdigest()
    fd = os.open(file_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        view = memoryview(upload.content)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
    except Exception:
        os.close(fd)
        file_path.unlink(missing_ok=True)
        raise
    os.close(fd)
    return StagedFile(
        name=upload.name,
        filename=upload.filename,
        content_type=upload.content_type,
        size=len(upload.content),
        sha256=digest,
        path=file_path,
    )


def _remove_dir(path: Path | None) -> None:
    if path is not None:
        shutil.rmtree(path, ignore_errors=True)


class ActionStageStore:
    """Bounded in-memory index + private temp-file store for staged actions."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        max_total_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        if max_total_bytes < 1:
            raise ValueError("max_total_bytes must be at least 1")
        self.max_entries = max_entries
        self.max_total_bytes = max_total_bytes
        self._entries: dict[str, StagedAction] = {}
        self._total_bytes = 0
        self._dir: Path | None = None
        self._finalizer: weakref.finalize[..., Any] | None = None

    @property
    def pending_count(self) -> int:
        return len(self._entries)

    @property
    def pending_bytes(self) -> int:
        return self._total_bytes

    @property
    def temp_dir(self) -> Path | None:
        return self._dir

    def _ensure_dir(self) -> Path:
        if self._dir is None or not self._dir.exists():
            if self._finalizer is not None:
                self._finalizer.detach()
            created = Path(tempfile.mkdtemp(prefix="hinoki-admin-stage-"))
            os.chmod(created, 0o700)
            self._dir = created
            self._finalizer = weakref.finalize(self, _remove_dir, created)
        return self._dir

    def _pop_entry(self, stage_id: str) -> StagedAction | None:
        entry = self._entries.pop(stage_id, None)
        if entry is not None:
            self._total_bytes -= entry.total_bytes
        return entry

    def _evict_for(self, needed_bytes: int) -> None:
        while self._entries and (
            len(self._entries) >= self.max_entries
            or self._total_bytes + needed_bytes > self.max_total_bytes
        ):
            oldest_key = next(iter(self._entries))
            evicted = self._pop_entry(oldest_key)
            if evicted is not None:
                evicted.cleanup()

    def sweep(self, now: float | None = None) -> int:
        """Remove and delete all expired staged entries; return the count removed."""
        current = time.time() if now is None else now
        expired_ids = [
            key for key, entry in self._entries.items() if entry.expires_at <= current
        ]
        for key in expired_ids:
            entry = self._pop_entry(key)
            if entry is not None:
                entry.cleanup()
        return len(expired_ids)

    def stage(
        self,
        subject: str,
        action_key: str,
        concrete_path: str,
        data: Any,
        files: Mapping[str, UploadedFile | None],
        *,
        ttl: int = CONFIRM_TTL,
        now: float | None = None,
    ) -> StagedAction:
        """Stage validated form data and uploads; returns ``StagedAction``."""
        current = time.time() if now is None else now
        self.sweep(current)
        needed = sum(upload.size for upload in files.values() if upload is not None)
        if needed > self.max_total_bytes:
            raise Refusal("Too many pending uploads; try again.")
        self._evict_for(needed)
        staged_files = self._persist_files(files)
        stage_id = secrets.token_urlsafe(24)
        entry = StagedAction(
            stage_id=stage_id,
            subject=subject,
            action_key=action_key,
            concrete_path=concrete_path,
            data=data,
            files=staged_files,
            total_bytes=needed,
            expires_at=current + ttl,
        )
        self._entries[stage_id] = entry
        self._total_bytes += needed
        return entry

    def _persist_files(
        self, files: Mapping[str, UploadedFile | None]
    ) -> dict[str, StagedFile | None]:
        staged: dict[str, StagedFile | None] = {}
        if not any(upload is not None for upload in files.values()):
            return dict.fromkeys(files, None)
        directory = self._ensure_dir()
        try:
            for name, upload in files.items():
                staged[name] = (
                    None if upload is None else _write_private_file(directory, upload)
                )
        except Exception:
            for written in staged.values():
                if written is not None:
                    written.unlink()
            raise
        return staged

    def consume(
        self,
        stage_id: str,
        *,
        subject: str,
        action_key: str,
        concrete_path: str,
        now: float | None = None,
    ) -> StagedAction | None:
        """Atomically claim a staged action if it exists and matches all bindings."""
        self.sweep(now)
        entry = self._entries.get(stage_id)
        if entry is None:
            return None
        if (
            entry.subject != subject
            or entry.action_key != action_key
            or entry.concrete_path != concrete_path
        ):
            return None
        return self._pop_entry(stage_id)

    def discard(self, stage_id: str, *, subject: str | None = None) -> bool:
        """Remove a staged action and delete its temp files; returns whether removed."""
        entry = self._entries.get(stage_id)
        if entry is None:
            return False
        if subject is not None and entry.subject != subject:
            return False
        removed = self._pop_entry(stage_id)
        if removed is not None:
            removed.cleanup()
        return True

    def cleanup_all(self) -> None:
        """Delete all staged files and remove the private temporary directory."""
        for key in list(self._entries):
            entry = self._pop_entry(key)
            if entry is not None:
                entry.cleanup()
        if self._finalizer is not None:
            self._finalizer.detach()
            self._finalizer = None
        _remove_dir(self._dir)
        self._dir = None
