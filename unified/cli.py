"""Command-line operations for the PostgreSQL layer (called from manage.py)."""

from __future__ import annotations

import getpass
import sys
from dataclasses import replace
from pathlib import Path

from sqlalchemy import select

from .config import BASE_DIR, load_settings
from .db import make_engine, make_session_factory, session_scope
from .models import User
from .security import ratelimit, sessions
from .services import ads_service, auth_service, imports, sentiment_service
from .services.common import ServiceError


def _migrate() -> None:
    from alembic import command
    from alembic.config import Config
    config = Config(str(BASE_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BASE_DIR / "migrations"))
    command.upgrade(config, "head")
    print("Database is at the latest schema version.")


def _user(session, email: str) -> User:
    user = session.scalar(select(User).where(User.email == auth_service.normalize_email(email)))
    if user is None:
        sys.exit(f"No user with email {email!r}. Create one with: python manage.py create-user")
    return user


def run(args) -> int:
    if args.cmd == "migrate":
        _migrate()
        return 0
    settings = load_settings()
    factory = make_session_factory(make_engine(settings.database_url))
    try:
        with session_scope(factory) as session:
            if args.cmd == "create-user":
                password = getpass.getpass("Password: ")
                if password != getpass.getpass("Repeat password: "):
                    sys.exit("The passwords do not match.")
                user = auth_service.register_user(session, args.name, args.email, password, password)
                if args.admin:
                    user.role = "admin"
                print(f"Created {'admin ' if args.admin else ''}user {user.email} ({user.id})")
            elif args.cmd == "import-comments":
                user = _user(session, args.email)
                path = Path(args.csv)
                with open(path, "rb") as handle:
                    stored = imports.save_upload(handle, path.name, user.id, settings.upload_dir, 2 * 1024**3)
                job = sentiment_service.import_comments(session, user.id, stored, settings.secret_key, args.method)
                print(f"{job.status}: {job.rows_accepted} accepted, {job.rows_rejected} rejected, {job.rows_duplicate} duplicates")
            elif args.cmd == "generate-dataset":
                user = _user(session, args.email)
                dataset, job = ads_service.generate_dataset(session, user.id, args.records, args.seed, None,
                                                            replace(settings, max_web_dataset_records=max(args.records, 1000)))
                print(f"Dataset {dataset.id}: {dataset.record_count:,} records, {job.summary.get('campaigns')} campaigns")
            elif args.cmd == "purge":
                print("Expired sessions removed:", sessions.purge_expired(session))
                ratelimit.purge(session)
    except ServiceError as error:
        sys.exit(error.message + " " + " ".join(m for ms in error.field_errors.values() for m in ms))
    return 0
