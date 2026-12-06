"""Project 1 pages: YouTube videos, comments, sentiment analytics and imports."""

from __future__ import annotations

from flask import Blueprint, redirect, render_template, request, url_for

from ..services import imports as import_service
from ..services import sentiment_service as svc
from ..services.common import ServiceError, get_owned
from ..models import YoutubeVideo
from . import charts, get_db, settings
from .helpers import owner_id, page_arg, stored_upload

bp = Blueprint("sentiment", __name__, url_prefix="/sentiment", template_folder="templates")
DEFAULT_METHOD = "Project 1 YouTube Comment Sentiment Analyzer (labels as exported)"


def _overview(error: str | None = None, field_errors: dict | None = None, status: int = 200):
    html = render_template("sentiment/overview.html", page="sentiment", videos=svc.list_videos(get_db(), owner_id()),
                           default_method=DEFAULT_METHOD, error=error, errors=field_errors or {})
    return html, status


@bp.get("")
def overview():
    return _overview()


def _run_import(importer):
    try:
        job = importer()
    except ServiceError as error:
        return _overview(error.message, error.field_errors, error.status_code)
    return redirect(url_for("imports.detail", job_id=job.id))


@bp.post("/import/comments")
def import_comments():
    def importer():
        return svc.import_comments(get_db(), owner_id(), stored_upload(), settings().secret_key, request.form.get("method", DEFAULT_METHOD))
    return _run_import(importer)


@bp.post("/import/metadata")
def import_metadata():
    return _run_import(lambda: svc.import_video_metadata(get_db(), owner_id(), stored_upload()))


@bp.post("/import/results")
def import_results():
    return _run_import(lambda: svc.import_aggregated_results(get_db(), owner_id(), stored_upload()))


@bp.get("/videos/<video_id>")
def video_detail(video_id):
    db, owner = get_db(), owner_id()
    video = get_owned(db, YoutubeVideo, video_id, owner)
    grain = request.args.get("grain", "month")
    sentiment = request.args.get("sentiment") or None
    search = (request.args.get("q") or "").strip() or None
    page = page_arg()
    dist = svc.distribution(db, owner, video.id)
    try:
        trend = svc.trend(db, owner, video.id, grain)
    except ServiceError:
        grain, trend = "month", svc.trend(db, owner, video.id, "month")
    comments, total = svc.comments_page(db, owner, video.id, sentiment, search, page)
    history = svc.analysis_history(db, owner, video.id)
    comparison = None
    if request.args.get("older") and request.args.get("newer"):
        try:
            comparison = svc.compare_analyses(db, owner, request.args["older"], request.args["newer"])
        except ServiceError:
            comparison = None
    engagement = svc.engagement(db, owner, video.id)
    return render_template(
        "sentiment/video.html", page="sentiment", video=video, dist=dist, trend=trend, grain=grain, history=history,
        comparison=comparison, engagement=engagement, extremes=svc.trend_extremes(trend["series"]),
        top_pos=svc.top_comments(db, owner, video.id, "Positive", 5), top_neg=svc.top_comments(db, owner, video.id, "Negative", 5),
        comments=comments, total=total, pages=max(1, -(-total // 25)), pg=page, sentiment=sentiment, q=search or "",
        charts=dict(dist=charts.sentiment_doughnut(dist["counts"]), trend=charts.sentiment_trend(trend["series"]),
                    share=charts.sentiment_trend(trend["series"], percent=True),
                    likes=charts.simple_bar([e["sentiment"] for e in engagement], [round(e["avg_likes"], 2) for e in engagement],
                                            "Average likes per comment", "#e9a23b")))


@bp.post("/videos/<video_id>/edit")
def edit_video(video_id):
    try:
        svc.update_video(get_db(), owner_id(), video_id, request.form.get("title", ""), request.form.get("channel_name", ""),
                         request.form.get("url", ""))
    except ServiceError as error:
        get_db().rollback()
        return render_template("error.html", page="sentiment", code=error.status_code, msg=error.message), error.status_code
    return redirect(url_for("sentiment.video_detail", video_id=video_id))


@bp.post("/videos/<video_id>/delete")
def delete_video(video_id):
    svc.delete_video(get_db(), owner_id(), video_id)
    return redirect(url_for("sentiment.overview"))
