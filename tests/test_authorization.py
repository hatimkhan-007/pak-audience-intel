"""Authorization: login wall, data ownership (IDOR), admin-only features and mass-assignment protection."""

import uuid
import pytest
from sqlalchemy import func, select

from unified.models import (Campaign, CampaignVideoMapping, Dataset, ImportJob, OptimizationRun, YoutubeComment, YoutubeVideo)

PUBLIC = {"/login", "/register", "/healthz", "/readyz"}

def parameterless_get_routes(app):
    """Every GET route without URL parameters, discovered from the live URL map (so new pages cannot be forgotten)."""
    found = []
    for rule in app.url_map.iter_rules():
        if "GET" in rule.methods and not rule.arguments and rule.rule not in PUBLIC and not rule.rule.startswith("/static"):
            found.append(rule.rule)
    return sorted(found)


def test_every_registered_page_requires_login(app, anon):
    paths = parameterless_get_routes(app)
    assert len(paths) > 20  # legacy pages, the new sections and the JSON API
    for path in paths:
        response = anon.get(path)
        if path.startswith("/api/"):
            assert response.status_code == 401 and response.get_json()["error"], path
        else:
            assert response.status_code == 302 and "/login" in response.headers["Location"], f"{path} -> {response.status_code}"


def test_every_parameterised_route_requires_login_too(app, anon):
    for rule in app.url_map.iter_rules():
        if rule.arguments and rule.rule not in PUBLIC and not rule.rule.startswith("/static"):
            path = rule.rule
            for arg in rule.arguments:
                path = path.replace(f"<{arg}>", "x").replace(f"<path:{arg}>", "x")
            for method in rule.methods & {"GET", "POST"}:
                response = anon.open(path.replace("<int:", "<"), method=method)
                assert response.status_code in (302, 401, 403), f"{method} {rule.rule} -> {response.status_code}"


@pytest.mark.parametrize("method,path", [("post", "/api/analyze"), ("post", "/api/sql"), ("post", "/sentiment/import/comments"),
                                         ("post", "/ads/datasets/generate"), ("post", "/ads/optimization/run"), ("post", "/unified/mappings")])
def test_anonymous_writes_are_rejected(anon, method, path):
    assert getattr(anon, method)(path, json={"x": 1}).status_code in (302, 401, 403)


# ------------------------------------------------------------------ IDOR
def routes(ids):
    return [
        ("get", f"/sentiment/videos/{ids['video']}", None), ("post", f"/sentiment/videos/{ids['video']}/edit", {"title": "pwned"}),
        ("post", f"/sentiment/videos/{ids['video']}/delete", None), ("get", f"/api/v1/videos/{ids['video']}/sentiment", None),
        ("get", f"/ads/campaigns/{ids['campaign']}", None), ("get", f"/ads/campaigns/{ids['campaign']}/artwork.svg", None),
        ("post", f"/ads/campaigns/{ids['campaign']}/edit", {"name": "pwned", "platform": "X", "objective": "Y", "status": "Active", "budget": "1"}),
        ("post", f"/ads/campaigns/{ids['campaign']}/delete", None), ("get", f"/api/v1/campaigns/{ids['campaign']}", None),
        ("post", f"/ads/datasets/{ids['dataset']}/delete", {}), ("get", f"/ads/optimization/{ids['run']}", None),
        ("get", f"/imports/{ids['job']}", None), ("get", f"/imports/{ids['job']}/rejections.csv", None),
        ("get", f"/unified/mappings/{ids['mapping']}", None), ("post", f"/unified/mappings/{ids['mapping']}/delete", None),
        ("get", f"/api/v1/unified/{ids['mapping']}", None),
        ("post", "/ads/optimization/run", {"dataset_id": str(ids["dataset"]), "level": "platform"}),
        ("post", "/ads/benchmarks/run", {"dataset_id": str(ids["dataset"]), "engines": ["pandas"], "trials": "1"}),
    ]


def test_another_user_cannot_read_change_or_delete_any_resource(account, other, seed_all, db):
    ids = seed_all(account)
    before = {"videos": db.scalar(select(func.count(YoutubeVideo.id))), "comments": db.scalar(select(func.count(YoutubeComment.id))),
              "campaigns": db.scalar(select(func.count(Campaign.id))), "datasets": db.scalar(select(func.count(Dataset.id))),
              "runs": db.scalar(select(func.count(OptimizationRun.id))), "maps": db.scalar(select(func.count(CampaignVideoMapping.id)))}
    video = db.get(YoutubeVideo, ids["video"])
    campaign = db.get(Campaign, ids["campaign"])
    secrets_text = [video.video_id, campaign.external_key, campaign.name]
    for method, path, data in routes(ids):
        response = getattr(other.client, method)(path, data=data) if method == "post" else other.client.get(path)
        assert response.status_code == 404, f"{method.upper()} {path} -> {response.status_code}"
        body = response.get_data(as_text=True)
        assert not any(secret in body for secret in secrets_text), f"{path} leaked data"
    db.expire_all()
    after = {"videos": db.scalar(select(func.count(YoutubeVideo.id))), "comments": db.scalar(select(func.count(YoutubeComment.id))),
             "campaigns": db.scalar(select(func.count(Campaign.id))), "datasets": db.scalar(select(func.count(Dataset.id))),
             "runs": db.scalar(select(func.count(OptimizationRun.id))), "maps": db.scalar(select(func.count(CampaignVideoMapping.id)))}
    assert after == before
    db.refresh(video)
    db.refresh(campaign)
    assert video.title is None and campaign.name != "pwned"


def test_owner_still_has_access_to_the_same_resources(account, seed_all):
    ids = seed_all(account)
    for method, path, data in routes(ids):
        if method == "get":
            assert account.client.get(path).status_code == 200, path


def test_cannot_link_someone_elses_campaign_or_video(account, other, seed_all, db):
    ids = seed_all(account)
    other_video = db.scalar(select(YoutubeVideo.id))  # A's only video; B has none yet
    assert other.client.post("/unified/mappings", data={"campaign_id": str(ids["campaign"]), "video_id": str(ids["video"])}).status_code == 404
    assert other.client.post("/unified/mappings", data={"campaign_id": str(uuid.uuid4()), "video_id": str(uuid.uuid4())}).status_code == 404
    assert db.scalar(select(func.count(CampaignVideoMapping.id))) == 1


def test_list_endpoints_only_contain_own_data(account, other, seed_all):
    seed_all(account)
    for path in ("/api/v1/videos", "/api/v1/campaigns", "/api/v1/optimizations"):
        assert other.client.get(path).get_json() == []
        assert account.client.get(path).get_json()
    assert "Seeded" not in other.client.get("/ads").get_data(as_text=True)
    assert "Seeded" in account.client.get("/ads").get_data(as_text=True)
    for page in ("/sentiment", "/imports", "/unified", "/ads/optimization", "/ads/benchmarks"):
        assert "VID12345678" not in other.client.get(page).get_data(as_text=True), page


def test_two_users_can_hold_the_same_video_and_campaign_keys_independently(account, other, seed_all, db):
    a = seed_all(account)
    b = seed_all(other)
    assert a["video"] != b["video"]
    keys = db.execute(select(Campaign.external_key, func.count()).group_by(Campaign.external_key)).all()
    assert all(count == 2 for _, count in keys)
    assert db.scalar(select(func.count(YoutubeVideo.id)).where(YoutubeVideo.video_id == "VID12345678")) == 2


@pytest.mark.parametrize("bad_id", ["not-a-uuid", "0", "../../etc/passwd", "00000000-0000-0000-0000-000000000000", "1' OR '1'='1"])
def test_malformed_or_unknown_ids_are_404_not_500(account, bad_id):
    for path in (f"/sentiment/videos/{bad_id}", f"/ads/campaigns/{bad_id}", f"/ads/optimization/{bad_id}", f"/imports/{bad_id}",
                 f"/unified/mappings/{bad_id}", f"/api/v1/campaigns/{bad_id}"):
        assert account.client.get(path).status_code == 404, path


def test_mass_assignment_cannot_change_owner_or_id(account, other, seed_all, db):
    ids = seed_all(account)
    form = {"name": "Edited", "platform": "Google", "objective": "Leads", "status": "Active", "budget": "10",
            "owner_id": str(other.id), "id": str(uuid.uuid4()), "external_key": "HIJACK", "dataset_id": ""}
    assert account.client.post(f"/ads/campaigns/{ids['campaign']}/edit", data=form).status_code == 302
    campaign = db.get(Campaign, ids["campaign"])
    db.refresh(campaign)
    assert campaign.owner_id == account.id and campaign.name == "Edited" and campaign.external_key != "HIJACK"


def test_role_and_status_cannot_be_self_assigned(account, db):
    from unified.models import User
    for path, data in (("/account", {"role": "admin"}), ("/register", {"role": "admin"})):
        account.client.post(path, data=data)
    assert db.scalar(select(User.role).where(User.id == account.id)) == "user"


# ------------------------------------------------------------------ admin features
def test_sql_console_is_admin_only(make_account):
    user, admin = make_account(), make_account(role="admin")
    assert user.client.post("/api/sql", json={"sql": "SELECT 1"}).status_code == 403
    assert admin.client.post("/api/sql", json={"sql": "SELECT 1 AS x"}).status_code == 200


def test_sql_console_cannot_reach_the_postgres_user_data(make_account, seed_all, account):
    admin = make_account(role="admin")
    seed_all(account)
    body = admin.client.post("/api/sql", json={"sql": "SELECT * FROM youtube_comments"})
    assert body.status_code == 400  # the console only sees the bundled SQLite demo database, never user tables
