"""Unified Project 1 + Project 2 analytics: explicit mappings only, observed values, honest caveats."""

import pytest
from sqlalchemy import func, select
from unified.models import CampaignVideoMapping
from unified.services import unified_service as svc
from unified.services.common import Conflict, NotFound


def test_nothing_is_linked_automatically(account, seed_all, db):
    ids = seed_all(account)
    db.execute(CampaignVideoMapping.__table__.delete())
    db.commit()
    assert svc.list_mappings(db, account.id) == []
    page = account.client.get("/unified").get_data(as_text=True)
    assert "No links yet" in page and "independent" in page.lower()
    assert "Sentiment (independent)" in page and "Campaign performance (independent)" in page


def test_combined_view_shows_both_sides_as_observed_values(account, seed_all, db):
    ids = seed_all(account)
    data = svc.combined(db, account.id, ids["mapping"])
    assert data["distribution"]["total"] == 60 and data["performance"]["spend"] > 0
    assert data["distribution"]["counts"] == {"Positive": 20, "Neutral": 20, "Negative": 20}
    assert data["campaign_series"] and data["trend"]["series"]
    html = account.client.get(f"/unified/mappings/{ids['mapping']}").get_data(as_text=True)
    for fragment in ("Audience sentiment", "Campaign performance", "observed", "nothing here shows that sentiment causes", "SIMULATED DATA", "ROAS"):
        assert fragment.lower() in html.lower() or fragment in html
    assert "causes" not in html.lower().replace("nothing here shows that sentiment causes", "")  # only ever negated


def test_period_overlap_is_checked_not_assumed(account, seed_all, db):
    ids = seed_all(account)
    data = svc.combined(db, account.id, ids["mapping"])
    assert data["periods_overlap"] is False  # comments are from 2019, simulated campaigns from 2025
    html = account.client.get(f"/unified/mappings/{ids['mapping']}").get_data(as_text=True)
    assert "do not overlap" in html


def test_duplicate_and_invalid_mappings(account, seed_all, db):
    ids = seed_all(account)
    with pytest.raises(Conflict):
        svc.create_mapping(db, account.id, ids["campaign"], ids["video"], None)
    db.rollback()
    with pytest.raises(NotFound):
        svc.create_mapping(db, account.id, "not-a-uuid", ids["video"], None)
    response = account.client.post("/unified/mappings", data={"campaign_id": str(ids["campaign"]), "video_id": str(ids["video"])})
    assert response.status_code == 409


def test_mapping_note_length_and_deletion(account, seed_all, db):
    ids = seed_all(account)
    assert account.client.post(f"/unified/mappings/{ids['mapping']}/delete").status_code == 302
    assert db.scalar(select(func.count(CampaignVideoMapping.id))) == 0
    assert account.client.post("/unified/mappings", data={"campaign_id": str(ids["campaign"]), "video_id": str(ids["video"]),
                                                         "note": "x" * 301}).status_code == 422
    assert account.client.post("/unified/mappings", data={"campaign_id": str(ids["campaign"]), "video_id": str(ids["video"]),
                                                         "note": "belongs together"}).status_code == 302


def test_json_api_labels_values_as_observed_and_carries_caveats(account, seed_all):
    ids = seed_all(account)
    body = account.client.get(f"/api/v1/unified/{ids['mapping']}").get_json()
    assert body["kind"] == "observed" and body["caveats"] and body["periods_overlap"] is False
    assert body["sentiment"]["total"] == 60 and body["performance"]["roas"] > 0
    assert account.client.get("/api/v1/optimizations").get_json()[0]["kind"] == "model estimate"


def test_unified_page_without_any_data_has_a_clear_empty_state(account):
    html = account.client.get("/unified").get_data(as_text=True)
    assert "You need at least one campaign" in html
