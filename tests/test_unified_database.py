"""Database tests: connectivity, migrations, relationships, constraints and persistence (real PostgreSQL)."""

import uuid
from datetime import date, datetime, timezone
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from unified.models import (Base, Campaign, CampaignPerformance, CampaignVideoMapping, Creative, User, YoutubeComment, YoutubeVideo)


def make_user(db, email="u@example.com"):
    user = User(full_name="Some User", email=email, password_hash="x")
    db.add(user)
    db.flush()
    return user


def test_connectivity(pg_engine):
    with pg_engine.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar() == 1
        assert "PostgreSQL" in conn.execute(text("SELECT version()")).scalar()


def test_migrations_create_every_model_table_and_match_models(pg_engine):
    names = set(inspect(pg_engine).get_table_names())
    assert {t.name for t in Base.metadata.sorted_tables} <= names
    assert "alembic_version" in names
    with pg_engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
    assert diff == [], f"models and migrations differ: {diff}"


def test_expected_tables_cover_projects_one_and_two(pg_engine):
    names = set(inspect(pg_engine).get_table_names())
    assert {"users", "youtube_videos", "youtube_comments", "sentiment_analyses", "campaigns", "creatives", "campaign_performance",
            "datasets", "optimization_runs", "optimization_items", "benchmark_results", "campaign_video_mappings",
            "import_jobs", "import_rejections", "auth_sessions"} <= names


def test_unique_email_and_lowercase_constraint(db):
    make_user(db, "dup@example.com")
    db.commit()
    db.add(User(full_name="Other", email="dup@example.com", password_hash="x"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(User(full_name="Upper", email="UPPER@example.com", password_hash="x"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_foreign_keys_and_relationships_with_cascade(db):
    user = make_user(db)
    video = YoutubeVideo(owner_id=user.id, video_id="abc123")
    db.add(video)
    db.flush()
    db.add(YoutubeComment(owner_id=user.id, video_pk=video.id, source_comment_id="c1", comment_text="hi", sentiment="Positive"))
    db.commit()
    db.delete(user)
    db.commit()
    assert db.execute(text("SELECT count(*) FROM youtube_comments")).scalar() == 0
    assert db.execute(text("SELECT count(*) FROM youtube_videos")).scalar() == 0


def test_child_rows_cannot_point_at_another_users_parent(db):
    a, b = make_user(db, "a@example.com"), make_user(db, "b@example.com")
    video = YoutubeVideo(owner_id=a.id, video_id="vid1")
    db.add(video)
    db.commit()
    db.add(YoutubeComment(owner_id=b.id, video_pk=video.id, source_comment_id="x", comment_text="t", sentiment="Neutral"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    campaign = Campaign(owner_id=a.id, external_key="K1", name="N", platform="Google", objective="Conversions")
    video2 = YoutubeVideo(owner_id=b.id, video_id="vid2")
    db.add_all([campaign, video2])
    db.commit()
    db.add(CampaignVideoMapping(owner_id=a.id, campaign_id=campaign.id, video_pk=video2.id))
    with pytest.raises(IntegrityError):
        db.commit()


@pytest.mark.parametrize("kwargs", [
    {"sentiment": "Happy"}, {"like_count": -1}, {"confidence": 1.5}, {"sentiment_score": -2.0}])
def test_comment_check_constraints(db, kwargs):
    user = make_user(db)
    video = YoutubeVideo(owner_id=user.id, video_id="vid")
    db.add(video)
    db.flush()
    values = dict(owner_id=user.id, video_pk=video.id, source_comment_id="c", comment_text="t", sentiment="Positive")
    values.update(kwargs)
    db.add(YoutubeComment(**values))
    with pytest.raises(IntegrityError):
        db.commit()


def test_performance_constraints_and_uniqueness(db):
    user = make_user(db)
    campaign = Campaign(owner_id=user.id, external_key="K", name="N", platform="Google", objective="O")
    db.add(campaign)
    db.commit()
    base = dict(owner_id=user.id, campaign_id=campaign.id, period_date=date(2025, 1, 1), impressions=100, clicks=10,
                conversions=1, spend=5, revenue=9)
    db.add(CampaignPerformance(**{**base, "clicks": 200}))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(CampaignPerformance(**base))
    db.commit()
    db.add(CampaignPerformance(**base))
    with pytest.raises(IntegrityError):
        db.commit()


def test_campaign_date_and_status_constraints(db):
    user = make_user(db)
    db.add(Campaign(owner_id=user.id, external_key="K", name="N", platform="P", objective="O", status="Bogus"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(Campaign(owner_id=user.id, external_key="K2", name="N", platform="P", objective="O",
                    start_date=date(2025, 5, 1), end_date=date(2025, 1, 1)))
    with pytest.raises(IntegrityError):
        db.commit()


def test_persistence_survives_new_sessions(pg_engine, db):
    user = make_user(db, "persist@example.com")
    db.add(Campaign(owner_id=user.id, external_key="P1", name="Persisted", platform="Google", objective="Conversions"))
    db.commit()
    from sqlalchemy.orm import sessionmaker
    other_session = sessionmaker(bind=pg_engine)()
    try:
        assert other_session.query(Campaign).filter_by(external_key="P1").one().name == "Persisted"
    finally:
        other_session.close()


def test_uuid_primary_keys_and_timestamps(db):
    user = make_user(db)
    assert isinstance(user.id, uuid.UUID)
    db.commit()
    db.refresh(user)
    assert isinstance(user.created_at, datetime) and user.created_at.tzinfo is not None
