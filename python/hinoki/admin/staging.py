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
import json
import os
import re
import secrets
import shutil
import tempfile
import time
import weakref
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hinoki.admin.csrf import CONFIRM_TTL
from hinoki.admin.outcomes import OutcomeStore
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
    # A shared store keeps the posted text, not the instance, so another
    # worker rebuilds ``data`` by validating it again.
    form_text: dict[str, list[str]] | None = None
    directory: Path | None = None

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
        _remove_dir(self.directory)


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

    def stage(  # noqa: PLR0913 - the store's staging inputs
        self,
        subject: str,
        action_key: str,
        concrete_path: str,
        data: Any,
        files: Mapping[str, UploadedFile | None],
        *,
        ttl: int = CONFIRM_TTL,
        now: float | None = None,
        form_text: dict[str, list[str]] | None = None,
    ) -> StagedAction:
        """Stage validated form data and uploads; returns ``StagedAction``.
        ``form_text`` is only used by a shared store."""
        del form_text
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


STAGE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
STALE_GRACE = 3600.0  # seconds an unfinished or unclaimed directory may linger


def _read_meta(directory: Path) -> dict[str, Any] | None:
    try:
        found = json.loads((directory / "meta.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


class SharedActionStageStore(ActionStageStore):
    """A staging store on a directory every worker can reach.

    Each pending action is one directory ``stage-<id>`` holding ``meta.json``
    (the bindings, the posted form text, the file descriptions) and the uploaded
    files. A directory is published by renaming a finished ``tmp-*`` directory,
    and claimed by renaming it to ``claimed-*``: ``rename`` is atomic and only
    one caller gets it, so a staged action runs at most once across workers.

    The entry and byte limits are checked when staging and are soft across
    processes: concurrent stagings may overshoot by what is in flight.
    """

    def __init__(
        self,
        directory: str | os.PathLike[str],
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        max_total_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        super().__init__(max_entries=max_entries, max_total_bytes=max_total_bytes)
        root = Path(directory)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        self.root = root

    @property
    def temp_dir(self) -> Path | None:
        return self.root

    def _pending(self) -> list[tuple[Path, dict[str, Any]]]:
        found: list[tuple[Path, dict[str, Any]]] = []
        for entry in self.root.glob("stage-*"):
            meta = _read_meta(entry)
            if meta is not None:
                found.append((entry, meta))
        return sorted(found, key=lambda item: item[1].get("created_at", 0.0))

    @property
    def pending_count(self) -> int:
        return len(self._pending())

    @property
    def pending_bytes(self) -> int:
        return sum(int(meta.get("total_bytes", 0)) for _, meta in self._pending())

    def _drop(self, directory: Path) -> bool:
        """Remove a published directory; true if this caller won the claim."""
        grave = self.root / f"claimed-{secrets.token_hex(8)}"
        try:
            directory.rename(grave)
        except OSError:
            return False
        _remove_dir(grave)
        return True

    def sweep(self, now: float | None = None) -> int:
        current = time.time() if now is None else now
        removed = 0
        for directory, meta in self._pending():
            if float(meta.get("expires_at", 0.0)) <= current:
                removed += self._drop(directory)
        for leftover in (*self.root.glob("tmp-*"), *self.root.glob("claimed-*")):
            try:
                age = current - leftover.stat().st_mtime
            except OSError:
                continue
            if age > STALE_GRACE:
                _remove_dir(leftover)
        return removed

    def _make_room(self, needed: int) -> None:
        pending = self._pending()
        total = sum(int(meta.get("total_bytes", 0)) for _, meta in pending)
        count = len(pending)
        for directory, meta in pending:
            if count < self.max_entries and total + needed <= self.max_total_bytes:
                return
            self._drop(directory)
            count -= 1
            total -= int(meta.get("total_bytes", 0))

    def stage(  # noqa: PLR0913 - the store's staging inputs
        self,
        subject: str,
        action_key: str,
        concrete_path: str,
        data: Any,
        files: Mapping[str, UploadedFile | None],
        *,
        ttl: int = CONFIRM_TTL,
        now: float | None = None,
        form_text: dict[str, list[str]] | None = None,
    ) -> StagedAction:
        del data
        current = time.time() if now is None else now
        self.sweep(current)
        needed = sum(upload.size for upload in files.values() if upload is not None)
        if needed > self.max_total_bytes:
            raise Refusal("Too many pending uploads; try again.")
        self._make_room(needed)
        building = self.root / f"tmp-{secrets.token_hex(8)}"
        building.mkdir(mode=0o700)
        stage_id = secrets.token_urlsafe(24)
        try:
            staged = self._persist(building, files)
            entry = StagedAction(
                stage_id,
                subject,
                action_key,
                concrete_path,
                None,
                staged,
                needed,
                current + ttl,
                form_text,
            )
            meta = _meta_of(entry, current)
            (building / "meta.json").write_text(json.dumps(meta), "utf-8")
            building.rename(self.root / f"stage-{stage_id}")
        except BaseException:
            _remove_dir(building)
            raise
        return entry

    @staticmethod
    def _persist(
        building: Path, files: Mapping[str, UploadedFile | None]
    ) -> dict[str, StagedFile | None]:
        return {
            name: None if up is None else _write_private_file(building, up)
            for name, up in files.items()
        }

    def consume(
        self,
        stage_id: str,
        *,
        subject: str,
        action_key: str,
        concrete_path: str,
        now: float | None = None,
    ) -> StagedAction | None:
        current = time.time() if now is None else now
        directory = self._published(stage_id)
        meta = None if directory is None else _read_meta(directory)
        if directory is None or meta is None:
            return None
        if (
            meta.get("subject") != subject
            or meta.get("action_key") != action_key
            or meta.get("concrete_path") != concrete_path
            or float(meta.get("expires_at", 0.0)) <= current
        ):
            return None
        grave = self.root / f"claimed-{secrets.token_hex(8)}"
        try:
            directory.rename(grave)
        except OSError:
            return None
        return _entry_from(grave, meta)

    def _published(self, stage_id: str) -> Path | None:
        if not STAGE_ID.fullmatch(stage_id):
            return None
        directory = self.root / f"stage-{stage_id}"
        return directory if directory.is_dir() else None

    def discard(self, stage_id: str, *, subject: str | None = None) -> bool:
        directory = self._published(stage_id)
        meta = None if directory is None else _read_meta(directory)
        if directory is None or meta is None:
            return False
        if subject is not None and meta.get("subject") != subject:
            return False
        return self._drop(directory)

    def cleanup_all(self) -> None:
        """Remove every entry this store holds; the shared directory itself stays
        (other workers may be using it)."""
        for leftover in self.root.iterdir():
            _remove_dir(leftover)


def _meta_of(entry: StagedAction, created_at: float) -> dict[str, Any]:
    return {
        "stage_id": entry.stage_id,
        "subject": entry.subject,
        "action_key": entry.action_key,
        "concrete_path": entry.concrete_path,
        "form_text": entry.form_text,
        "total_bytes": entry.total_bytes,
        "expires_at": entry.expires_at,
        "created_at": created_at,
        "files": [
            [
                name,
                None
                if staged is None
                else {
                    "filename": staged.filename,
                    "content_type": staged.content_type,
                    "size": staged.size,
                    "sha256": staged.sha256,
                    "stored": staged.path.name,
                },
            ]
            for name, staged in entry.files.items()
        ],
    }


def _entry_from(directory: Path, meta: dict[str, Any]) -> StagedAction:
    files: dict[str, StagedFile | None] = {}
    for name, described in meta["files"]:
        files[name] = (
            None
            if described is None
            else StagedFile(
                name=name,
                filename=described["filename"],
                content_type=described["content_type"],
                size=described["size"],
                sha256=described["sha256"],
                path=directory / Path(described["stored"]).name,
            )
        )
    return StagedAction(
        stage_id=meta["stage_id"],
        subject=meta["subject"],
        action_key=meta["action_key"],
        concrete_path=meta["concrete_path"],
        data=None,
        files=files,
        total_bytes=meta["total_bytes"],
        expires_at=meta["expires_at"],
        form_text=meta.get("form_text"),
        directory=directory,
    )


def open_stores(
    directory: str | os.PathLike[str] | None, max_entries: int, max_total_bytes: int
) -> tuple[ActionStageStore, OutcomeStore]:
    """The staging store and the outcome store of one admin: in memory per worker
    without ``directory``, shared through it otherwise."""
    if directory is None:
        return (
            ActionStageStore(max_entries=max_entries, max_total_bytes=max_total_bytes),
            OutcomeStore(),
        )
    return (
        SharedActionStageStore(
            directory, max_entries=max_entries, max_total_bytes=max_total_bytes
        ),
        OutcomeStore(Path(directory) / "outcomes"),
    )
