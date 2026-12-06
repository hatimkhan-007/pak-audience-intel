import os
import sys
import uuid
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from campaign_engine import config, pipeline  # noqa: E402

TEST_ADMIN_URL = os.environ.get("TEST_ADMIN_DATABASE_URL", "postgresql://ads:ads_dev_pw@127.0.0.1:5432/postgres")
TEST_DB_NAME = os.environ.get("TEST_DATABASE_NAME", "audience_intel_test")
TEST_SECRET = "test-secret-key-for-automated-tests-only-0123456789"
STRONG_PASSWORD = "Correct-Horse-9-Battery"


@pytest.fixture(scope="session")
def built(tmp_path_factory):
    d = tmp_path_factory.mktemp("data")
    config.DB_PATH = d / "t.db"; config.MODEL_PATH = d / "m.joblib"; config.TRUTH_PATH = d / "truth.csv"
    pipeline.build(n_posts=500, seed=7, verbose=False)
    return config.DB_PATH


# ------------------------------------------------------------------------------- PostgreSQL
@pytest.fixture(scope="session")
def pg_url():
    """Create a fresh PostgreSQL database and migrate it with Alembic (this exercises the real migrations)."""
    import psycopg
    from alembic import command
    from alembic.config import Config

    admin = TEST_ADMIN_URL.replace("postgresql+psycopg://", "postgresql://")
    try:
        with psycopg.connect(admin, autocommit=True, connect_timeout=3) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{TEST_DB_NAME}" WITH (FORCE)')
            conn.execute(f'CREATE DATABASE "{TEST_DB_NAME}"')
    except psycopg.OperationalError as error:
        if os.environ.get("REQUIRE_POSTGRES"):
            raise
        pytest.skip(f"PostgreSQL is not reachable ({error}); set TEST_ADMIN_DATABASE_URL to run database tests")
    url = admin.rsplit("/", 1)[0] + "/" + TEST_DB_NAME
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = url
    try:
        command.upgrade(cfg, "head")
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous
    return url


@pytest.fixture(scope="session")
def pg_engine(pg_url):
    from unified.config import normalize_database_url
    from unified.db import make_engine
    engine = make_engine(normalize_database_url(pg_url))
    yield engine
    engine.dispose()


@pytest.fixture(autouse=False)
def db_clean(pg_engine):
    from sqlalchemy import text
    from unified.models import Base
    tables = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
    with pg_engine.begin() as conn:
        conn.execute(text(f"TRUNCATE TABLE {tables} RESTART IDENTITY CASCADE"))
    yield


@pytest.fixture(scope="session", autouse=True)
def fast_hashing():
    from unified.security import passwords
    passwords.configure(time_cost=1, memory_cost=8, parallelism=1)


@pytest.fixture()
def settings(tmp_path, pg_url):
    from unified.config import Settings, normalize_database_url
    return Settings(env="testing", database_url=normalize_database_url(pg_url), secret_key=TEST_SECRET,
                    turnstile_enabled=False, upload_dir=tmp_path / "storage", max_upload_mb=5, max_web_dataset_records=20_000)


@pytest.fixture()
def db(pg_engine, db_clean):
    from sqlalchemy.orm import sessionmaker
    session = sessionmaker(bind=pg_engine, expire_on_commit=False, autoflush=False)()
    yield session
    session.rollback()
    session.close()


@pytest.fixture()
def app(built, settings, pg_engine, db_clean):
    from campaign_engine.webapp import create_app
    application = create_app(settings, pg_engine)
    application.config["TESTING"] = True
    return application


class Account:
    """A registered user with a ready-to-use authenticated Flask test client."""

    def __init__(self, app, settings, pg_engine, email, role="user", name="Test User"):
        from sqlalchemy.orm import sessionmaker
        from unified.security import csrf
        from unified.security.sessions import create_session, hash_token
        from unified.services import auth_service
        self.app, self.settings, self.email = app, settings, email
        factory = sessionmaker(bind=pg_engine, expire_on_commit=False)
        with factory.begin() as session:
            user = auth_service.register_user(session, name, email, STRONG_PASSWORD, STRONG_PASSWORD)
            user.role = role
            token, _ = create_session(session, user, settings, "127.0.0.1", "pytest")
        self.id = user.id
        self.token = token
        self.csrf_token = csrf.generate_token(settings.secret_key, hash_token(token))
        self.client = app.test_client()
        self.client.set_cookie(settings.session_cookie_name, token, domain="localhost")
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = self.csrf_token


@pytest.fixture()
def make_account(app, settings, pg_engine):
    def factory(email=None, role="user", name="Test User"):
        return Account(app, settings, pg_engine, email or f"user{uuid.uuid4().hex[:8]}@example.com", role, name)
    return factory


@pytest.fixture()
def account(make_account):
    return make_account("alice@example.com", name="Alice Tester")


@pytest.fixture()
def other(make_account):
    return make_account("bob@example.com", name="Bob Tester")


@pytest.fixture()
def anon(app):
    return app.test_client()


@pytest.fixture()
def client(make_account):
    """Authenticated admin client: lets the original Campaign Intelligence tests run behind the new login wall."""
    return make_account("legacy-admin@example.com", role="admin", name="Legacy Admin").client


# ------------------------------------------------------------------------------- sample data
@pytest.fixture(scope="session")
def project1_csv():
    """A small, valid Project 1 style classified-comments file."""
    import pandas as pd
    rows = []
    sentiments = ["Positive", "Neutral", "Negative"]
    for i in range(60):
        rows.append({"comment_id": f"c{i:04d}", "video_id": "VID12345678", "comment": f"Comment number {i} about the ad",
                     "clean_comment": f"comment number {i}", "author": f"@user{i % 17}", "published_at": f"2019-0{1 + i % 3}-{10 + i % 15}T10:00:00Z",
                     "like_count": i % 7, "reply_count": i % 3, "sentiment": sentiments[i % 3], "sentiment_score": (i % 3 - 1) * 0.5,
                     "confidence": 0.5 + (i % 5) / 10})
    return pd.DataFrame(rows)


@pytest.fixture()
def seed_all(settings, db, project1_csv):
    """Create one of everything for an Account; returns the identifiers other users must not be able to reach."""
    from sqlalchemy import select
    from unified.models import Campaign, ImportJob, SentimentAnalysis, YoutubeVideo
    from unified.security import passwords  # noqa: F401
    from unified.services import ads_service, imports, sentiment_service, unified_service

    def _seed(owner):
        import io
        data = project1_csv.to_csv(index=False).encode()
        stored = imports.save_upload(io.BytesIO(data), "c.csv", owner.id, settings.upload_dir, 5 * 1024 * 1024)
        job = sentiment_service.import_comments(db, owner.id, stored, settings.secret_key, "seeded analysis")
        dataset, _ = ads_service.generate_dataset(db, owner.id, 3000, 11, "Seeded", settings)
        db.commit()
        campaign = db.scalars(select(Campaign).where(Campaign.owner_id == owner.id).order_by(Campaign.external_key)).first()
        video = db.scalar(select(YoutubeVideo).where(YoutubeVideo.owner_id == owner.id))
        mapping = unified_service.create_mapping(db, owner.id, campaign.id, video.id, "seed link")
        run = ads_service.run_optimization(db, owner.id, dataset.id, "platform", {})
        db.commit()
        analysis = db.scalar(select(SentimentAnalysis).where(SentimentAnalysis.owner_id == owner.id))
        return {"video": video.id, "campaign": campaign.id, "dataset": dataset.id, "mapping": mapping.id, "run": run.id,
                "job": job.id, "analysis": analysis.id}
    return _seed
