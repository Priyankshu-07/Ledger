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
class StoredFile:
    """Internal storage metadata; storage_key is relative and never returned raw to clients."""

    storage_key: str
    file_hash: str
    file_size: int


class StorageBackend(ABC):
    @abstractmethod
    async def save_stream(
        self,
        chunks: AsyncIterator[bytes],
        *,
        extension: str,
        max_bytes: int,
    ) -> StoredFile:
        """Stream bytes into temporary storage, hash them, and commit atomically."""

    @abstractmethod
    def read_bytes(self, storage_key: str) -> bytes:
        """Read a previously committed file by its internal storage key."""

    @abstractmethod
    def delete(self, storage_key: str) -> None:
        """Remove a stored file if present (used for rollback / orphan cleanup)."""

    @abstractmethod
    def exists(self, storage_key: str) -> bool:
        """Return True if the internal storage key exists."""
