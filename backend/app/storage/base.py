from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass


class StorageError(RuntimeError):
    """Base error for upload storage operations."""


class EmptyFileError(StorageError):
    """Raised when an uploaded file has zero bytes."""


class FileTooLargeError(StorageError):
    """Raised when an uploaded file exceeds the configured byte limit."""


@dataclass(frozen=True, slots=True)
class StagedFile:
    """Temporary staged file metadata prior to validation and atomic commit."""

    temp_key: str
    file_hash: str
    file_size: int
    extension: str


@dataclass(frozen=True, slots=True)
class StoredFile:
    """Internal storage metadata; storage_key is relative and never returned raw to clients."""

    storage_key: str
    file_hash: str
    file_size: int


class StorageBackend(ABC):
    @abstractmethod
    async def stage_stream(
        self,
        chunks: AsyncIterator[bytes],
        *,
        extension: str,
        max_bytes: int,
    ) -> StagedFile:
        """Stream bytes into temporary storage and compute SHA-256 without committing."""

    @abstractmethod
    async def read_staged_bytes(self, staged: StagedFile) -> bytes:
        """Read bytes from a staged temporary file for validation/parsing."""

    @abstractmethod
    async def commit_staged(self, staged: StagedFile) -> StoredFile:
        """Atomically promote a validated staged file into final storage."""

    @abstractmethod
    def cleanup_staged(self, staged: StagedFile) -> None:
        """Remove a staged temporary file when validation fails."""

    async def save_stream(
        self,
        chunks: AsyncIterator[bytes],
        *,
        extension: str,
        max_bytes: int,
    ) -> StoredFile:
        """Stage and immediately commit a stream atomically."""
        staged = await self.stage_stream(chunks, extension=extension, max_bytes=max_bytes)
        try:
            return await self.commit_staged(staged)
        except Exception:
            self.cleanup_staged(staged)
            raise

    @abstractmethod
    def read_bytes(self, storage_key: str) -> bytes:
        """Read a previously committed file by its internal storage key."""

    @abstractmethod
    def delete(self, storage_key: str) -> None:
        """Remove a stored file if present (used for rollback / orphan cleanup)."""

    @abstractmethod
    def exists(self, storage_key: str) -> bool:
        """Return True if the internal storage key exists."""
