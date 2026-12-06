"""Unified marketing intelligence: explicit campaign <-> video mappings and combined analytics.

A relationship exists ONLY if the user created a mapping record. Nothing is inferred from names, dates or text,
and no causal claim is made: combined views show observed values side by side.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import Campaign, CampaignVideoMapping, YoutubeComment, YoutubeVideo
from . import ads_service, sentiment_service
from .common import Conflict, ValidationFailed, get_owned

CAVEATS = (
    "Observed values only. A mapping is a link you asserted; it is not evidence that the video's audience is the "
    "campaign's audience, and nothing here shows that sentiment causes changes in clicks, conversions or revenue.",
)


def create_mapping(db: Session, owner_id, campaign_id, video_pk, note: str | None) -> CampaignVideoMapping:
    campaign = get_owned(db, Campaign, campaign_id, owner_id)
    video = get_owned(db, YoutubeVideo, video_pk, owner_id)
    note = (note or "").strip()
    if len(note) > 300:
        raise ValidationFailed("The note must be at most 300 characters.", {"note": ["Too long."]})
    mapping = CampaignVideoMapping(owner_id=owner_id, campaign_id=campaign.id, video_pk=video.id, note=note or None)
    db.add(mapping)
    try:
        db.flush()
    except IntegrityError as error:
        db.rollback()
        raise Conflict("This campaign is already linked to this video.") from error
    return mapping


def delete_mapping(db: Session, owner_id, mapping_id) -> None:
    db.delete(get_owned(db, CampaignVideoMapping, mapping_id, owner_id))
    db.flush()


def list_mappings(db: Session, owner_id) -> list[dict]:
    rows = db.execute(select(CampaignVideoMapping, Campaign, YoutubeVideo)
                      .join(Campaign, (Campaign.id == CampaignVideoMapping.campaign_id) & (Campaign.owner_id == owner_id))
                      .join(YoutubeVideo, (YoutubeVideo.id == CampaignVideoMapping.video_pk) & (YoutubeVideo.owner_id == owner_id))
                      .where(CampaignVideoMapping.owner_id == owner_id).order_by(CampaignVideoMapping.created_at.desc())).all()
    return [{"mapping": m, "campaign": c, "video": v} for m, c, v in rows]


def combined(db: Session, owner_id, mapping_id, grain: str = "month") -> dict:
    """Sentiment and campaign performance for one explicit mapping, with a period-overlap check."""
    mapping = get_owned(db, CampaignVideoMapping, mapping_id, owner_id)
    campaign = get_owned(db, Campaign, mapping.campaign_id, owner_id)
    video = get_owned(db, YoutubeVideo, mapping.video_pk, owner_id)
    totals = next(t for t in ads_service.campaign_totals(db, owner_id) if t["campaign"].id == campaign.id)
    dist = sentiment_service.distribution(db, owner_id, video.id)
    trend = sentiment_service.trend(db, owner_id, video.id, grain)
    series = ads_service.campaign_series(db, owner_id, campaign.id, "month" if grain in ("month", "year") else grain)
    first, last = db.execute(select(func.min(YoutubeComment.published_at), func.max(YoutubeComment.published_at)).where(
        YoutubeComment.owner_id == owner_id, YoutubeComment.video_pk == video.id)).one()
    overlap = None
    if first and last and totals["first_day"] and totals["last_day"]:
        overlap = first.date() <= totals["last_day"] and totals["first_day"] <= last.date()
    return {"mapping": mapping, "campaign": campaign, "video": video, "performance": totals, "distribution": dist,
            "trend": trend, "campaign_series": series, "comment_period": (first, last),
            "campaign_period": (totals["first_day"], totals["last_day"]), "periods_overlap": overlap, "caveats": CAVEATS}


def independent_summary(db: Session, owner_id) -> dict:
    """What to show when no mapping exists: separate, clearly independent sentiment and campaign analytics."""
    videos = sentiment_service.list_videos(db, owner_id)
    campaigns = ads_service.campaign_totals(db, owner_id)
    return {"videos": videos, "campaigns": campaigns, "platforms": ads_service.platform_totals(campaigns)}
