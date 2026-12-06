"""Import history: every upload, with accepted/rejected/duplicate counts and rejection reasons."""

from __future__ import annotations

import csv
import io

from flask import Blueprint, Response, render_template
from sqlalchemy import select

from ..models import ImportJob, ImportRejection
from ..services.common import get_owned
from . import get_db
from .helpers import csv_safe, owner_id

bp = Blueprint("imports", __name__, url_prefix="/imports", template_folder="templates")


@bp.get("")
def history():
    jobs = get_db().scalars(select(ImportJob).where(ImportJob.owner_id == owner_id()).order_by(ImportJob.started_at.desc()).limit(200))
    return render_template("imports/history.html", page="imports", jobs=list(jobs))


@bp.get("/<job_id>")
def detail(job_id):
    db, owner = get_db(), owner_id()
    job = get_owned(db, ImportJob, job_id, owner)
    rejections = list(db.scalars(select(ImportRejection).where(ImportRejection.job_id == job.id, ImportRejection.owner_id == owner)
                                 .order_by(ImportRejection.row_number).limit(200)))
    return render_template("imports/detail.html", page="imports", job=job, rejections=rejections)


@bp.get("/<job_id>/rejections.csv")
def rejections_csv(job_id):
    db, owner = get_db(), owner_id()
    job = get_owned(db, ImportJob, job_id, owner)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["row_number", "reason", "excerpt"])
    for r in db.scalars(select(ImportRejection).where(ImportRejection.job_id == job.id, ImportRejection.owner_id == owner)
                        .order_by(ImportRejection.row_number)):
        writer.writerow([r.row_number, csv_safe(r.reason), csv_safe(r.raw_excerpt)])
    return Response(buffer.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="import-{str(job.id)[:8]}-rejections.csv"'})
