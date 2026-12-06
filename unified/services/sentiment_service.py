"""Project 1 (YouTube comment sentiment): validated import, persistence and analytics.

Original labels, scores, confidences, timestamps and engagement counts are preserved exactly as supplied.
Commenter handles are never stored: only a keyed one-way hash (enough to count distinct commenters).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pandas as pd
from sqlalchemy import Float, case, cast, func, insert, select
from sqlalchemy.orm import Session

from ..models import ImportJob, SentimentAnalysis, YoutubeComment, YoutubeVideo
from . import imports
from .common import Conflict, NotFound, ValidationFailed, get_owned

CHUNK_ROWS = 5000
MAX_COMMENT_CHARS = 10_000
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
LABELS = {"positive": "Positive", "neutral": "Neutral", "negative": "Negative"}
LABEL_ORDER = ("Positive", "Neutral", "Negative")
COLUMN_ALIASES = {
    "comment_id": ("comment_id", "id", "source_comment_id"),
    "video_id": ("video_id", "videoid"),
    "comment": ("comment", "comment_text", "text", "original_comment"),
    "clean_comment": ("clean_comment", "clean_text", "cleaned_comment"),
    "author": ("author", "author_name", "commenter"),
    "published_at": ("published_at", "publishedat", "timestamp", "date"),
    "like_count": ("like_count", "likes", "likecount"),
    "reply_count": ("reply_count", "replies", "replycount"),
    "sentiment": ("sentiment", "label", "sentiment_label"),
    "sentiment_score": ("sentiment_score", "score"),
    "confidence": ("confidence", "confidence_score"),
}
REQUIRED = ("comment_id", "video_id", "comment", "sentiment")
GRAINS = {"day": "day", "week": "week", "month": "month", "year": "year"}


def map_columns(columns) -> dict[str, str]:
    """canonical name -> actual column name, using the alias table (case-insensitive)."""
    lowered = {str(c).strip().lower(): c for c in columns}
    mapping = {}
    for canonical, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in lowered:
                mapping[canonical] = lowered[alias]
                break
    missing = [c for c in REQUIRED if c not in mapping]
    if missing:
        raise ValidationFailed("The file is missing required columns: " + ", ".join(missing) + ". "
                               "Expected at least comment_id, video_id, comment and sentiment.")
    return mapping


def author_hash(secret: str, author: str) -> str | None:
    author = (author or "").strip()
    return hmac.new(secret.encode(), author.encode(), hashlib.sha256).hexdigest() if author else None


def _to_int(value: str, field: str) -> int:
    value = (value or "").strip()
    if value == "":
        return 0
    try:
        number = float(value)
    except ValueError as error:
        raise ValueError(f"{field} is not a number: {value[:30]!r}") from error
    if number < 0 or number != int(number):
        raise ValueError(f"{field} must be a non-negative whole number")
    return int(number)


def _to_float(value: str, field: str, low: float, high: float) -> float | None:
    value = (value or "").strip()
    if value == "":
        return None
    try:
        number = float(value)
    except ValueError as error:
        raise ValueError(f"{field} is not a number: {value[:30]!r}") from error
    if not low <= number <= high or number != number:
        raise ValueError(f"{field} must be between {low:g} and {high:g}")
    return number


def validate_row(raw: dict[str, str], secret: str) -> dict:
    """Return a clean row dict or raise ValueError with a precise reason."""
    comment_id = (raw.get("comment_id") or "").strip()
    if not 1 <= len(comment_id) <= 80:
        raise ValueError("comment_id is missing or longer than 80 characters")
    video_id = (raw.get("video_id") or "").strip()
    if not VIDEO_ID_RE.match(video_id):
        raise ValueError("video_id is missing or not a valid YouTube video id")
    text = (raw.get("comment") or "").strip()
    if not text:
        raise ValueError("comment text is empty")
    if len(text) > MAX_COMMENT_CHARS:
        raise ValueError(f"comment text is longer than {MAX_COMMENT_CHARS} characters")
    label = LABELS.get((raw.get("sentiment") or "").strip().lower())
    if label is None:
        raise ValueError(f"unrecognised sentiment label {(raw.get('sentiment') or '')[:20]!r}")
    published = None
    stamp = (raw.get("published_at") or "").strip()
    if stamp:
        parsed = pd.to_datetime(stamp, utc=True, errors="coerce")
        if pd.isna(parsed):
            raise ValueError(f"published_at could not be parsed: {stamp[:30]!r}")
        published = parsed.to_pydatetime()
    clean = (raw.get("clean_comment") or "").strip()
    return {
        "source_comment_id": comment_id, "video_id": video_id, "comment_text": text,
        "clean_text": clean[:MAX_COMMENT_CHARS] or None, "author_hash": author_hash(secret, raw.get("author", "")),
        "like_count": _to_int(raw.get("like_count", ""), "like_count"),
        "reply_count": _to_int(raw.get("reply_count", ""), "reply_count"),
        "published_at": published, "sentiment": label,
        "sentiment_score": _to_float(raw.get("sentiment_score", ""), "sentiment_score", -1, 1),
        "confidence": _to_float(raw.get("confidence", ""), "confidence", 0, 1),
    }


def _get_or_create_video(db: Session, owner_id, video_id: str, cache: dict[str, YoutubeVideo]) -> YoutubeVideo:
    if video_id not in cache:
        video = db.scalar(select(YoutubeVideo).where(YoutubeVideo.owner_id == owner_id, YoutubeVideo.video_id == video_id))
        if video is None:
            video = YoutubeVideo(owner_id=owner_id, video_id=video_id, url=f"https://www.youtube.com/watch?v={video_id}")
            db.add(video)
            db.flush()
        cache[video_id] = video
    return cache[video_id]


def create_analysis(db: Session, owner_id, video: YoutubeVideo, method: str, job: ImportJob | None = None,
                    source: str = "comments") -> SentimentAnalysis:
    """Snapshot the current comment statistics of a video as a historical analysis record."""
    total, avg_score, avg_conf = db.execute(select(
        func.count(YoutubeComment.id), func.avg(YoutubeComment.sentiment_score), func.avg(YoutubeComment.confidence))
        .where(YoutubeComment.owner_id == owner_id, YoutubeComment.video_pk == video.id)).one()
    counts = dict(db.execute(select(YoutubeComment.sentiment, func.count()).where(
        YoutubeComment.owner_id == owner_id, YoutubeComment.video_pk == video.id).group_by(YoutubeComment.sentiment)).all())
    return _store_analysis(db, owner_id, video, total, counts.get("Positive", 0), counts.get("Negative", 0),
                           counts.get("Neutral", 0), avg_score, avg_conf, method, job, source)


def _store_analysis(db, owner_id, video, total, pos, neg, neu, avg_score, avg_conf, method, job, source):
    def pct(n):
        return Decimal(n * 100 / total).quantize(Decimal("0.001")) if total else Decimal("0")
    analysis = SentimentAnalysis(
        owner_id=owner_id, video_pk=video.id, import_job_id=job.id if job else None, total_comments=total,
        positive_count=pos, negative_count=neg, neutral_count=neu, positive_pct=pct(pos), negative_pct=pct(neg),
        neutral_pct=pct(neu), avg_sentiment_score=float(avg_score) if avg_score is not None else None,
        avg_confidence=float(avg_conf) if avg_conf is not None else None, method=method[:200], source=source,
        analyzed_at=datetime.now(timezone.utc))
    db.add(analysis)
    db.flush()
    return analysis


def import_comments(db: Session, owner_id, stored: imports.StoredFile, secret: str, method: str) -> ImportJob:
    """Import a classified-comments CSV. Atomic: either all accepted rows are saved or none (job marked failed)."""
    method = (method or "").strip()
    if not 3 <= len(method) <= 200:
        raise ValidationFailed("Describe the analysis method (3 to 200 characters).", {"method": ["Required."]})
    job = imports.start_job(db, owner_id, "youtube_comments", stored)
    tally = imports.Tally()
    try:
        with db.begin_nested():
            header = pd.read_csv(stored.path, nrows=0, encoding="utf-8-sig")
            mapping = map_columns(header.columns)
            rename = {actual: canonical for canonical, actual in mapping.items()}
            videos: dict[str, YoutubeVideo] = {}
            touched: set[uuid.UUID] = set()
            seen: set[tuple[str, str]] = set()
            row_number = 1
            reader = pd.read_csv(stored.path, chunksize=CHUNK_ROWS, dtype=str, keep_default_na=False, encoding="utf-8-sig",
                                 usecols=list(mapping.values()), on_bad_lines="skip")
            for chunk in reader:
                chunk = chunk.rename(columns=rename)
                fresh: dict[str, list[dict]] = {}
                for raw in chunk.to_dict("records"):
                    row_number += 1
                    tally.total += 1
                    try:
                        row = validate_row(raw, secret)
                    except ValueError as error:
                        tally.reject(row_number, str(error), (raw.get("comment") or "")[:120])
                        continue
                    key = (row["video_id"], row["source_comment_id"])
                    if key in seen:
                        tally.duplicate_row(row_number, f"duplicate comment_id {key[1]} within the file")
                        continue
                    seen.add(key)
                    fresh.setdefault(row["video_id"], []).append((row_number, row))
                for video_id, items in fresh.items():
                    video = _get_or_create_video(db, owner_id, video_id, videos)
                    ids = [r["source_comment_id"] for _, r in items]
                    existing = set(db.scalars(select(YoutubeComment.source_comment_id).where(
                        YoutubeComment.video_pk == video.id, YoutubeComment.source_comment_id.in_(ids))))
                    batch = []
                    for number, row in items:
                        if row["source_comment_id"] in existing:
                            tally.duplicate_row(number, f"comment {row['source_comment_id']} was already imported")
                            continue
                        record = {k: v for k, v in row.items() if k != "video_id"}
                        record.update(owner_id=owner_id, video_pk=video.id, import_job_id=job.id)
                        batch.append(record)
                    if batch:
                        db.execute(insert(YoutubeComment), batch)
                        tally.accepted += len(batch)
                        touched.add(video.id)
            if tally.total == 0:
                raise ValidationFailed("The file contains no data rows.")
            analyses = []
            for video in videos.values():
                if video.id in touched:
                    analyses.append(str(create_analysis(db, owner_id, video, method, job).id))
            summary = {"videos": sorted(videos), "analyses": analyses, "method": method}
    except ValidationFailed as error:
        imports.fail_job(db, job, error.message)
        raise
    except Exception as error:
        imports.fail_job(db, job, f"Unexpected error: {type(error).__name__}")
        raise
    return imports.finish_job(db, job, tally, summary)


# ------------------------------------------------------------------ other import types
VIDEO_META_COLUMNS = ("video_id", "title", "channel_id", "channel_name", "url", "published_at")


def import_video_metadata(db: Session, owner_id, stored: imports.StoredFile) -> ImportJob:
    """Create or update video metadata (title, channel, URL, publish date) from a CSV."""
    job = imports.start_job(db, owner_id, "youtube_video_metadata", stored)
    tally = imports.Tally()
    try:
        with db.begin_nested():
            frame = pd.read_csv(stored.path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
            lowered = {c.strip().lower(): c for c in frame.columns}
            if "video_id" not in lowered:
                raise ValidationFailed("The file needs a video_id column (optional: title, channel_id, channel_name, url, published_at).")
            for index, raw in enumerate(frame.to_dict("records"), start=2):
                tally.total += 1
                row = {k: (raw.get(lowered[k], "") or "").strip() for k in VIDEO_META_COLUMNS if k in lowered}
                if not VIDEO_ID_RE.match(row.get("video_id", "")):
                    tally.reject(index, "video_id is missing or invalid", str(raw)[:200])
                    continue
                published = None
                if row.get("published_at"):
                    parsed = pd.to_datetime(row["published_at"], utc=True, errors="coerce")
                    if pd.isna(parsed):
                        tally.reject(index, "published_at could not be parsed", str(raw)[:200])
                        continue
                    published = parsed.to_pydatetime()
                video = db.scalar(select(YoutubeVideo).where(YoutubeVideo.owner_id == owner_id,
                                                             YoutubeVideo.video_id == row["video_id"]))
                if video is None:
                    video = YoutubeVideo(owner_id=owner_id, video_id=row["video_id"])
                    db.add(video)
                for column, limit in (("title", 300), ("channel_id", 64), ("channel_name", 200), ("url", 500)):
                    if row.get(column):
                        setattr(video, column, row[column][:limit])
                if published:
                    video.published_at = published
                db.flush()
                tally.accepted += 1
            if tally.total == 0:
                raise ValidationFailed("The file contains no data rows.")
    except ValidationFailed as error:
        imports.fail_job(db, job, error.message)
        raise
    return imports.finish_job(db, job, tally, {})


def import_aggregated_results(db: Session, owner_id, stored: imports.StoredFile) -> ImportJob:
    """Import pre-aggregated results: video_id, positive_count, neutral_count, negative_count, method[, analyzed_at]."""
    job = imports.start_job(db, owner_id, "sentiment_results", stored)
    tally = imports.Tally()
    needed = ("video_id", "positive_count", "neutral_count", "negative_count")
    try:
        with db.begin_nested():
            frame = pd.read_csv(stored.path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
            lowered = {c.strip().lower(): c for c in frame.columns}
            missing = [c for c in needed if c not in lowered]
            if missing:
                raise ValidationFailed("The file is missing columns: " + ", ".join(missing))
            for index, raw in enumerate(frame.to_dict("records"), start=2):
                tally.total += 1
                try:
                    video_id = (raw[lowered["video_id"]] or "").strip()
                    if not VIDEO_ID_RE.match(video_id):
                        raise ValueError("video_id is missing or invalid")
                    pos, neu, neg = (_to_int(raw[lowered[c]], c) for c in needed[1:])
                    method = (raw.get(lowered.get("method", ""), "") or "").strip() or "Imported aggregated results"
                    stamp = (raw.get(lowered.get("analyzed_at", ""), "") or "").strip()
                    analyzed = pd.to_datetime(stamp, utc=True, errors="coerce") if stamp else None
                    if stamp and pd.isna(analyzed):
                        raise ValueError("analyzed_at could not be parsed")
                except (ValueError, KeyError) as error:
                    tally.reject(index, str(error), str(raw)[:200])
                    continue
                video = db.scalar(select(YoutubeVideo).where(YoutubeVideo.owner_id == owner_id, YoutubeVideo.video_id == video_id))
                if video is None:
                    video = YoutubeVideo(owner_id=owner_id, video_id=video_id, url=f"https://www.youtube.com/watch?v={video_id}")
                    db.add(video)
                    db.flush()
                analysis = _store_analysis(db, owner_id, video, pos + neu + neg, pos, neg, neu, None, None, method, job, "aggregate")
                if analyzed is not None:
                    analysis.analyzed_at = analyzed.to_pydatetime()
                tally.accepted += 1
            if tally.total == 0:
                raise ValidationFailed("The file contains no data rows.")
    except ValidationFailed as error:
        imports.fail_job(db, job, error.message)
        raise
    return imports.finish_job(db, job, tally, {})


# ------------------------------------------------------------------ queries (always scoped to the owner)
def list_videos(db: Session, owner_id) -> list[dict]:
    rows = db.execute(
        select(YoutubeVideo, func.count(YoutubeComment.id).label("comments"))
        .outerjoin(YoutubeComment, (YoutubeComment.video_pk == YoutubeVideo.id) & (YoutubeComment.owner_id == owner_id))
        .where(YoutubeVideo.owner_id == owner_id).group_by(YoutubeVideo.id).order_by(YoutubeVideo.created_at.desc())).all()
    out = []
    for video, comments in rows:
        latest = db.scalar(select(SentimentAnalysis).where(
            SentimentAnalysis.owner_id == owner_id, SentimentAnalysis.video_pk == video.id)
            .order_by(SentimentAnalysis.analyzed_at.desc(), SentimentAnalysis.created_at.desc()).limit(1))
        out.append({"video": video, "comments": comments, "latest": latest})
    return out


def update_video(db: Session, owner_id, video_pk, title: str, channel_name: str, url: str) -> YoutubeVideo:
    video = get_owned(db, YoutubeVideo, video_pk, owner_id)
    errors = {}
    title, channel_name, url = (title or "").strip(), (channel_name or "").strip(), (url or "").strip()
    if len(title) > 300:
        errors["title"] = ["At most 300 characters."]
    if len(channel_name) > 200:
        errors["channel_name"] = ["At most 200 characters."]
    if url and (len(url) > 500 or not re.match(r"^https?://", url, re.I)):
        errors["url"] = ["Enter an http(s) URL of at most 500 characters."]
    if errors:
        raise ValidationFailed("Please correct the highlighted fields.", errors)
    video.title, video.channel_name, video.url = title or None, channel_name or None, url or None
    db.flush()
    return video


def delete_video(db: Session, owner_id, video_pk) -> None:
    db.delete(get_owned(db, YoutubeVideo, video_pk, owner_id))
    db.flush()


def distribution(db: Session, owner_id, video_pk) -> dict:
    get_owned(db, YoutubeVideo, video_pk, owner_id)
    counts = dict(db.execute(select(YoutubeComment.sentiment, func.count()).where(
        YoutubeComment.owner_id == owner_id, YoutubeComment.video_pk == video_pk).group_by(YoutubeComment.sentiment)).all())
    total = sum(counts.values())
    return {"total": total, "counts": {k: counts.get(k, 0) for k in LABEL_ORDER},
            "pct": {k: (counts.get(k, 0) * 100 / total if total else 0.0) for k in LABEL_ORDER}}


def trend(db: Session, owner_id, video_pk, grain: str = "month") -> dict:
    """Comment volume and sentiment counts per period (only comments that carry a timestamp)."""
    get_owned(db, YoutubeVideo, video_pk, owner_id)
    unit = GRAINS.get(grain)
    if unit is None:
        raise ValidationFailed("grain must be one of: " + ", ".join(GRAINS))
    period = func.date_trunc(unit, YoutubeComment.published_at).label("period")
    rows = db.execute(select(period, YoutubeComment.sentiment, func.count()).where(
        YoutubeComment.owner_id == owner_id, YoutubeComment.video_pk == video_pk, YoutubeComment.published_at.is_not(None))
        .group_by(period, YoutubeComment.sentiment).order_by(period)).all()
    periods: dict[datetime, dict[str, int]] = {}
    for when, label, count in rows:
        periods.setdefault(when, {k: 0 for k in LABEL_ORDER})[label] = count
    undated = db.scalar(select(func.count()).where(YoutubeComment.owner_id == owner_id, YoutubeComment.video_pk == video_pk,
                                                    YoutubeComment.published_at.is_(None))) or 0
    series = [{"period": when, "total": sum(v.values()), **v} for when, v in sorted(periods.items())]
    return {"grain": unit, "series": series, "undated": undated}


def trend_extremes(series: list[dict], min_comments: int = 20) -> dict | None:
    """Periods with the highest positive and negative share, among periods with enough comments to be meaningful."""
    eligible = [p for p in series if p["total"] >= min_comments]
    if len(eligible) < 2:
        return None
    best = max(eligible, key=lambda p: p["Positive"] / p["total"])
    worst = max(eligible, key=lambda p: p["Negative"] / p["total"])
    return {"most_positive": best, "most_negative": worst, "min_comments": min_comments}


def engagement(db: Session, owner_id, video_pk) -> list[dict]:
    """Average likes and replies per sentiment, and each sentiment's share of all likes."""
    get_owned(db, YoutubeVideo, video_pk, owner_id)
    rows = db.execute(select(
        YoutubeComment.sentiment, func.count(), func.avg(YoutubeComment.like_count), func.avg(YoutubeComment.reply_count),
        func.sum(YoutubeComment.like_count), func.avg(YoutubeComment.confidence)).where(
        YoutubeComment.owner_id == owner_id, YoutubeComment.video_pk == video_pk).group_by(YoutubeComment.sentiment)).all()
    total_likes = sum(int(r[4] or 0) for r in rows)
    by_label = {r[0]: r for r in rows}
    out = []
    for label in LABEL_ORDER:
        r = by_label.get(label)
        out.append({"sentiment": label, "comments": r[1] if r else 0, "avg_likes": float(r[2] or 0) if r else 0.0,
                    "avg_replies": float(r[3] or 0) if r else 0.0, "total_likes": int(r[4] or 0) if r else 0,
                    "like_share_pct": (int(r[4] or 0) * 100 / total_likes) if r and total_likes else 0.0,
                    "avg_confidence": float(r[5]) if r and r[5] is not None else None})
    return out


def top_comments(db: Session, owner_id, video_pk, sentiment: str | None = None, limit: int = 10) -> list[YoutubeComment]:
    get_owned(db, YoutubeVideo, video_pk, owner_id)
    query = select(YoutubeComment).where(YoutubeComment.owner_id == owner_id, YoutubeComment.video_pk == video_pk)
    if sentiment:
        query = query.where(YoutubeComment.sentiment == sentiment)
    return list(db.scalars(query.order_by(YoutubeComment.like_count.desc(), YoutubeComment.created_at).limit(limit)))


def comments_page(db: Session, owner_id, video_pk, sentiment: str | None, search: str | None, page: int,
                  page_size: int = 25) -> tuple[list[YoutubeComment], int]:
    get_owned(db, YoutubeVideo, video_pk, owner_id)
    where = [YoutubeComment.owner_id == owner_id, YoutubeComment.video_pk == video_pk]
    if sentiment in LABEL_ORDER:
        where.append(YoutubeComment.sentiment == sentiment)
    if search:
        escaped = search.strip()[:100].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append(YoutubeComment.comment_text.ilike(f"%{escaped}%", escape="\\"))
    total = db.scalar(select(func.count()).where(*where)) or 0
    rows = db.scalars(select(YoutubeComment).where(*where).order_by(YoutubeComment.published_at.desc().nulls_last(),
                                                                   YoutubeComment.id).limit(page_size).offset(max(page - 1, 0) * page_size))
    return list(rows), total


def analysis_history(db: Session, owner_id, video_pk) -> list[SentimentAnalysis]:
    get_owned(db, YoutubeVideo, video_pk, owner_id)
    return list(db.scalars(select(SentimentAnalysis).where(
        SentimentAnalysis.owner_id == owner_id, SentimentAnalysis.video_pk == video_pk)
        .order_by(SentimentAnalysis.analyzed_at.desc(), SentimentAnalysis.created_at.desc())))


def compare_analyses(db: Session, owner_id, older_id, newer_id) -> dict:
    a = get_owned(db, SentimentAnalysis, older_id, owner_id)
    b = get_owned(db, SentimentAnalysis, newer_id, owner_id)
    if a.video_pk != b.video_pk:
        raise ValidationFailed("Only analyses of the same video can be compared.")
    return {"older": a, "newer": b, "delta_comments": b.total_comments - a.total_comments,
            "delta_positive_pp": float(b.positive_pct - a.positive_pct),
            "delta_negative_pp": float(b.negative_pct - a.negative_pct),
            "delta_neutral_pp": float(b.neutral_pct - a.neutral_pct)}
