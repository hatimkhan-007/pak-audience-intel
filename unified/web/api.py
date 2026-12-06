"""Read-only JSON API (cookie-authenticated). Every query is scoped to the signed-in user."""

from __future__ import annotations

from flask import Blueprint, jsonify, request
from sqlalchemy import select

from ..models import Campaign, OptimizationRun, YoutubeVideo
from ..services import ads_service, sentiment_service, unified_service
from ..services.common import get_owned
from . import get_db
from .helpers import owner_id

bp = Blueprint("api", __name__, url_prefix="/api/v1")


def _iso(value):
    return value.isoformat() if value is not None else None


@bp.get("/me")
def me():
    from flask import g
    u = g.user
    return jsonify(id=str(u.id), full_name=u.full_name, email=u.email, role=u.role, created_at=_iso(u.created_at),
                   last_login_at=_iso(u.last_login_at))


@bp.get("/videos")
def videos():
    return jsonify([{"id": str(v["video"].id), "video_id": v["video"].video_id, "title": v["video"].title,
                     "channel_name": v["video"].channel_name, "comments": v["comments"],
                     "latest_analysis": None if v["latest"] is None else {
                         "positive_pct": float(v["latest"].positive_pct), "neutral_pct": float(v["latest"].neutral_pct),
                         "negative_pct": float(v["latest"].negative_pct), "analyzed_at": _iso(v["latest"].analyzed_at)}}
                    for v in sentiment_service.list_videos(get_db(), owner_id())])


@bp.get("/videos/<video_id>/sentiment")
def video_sentiment(video_id):
    db, owner = get_db(), owner_id()
    video = get_owned(db, YoutubeVideo, video_id, owner)
    grain = request.args.get("grain", "month")
    trend = sentiment_service.trend(db, owner, video.id, grain)
    return jsonify(video_id=video.video_id, distribution=sentiment_service.distribution(db, owner, video.id),
                   trend=[{**p, "period": _iso(p["period"])} for p in trend["series"]], undated_comments=trend["undated"],
                   engagement=sentiment_service.engagement(db, owner, video.id))


@bp.get("/campaigns")
def campaigns():
    rows = ads_service.campaign_totals(get_db(), owner_id(), request.args.get("dataset") or None, request.args.get("platform") or None)
    return jsonify([{"id": str(r["campaign"].id), "key": r["campaign"].external_key, "name": r["campaign"].name,
                     "platform": r["campaign"].platform, "objective": r["campaign"].objective, "status": r["campaign"].status,
                     "budget": float(r["campaign"].budget), "budget_is_simulated": r["campaign"].budget_is_simulated,
                     **{k: r[k] for k in ("impressions", "clicks", "conversions", "spend", "revenue", "ctr", "cpc", "cpa", "cvr", "roas", "cpm")}}
                    for r in rows])


@bp.get("/campaigns/<campaign_id>")
def campaign(campaign_id):
    db, owner = get_db(), owner_id()
    campaign = get_owned(db, Campaign, campaign_id, owner)
    return jsonify(id=str(campaign.id), key=campaign.external_key, name=campaign.name, platform=campaign.platform,
                   objective=campaign.objective, status=campaign.status, budget=float(campaign.budget),
                   series=[{**p, "period": _iso(p["period"])} for p in ads_service.campaign_series(db, owner, campaign.id)])


@bp.get("/optimizations")
def optimizations():
    return jsonify([{"id": str(r.id), "level": r.level, "total_daily_budget": float(r.total_budget),
                     "expected_revenue_current": r.expected_revenue_current, "expected_revenue_optimized": r.expected_revenue_optimized,
                     "created_at": _iso(r.created_at), "kind": "model estimate"} for r in ads_service.list_runs(get_db(), owner_id())])


@bp.get("/unified/<mapping_id>")
def unified(mapping_id):
    data = unified_service.combined(get_db(), owner_id(), mapping_id)
    perf = data["performance"]
    return jsonify(mapping_id=str(data["mapping"].id), campaign=data["campaign"].external_key, video=data["video"].video_id,
                   sentiment=data["distribution"], performance={k: perf[k] for k in ("impressions", "clicks", "conversions", "spend", "revenue", "ctr", "cpc", "cpa", "cvr", "roas", "cpm")},
                   periods_overlap=data["periods_overlap"], caveats=list(data["caveats"]), kind="observed")
