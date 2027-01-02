from __future__ import annotations

import hashlib
import os
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

from app.storage.base import EmptyFileError, FileTooLargeError, StorageBackend, StorageError, StoredFile

_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")


class LocalStorageBackend(StorageBackend):
    """Local filesystem storage with temp-file staging, atomic commit, and traversal guards."""

    def __init__(self, base_dir: Path, temp_dir: Path | None = None) -> None:
        self.base_dir = Path(base_dir).resolve()
        self.temp_dir = Path(temp_dir).resolve() if temp_dir is not None else (self.base_dir / ".tmp")

    def _resolve_safe(self, storage_key: str) -> Path:
        if not storage_key or storage_key.startswith(("/", "\\")) or ".." in Path(storage_key).parts:
            raise StorageError("Invalid storage key")
        target = (self.base_dir / storage_key).resolve()
        if not target.is_relative_to(self.base_dir):
            raise StorageError("Storage path escapes configured upload root")
        return target

    async def save_stream(
        self,
        chunks: AsyncIterator[bytes],
        *,
        extension: str,
        max_bytes: int,
    ) -> StoredFile:
        ext = extension.strip().lower()
        if not _SAFE_EXT_RE.match(ext):
            raise StorageError(f"Unsafe file extension: {extension!r}")
        if max_bytes <= 0:
            raise StorageError("max_bytes must be positive")

        try:
            self.base_dir.mkdir(parents=True, exist_ok=True)
            self.temp_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageError("Failed to prepare upload storage directories") from exc

        tmp_path = self.temp_dir / f"{uuid.uuid4().hex}.part"
        hasher = hashlib.sha256()
        total_bytes = 0

        try:
            with open(tmp_path, "wb") as handle:
                async for chunk in chunks:
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise FileTooLargeError(
                            f"Uploaded file exceeds maximum allowed size of {max_bytes} bytes"
                        )
                    hasher.update(chunk)
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())

            if total_bytes == 0:
                raise EmptyFileError("Uploaded file is empty")

            now = datetime.now(UTC)
            rel_dir = Path(f"{now.year:04d}") / f"{now.month:02d}"
            storage_key = (rel_dir / f"{uuid.uuid4().hex}{ext}").as_posix()
            final_path = self._resolve_safe(storage_key)
            final_path.parent.mkdir(parents=True, exist_ok=True)

            os.replace(tmp_path, final_path)
            return StoredFile(
                storage_key=storage_key,
                file_hash=hasher.hexdigest().lower(),
                file_size=total_bytes,
            )
        except (EmptyFileError, FileTooLargeError, StorageError):
            self._unlink_quietly(tmp_path)
            raise
        except OSError as exc:
            self._unlink_quietly(tmp_path)
            raise StorageError("Failed to store uploaded file") from exc

    def read_bytes(self, storage_key: str) -> bytes:
        path = self._resolve_safe(storage_key)
        try:
            return path.read_bytes()
        except OSError as exc:
            raise StorageError("Failed to read stored file") from exc

    def delete(self, storage_key: str) -> None:
        try:
            path = self._resolve_safe(storage_key)
        except StorageError:
            return
        self._unlink_quietly(path)

    def exists(self, storage_key: str) -> bool:
        try:
            return self._resolve_safe(storage_key).is_file()
        except StorageError:
            return False

    @staticmethod
    def _unlink_quietly(path: Path) -> None:
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass
