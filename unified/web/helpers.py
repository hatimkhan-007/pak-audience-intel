"""Small helpers shared by the blueprints."""

from __future__ import annotations

from flask import g, request

from ..services import imports
from ..services.common import ValidationFailed
from . import settings


def owner_id():
    return g.user.id


def page_arg(default: int = 1, maximum: int = 100000) -> int:
    try:
        return min(max(int(request.args.get("page", default)), 1), maximum)
    except ValueError:
        return default


def stored_upload(field: str = "file") -> imports.StoredFile:
    """Validate and store the uploaded file in the multipart field ``field`` for the current user."""
    upload = request.files.get(field)
    if upload is None or not upload.filename:
        raise ValidationFailed("Choose a CSV file to upload.", {field: ["Required."]})
    config = settings()
    return imports.save_upload(upload.stream, upload.filename, owner_id(), config.upload_dir, config.max_upload_mb * 1024 * 1024)


def csv_safe(value) -> str:
    """Neutralise spreadsheet formula injection in exported cells."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text
