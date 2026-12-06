"""Shared service helpers: errors and ownership-checked lookups."""

from __future__ import annotations

import uuid
from typing import TypeVar

from sqlalchemy.orm import Session

T = TypeVar("T")


class ServiceError(Exception):
    """Base class for errors that map to an HTTP status."""

    status_code = 400

    def __init__(self, message: str, field_errors: dict[str, list[str]] | None = None):
        super().__init__(message)
        self.message = message
        self.field_errors = field_errors or {}


class ValidationFailed(ServiceError):
    status_code = 422


class NotFound(ServiceError):
    """Also used for rows owned by someone else, so existence is never revealed (IDOR protection)."""

    status_code = 404

    def __init__(self, message: str = "Not found."):
        super().__init__(message)


class Conflict(ServiceError):
    status_code = 409


def parse_uuid(value) -> uuid.UUID:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError) as error:
        raise NotFound() from error


def get_owned(db: Session, model: type[T], object_id, owner_id) -> T:
    """Fetch a row only if it belongs to ``owner_id``; otherwise behave exactly as if it did not exist."""
    row = db.get(model, parse_uuid(object_id))
    if row is None or getattr(row, "owner_id", None) != owner_id:
        raise NotFound()
    return row
