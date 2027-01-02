from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

from app.storage.base import (
    EmptyFileError,
    FileTooLargeError,
    StagedFile,
    StorageBackend,
    StorageError,
    StoredFile,
)

logger = logging.getLogger("app.storage")

_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")


class LocalStorageBackend(StorageBackend):
    """Local filesystem storage with temp-file staging, async I/O offload, and atomic commit."""

    def __init__(self, base_dir: Path, temp_dir: Path | None = None) -> None:
        self.base_dir = Path(base_dir).resolve()
        self.temp_dir = Path(temp_dir).resolve() if temp_dir is not None else (self.base_dir / ".tmp")

    @staticmethod
    def _strip_win_extended_prefix(path: Path) -> Path:
        raw = str(path)
        if raw.startswith("\\\\?\\") and not raw.startswith("\\\\?\\UNC\\"):
            return Path(raw[4:])
        return path

    def _resolve_safe(self, root: Path, key: str) -> Path:
        if not key or key.startswith(("/", "\\")) or ".." in Path(key).parts:
            raise StorageError("Invalid storage key")
        root_norm = self._strip_win_extended_prefix(root.resolve())
        target = self._strip_win_extended_prefix((root_norm / key).resolve())
        if not target.is_relative_to(root_norm):
            raise StorageError("Storage path escapes configured root")
        return target

    @staticmethod
    def _ensure_dir(path: Path) -> None:
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            if not path.is_dir():
                raise

    async def stage_stream(
        self,
        chunks: AsyncIterator[bytes],
        *,
        extension: str,
        max_bytes: int,
    ) -> StagedFile:
        ext = extension.strip().lower()
        if not _SAFE_EXT_RE.match(ext):
            raise StorageError(f"Unsafe file extension: {extension!r}")
        if max_bytes <= 0:
            raise StorageError("max_bytes must be positive")

        try:
            await asyncio.to_thread(self._ensure_dir, self.base_dir)
            await asyncio.to_thread(self._ensure_dir, self.temp_dir)
        except OSError as exc:
            raise StorageError("Failed to prepare upload storage directories") from exc

        temp_key = f"{uuid.uuid4().hex}.part"
        tmp_path = self._resolve_safe(self.temp_dir, temp_key)
        hasher = hashlib.sha256()
        total_bytes = 0

        try:
            handle = await asyncio.to_thread(open, tmp_path, "wb")
            try:
                async for chunk in chunks:
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise FileTooLargeError(
                            f"Uploaded file exceeds maximum allowed size of {max_bytes} bytes"
                        )
                    hasher.update(chunk)
                    await asyncio.to_thread(handle.write, chunk)
                await asyncio.to_thread(handle.flush)
                await asyncio.to_thread(os.fsync, handle.fileno())
            finally:
                await asyncio.to_thread(handle.close)

            if total_bytes == 0:
                raise EmptyFileError("Uploaded file is empty")

            return StagedFile(
                temp_key=temp_key,
                file_hash=hasher.hexdigest().lower(),
                file_size=total_bytes,
                extension=ext,
            )
        except (EmptyFileError, FileTooLargeError, StorageError):
            self._unlink_quietly(tmp_path)
            raise
        except OSError as exc:
            self._unlink_quietly(tmp_path)
            raise StorageError("Failed to stage uploaded file") from exc

    async def read_staged_bytes(self, staged: StagedFile) -> bytes:
        tmp_path = self._resolve_safe(self.temp_dir, staged.temp_key)
        try:
            return await asyncio.to_thread(tmp_path.read_bytes)
        except OSError as exc:
            raise StorageError("Failed to read staged file") from exc

    async def commit_staged(self, staged: StagedFile) -> StoredFile:
        tmp_path = self._resolve_safe(self.temp_dir, staged.temp_key)
        now = datetime.now(UTC)
        rel_dir = Path(f"{now.year:04d}") / f"{now.month:02d}"
        storage_key = (rel_dir / f"{uuid.uuid4().hex}{staged.extension}").as_posix()
        final_path = self._resolve_safe(self.base_dir, storage_key)

        try:
            await asyncio.to_thread(self._ensure_dir, final_path.parent)
            await asyncio.to_thread(os.replace, tmp_path, final_path)
        except OSError as exc:
            self._unlink_quietly(tmp_path)
            raise StorageError("Failed to commit uploaded file") from exc

        return StoredFile(
            storage_key=storage_key,
            file_hash=staged.file_hash,
            file_size=staged.file_size,
        )

    def cleanup_staged(self, staged: StagedFile) -> None:
        try:
            tmp_path = self._resolve_safe(self.temp_dir, staged.temp_key)
        except StorageError:
            return
        self._unlink_quietly(tmp_path)

    def read_bytes(self, storage_key: str) -> bytes:
        path = self._resolve_safe(self.base_dir, storage_key)
        try:
            return path.read_bytes()
        except OSError as exc:
            raise StorageError("Failed to read stored file") from exc

    def delete(self, storage_key: str) -> None:
        try:
            path = self._resolve_safe(self.base_dir, storage_key)
        except StorageError:
            return
        self._unlink_quietly(path)

    def exists(self, storage_key: str) -> bool:
        try:
            return self._resolve_safe(self.base_dir, storage_key).is_file()
        except StorageError:
            return False

    @staticmethod
    def _unlink_quietly(path: Path) -> None:
        try:
            if path.exists():
                path.unlink()
        except OSError as exc:
            # Never log absolute paths; surface the failure class for operators.
            logger.warning("Failed to delete file during storage cleanup (%s)", type(exc).__name__)
