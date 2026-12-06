"""Combined marketing intelligence: explicit campaign <-> video mappings and side-by-side analytics."""

from __future__ import annotations

from flask import Blueprint, redirect, render_template, request, url_for

from ..services import ads_service, sentiment_service
from ..services import unified_service as svc
from ..services.common import ServiceError
from . import charts, get_db
from .helpers import owner_id

bp = Blueprint("unified", __name__, url_prefix="/unified", template_folder="templates")


def _overview(error=None, status=200):
    db, owner = get_db(), owner_id()
    mappings = svc.list_mappings(db, owner)
    independent = None if mappings else svc.independent_summary(db, owner)
    campaigns = ads_service.campaign_totals(db, owner)
    videos = sentiment_service.list_videos(db, owner)
    return render_template("unified/overview.html", page="unified", mappings=mappings, independent=independent,
                           campaigns=campaigns, videos=videos, error=error), status


@bp.get("")
def overview():
    return _overview()


@bp.post("/mappings")
def create_mapping():
    try:
        mapping = svc.create_mapping(get_db(), owner_id(), request.form.get("campaign_id"), request.form.get("video_id"),
                                     request.form.get("note"))
    except ServiceError as error:
        get_db().rollback()
        return _overview(error.message, error.status_code)
    return redirect(url_for("unified.detail", mapping_id=mapping.id))


@bp.post("/mappings/<mapping_id>/delete")
def delete_mapping(mapping_id):
    svc.delete_mapping(get_db(), owner_id(), mapping_id)
    return redirect(url_for("unified.overview"))


@bp.get("/mappings/<mapping_id>")
def detail(mapping_id):
    grain = request.args.get("grain", "month")
    data = svc.combined(get_db(), owner_id(), mapping_id, grain if grain in ("day", "week", "month") else "month")
    series = data["campaign_series"]
    labels = [p["period"].strftime("%Y-%m-%d") for p in series]
    cfg = dict(
        dist=charts.sentiment_doughnut(data["distribution"]["counts"]),
        trend=charts.sentiment_trend(data["trend"]["series"]),
        money=charts.lines(labels, {"Spend": [round(p["spend"], 2) for p in series], "Revenue": [round(p["revenue"], 2) for p in series]}),
        funnel=charts.lines(labels, {"Clicks": [p["clicks"] for p in series], "Conversions": [p["conversions"] for p in series]}))
    return render_template("unified/detail.html", page="unified", data=data, grain=grain, charts=cfg)
