"""Shared import infrastructure: safe file storage, checksums and import-job bookkeeping."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import ImportJob, ImportRejection
from .common import Conflict, ValidationFailed

MAX_STORED_REJECTIONS = 500
SNIFF_BYTES = 64 * 1024
ALLOWED_SUFFIXES = {".csv"}


@dataclass
class StoredFile:
    path: Path
    sha256: str
    size: int
    display_name: str


@dataclass
class Tally:
    """Row accounting for one import."""

    total: int = 0
    accepted: int = 0
    rejected: int = 0
    duplicate: int = 0
    rejections: list[tuple[int, str, str]] = field(default_factory=list)

    def reject(self, row_number: int, reason: str, raw: str = "") -> None:
        self.rejected += 1
        if len(self.rejections) < MAX_STORED_REJECTIONS:
            self.rejections.append((row_number, reason[:300], raw[:500]))

    def duplicate_row(self, row_number: int, reason: str) -> None:
        self.duplicate += 1
        if len(self.rejections) < MAX_STORED_REJECTIONS:
            self.rejections.append((row_number, reason[:300], ""))


def clean_filename(name: str | None) -> str:
    base = os.path.basename((name or "upload.csv").replace("\\", "/"))
    base = re.sub(r"[^\w.\- ]", "_", base)[:200].strip() or "upload.csv"
    return base


def save_upload(stream, filename: str | None, owner_id: uuid.UUID, upload_dir: Path, max_bytes: int) -> StoredFile:
    """Validate and persist an uploaded CSV under a content-addressed name (the client filename is never a path)."""
    display = clean_filename(filename)
    if Path(display).suffix.lower() not in ALLOWED_SUFFIXES:
        raise ValidationFailed("Only .csv files are accepted.")
    owner_dir = upload_dir / str(owner_id)
    owner_dir.mkdir(parents=True, exist_ok=True)
    digest, size, head = hashlib.sha256(), 0, b""
    handle, tmp_name = tempfile.mkstemp(dir=owner_dir, suffix=".part")
    try:
        with os.fdopen(handle, "wb") as out:
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise ValidationFailed(f"The file is larger than the {max_bytes // (1024 * 1024)} MB upload limit.")
                if len(head) < SNIFF_BYTES:
                    head += chunk[: SNIFF_BYTES - len(head)]
                digest.update(chunk)
                out.write(chunk)
        if size == 0:
            raise ValidationFailed("The file is empty.")
        if b"\x00" in head:
            raise ValidationFailed("The file does not look like a text CSV.")
        try:
            head.decode("utf-8-sig")
        except UnicodeDecodeError as error:
            if error.start < len(head) - 4:
                raise ValidationFailed("The file must be UTF-8 encoded text.") from error
        final = owner_dir / f"{digest.hexdigest()}.csv"
        if final.exists():
            os.unlink(tmp_name)
        else:
            os.replace(tmp_name, final)
        return StoredFile(final, digest.hexdigest(), size, display)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def start_job(db: Session, owner_id: uuid.UUID, kind: str, stored: StoredFile) -> ImportJob:
    """Create a job; refuse if the same user already imported the same file for the same purpose."""
    previous = db.scalar(select(ImportJob).where(
        ImportJob.owner_id == owner_id, ImportJob.kind == kind, ImportJob.file_sha256 == stored.sha256,
        ImportJob.status.in_(("completed", "completed_with_errors"))))
    if previous is not None:
        when = previous.finished_at or previous.started_at
        raise Conflict(f"This exact file was already imported on {when:%Y-%m-%d %H:%M} UTC "
                       f"({previous.rows_accepted} rows accepted). Nothing was changed.")
    job = ImportJob(owner_id=owner_id, kind=kind, filename=stored.display_name, file_sha256=stored.sha256,
                    storage_ref=str(stored.path), status="running")
    db.add(job)
    db.flush()
    return job


def finish_job(db: Session, job: ImportJob, tally: Tally, summary: dict | None = None) -> ImportJob:
    job.rows_total, job.rows_accepted = tally.total, tally.accepted
    job.rows_rejected, job.rows_duplicate = tally.rejected, tally.duplicate
    job.summary = summary or {}
    job.status = "completed_with_errors" if (tally.rejected or tally.duplicate) else "completed"
    job.finished_at = datetime.now(timezone.utc)
    for row_number, reason, raw in tally.rejections:
        db.add(ImportRejection(owner_id=job.owner_id, job_id=job.id, row_number=row_number, reason=reason,
                               raw_excerpt=raw or None))
    db.flush()
    return job


def fail_job(db: Session, job: ImportJob, message: str) -> ImportJob:
    job.status = "failed"
    job.error_message = message[:1000]
    job.finished_at = datetime.now(timezone.utc)
    db.flush()
    return job
