"""Project 2: datasets, campaigns, creatives, performance persistence, optimisation history and benchmarks."""

import pandas as pd
import pytest
from sqlalchemy import func, select

from helpers import upload
from unified.models import (BenchmarkResult, Campaign, CampaignPerformance, Creative, Dataset, ImportJob, OptimizationItem,
                            OptimizationRun)
from unified.services import ads_service as svc


@pytest.fixture()
def generated(account, db, settings):
    """A small generated dataset persisted for ``account``."""
    dataset, job = svc.generate_dataset(db, account.id, 5000, 7, "Test dataset", settings)
    db.commit()
    return dataset


def generate(client, records=5000, seed=7):
    return client.post("/ads/datasets/generate", data={"records": records, "seed": seed})


def test_generate_dataset_persists_metadata_campaigns_creatives_and_performance(account, db, generated):
    assert generated.owner_id == account.id and generated.record_count == 5000 and generated.source_kind == "generated"
    assert generated.seed == 7 and generated.format == "csv" and len(generated.sha256) == 64
    assert generated.meta["platforms"] == ["Facebook", "Google", "Instagram", "TikTok", "YouTube"]
    assert generated.meta["totals"]["roas"] > 0
    campaigns = db.scalars(select(Campaign)).all()
    assert len(campaigns) == 100 and all(c.dataset_id == generated.id and c.budget_is_simulated for c in campaigns)
    assert db.scalar(select(func.count(Creative.id))) == 100
    assert all(c.is_simulated and c.headline and c.call_to_action for c in db.scalars(select(Creative)))
    assert db.scalar(select(func.count(CampaignPerformance.id))) > 100


def test_stored_kpis_match_the_stored_totals(db, generated):
    for row in db.scalars(select(CampaignPerformance).limit(200)):
        assert row.ctr == pytest.approx(row.clicks / row.impressions * 100)
        if row.spend and row.clicks:
            assert row.cpc == pytest.approx(float(row.spend) / row.clicks, rel=1e-3)
        if row.spend:
            assert row.roas == pytest.approx(float(row.revenue) / float(row.spend), rel=1e-3)
            assert row.cpm == pytest.approx(float(row.spend) / row.impressions * 1000, rel=1e-3)


def test_stored_performance_equals_the_raw_file(db, generated):
    raw = pd.read_csv(generated.storage_ref)
    stored = db.execute(select(func.sum(CampaignPerformance.impressions), func.sum(CampaignPerformance.clicks),
                               func.sum(CampaignPerformance.spend), func.sum(CampaignPerformance.revenue))).one()
    assert int(stored[0]) == raw.impressions.sum() and int(stored[1]) == raw.clicks.sum()
    assert float(stored[2]) == pytest.approx(raw.spend.sum(), rel=1e-6) and float(stored[3]) == pytest.approx(raw.revenue.sum(), rel=1e-6)
    assert len(raw) == generated.record_count


def test_generation_is_reproducible_and_the_same_dataset_is_not_imported_twice(account, db, settings):
    first = generate(account.client)
    assert first.status_code == 302
    again = generate(account.client)
    assert again.status_code == 409 or again.status_code == 422
    assert db.scalar(select(func.count(Dataset.id))) == 1
    other_seed = generate(account.client, seed=8)
    assert other_seed.status_code == 302 and db.scalar(select(func.count(Dataset.id))) == 2
    keys = db.scalars(select(Campaign.external_key)).all()
    assert len(keys) == len(set(keys)) == 200  # the second dataset's keys are disambiguated


@pytest.mark.parametrize("records,seed", [(10, 1), (50_000, 1), (5000, -1), ("abc", 1)])
def test_generation_parameters_are_validated(account, db, records, seed):
    assert generate(account.client, records, seed).status_code == 422
    assert db.scalar(select(func.count(Dataset.id))) == 0


def test_uploaded_dataset_is_validated_and_rejected_rows_are_reported(account, db, generated, settings):
    raw = pd.read_csv(generated.storage_ref, nrows=3000)
    raw.loc[0, "spend"] = -5
    raw.loc[1, "clicks"] = raw.loc[1, "impressions"] + 10
    response = upload(account.client, "/ads/datasets/import", raw, "my_ads.csv", name="Uploaded")
    assert response.status_code == 302
    job = db.scalars(select(ImportJob).where(ImportJob.kind == "campaign_dataset").order_by(ImportJob.started_at)).all()[-1]
    assert job.rows_total == 3000 and job.rows_rejected == 2 and job.rows_accepted == 2998 and job.status == "completed_with_errors"
    dataset = db.scalar(select(Dataset).where(Dataset.name == "Uploaded"))
    assert dataset.source_kind == "uploaded" and dataset.record_count == 2998 and dataset.meta["rows_rejected"] == 2


def test_dataset_with_missing_columns_is_refused(account, db):
    response = upload(account.client, "/ads/datasets/import", "date,platform\n2025-01-01,Google\n", "bad.csv")
    assert response.status_code == 422 and db.scalar(select(func.count(Dataset.id))) == 0
    assert db.scalar(select(ImportJob.status)) == "failed"


def test_campaign_totals_match_database_sums(account, db, generated):
    rows = svc.campaign_totals(db, account.id)
    assert len(rows) == 100
    total_spend = db.scalar(select(func.sum(CampaignPerformance.spend)))
    assert sum(r["spend"] for r in rows) == pytest.approx(float(total_spend), rel=1e-9)
    google = svc.campaign_totals(db, account.id, platform="Google")
    assert google and all(r["campaign"].platform == "Google" for r in google)
    assert svc.platform_totals(rows)[0]["roas"] is not None


def test_manual_campaign_crud_and_validation(account, db):
    form = {"name": "Spring promo", "platform": "Facebook", "objective": "Conversions", "status": "Active", "budget": "2500.50",
            "start_date": "2025-03-01", "end_date": "2025-04-01", "target_audience": "Students"}
    created = account.client.post("/ads/campaigns", data=form)
    assert created.status_code == 302
    campaign = db.scalar(select(Campaign))
    assert campaign.owner_id == account.id and float(campaign.budget) == 2500.50 and campaign.budget_is_simulated is False
    assert db.scalar(select(func.count(Creative.id))) == 1
    assert account.client.post(f"/ads/campaigns/{campaign.id}/edit", data={**form, "name": "Renamed", "status": "Paused"}).status_code == 302
    db.refresh(campaign)
    assert campaign.name == "Renamed" and campaign.status == "Paused"
    for bad in ({"name": ""}, {"status": "Bogus"}, {"budget": "-1"}, {"budget": "abc"}, {"end_date": "2024-01-01"}, {"start_date": "31/12/2025"}):
        assert account.client.post("/ads/campaigns", data={**form, "external_key": "X" + str(len(bad)), **bad}).status_code == 422
    assert account.client.post("/ads/campaigns", data={**form, "external_key": campaign.external_key}).status_code == 409
    assert account.client.post(f"/ads/campaigns/{campaign.id}/delete").status_code == 302
    assert db.scalar(select(func.count(Campaign.id))) == 0


def test_campaign_page_shows_simulated_creative_and_observed_kpis(account, db, generated):
    campaign = db.scalars(select(Campaign).order_by(Campaign.external_key)).first()
    html = account.client.get(f"/ads/campaigns/{campaign.id}").get_data(as_text=True)
    assert "SIMULATED" in html and campaign.external_key in html and "Advertisement preview" in html
    svg = account.client.get(f"/ads/campaigns/{campaign.id}/artwork.svg")
    assert svg.status_code == 200 and svg.mimetype == "image/svg+xml" and b"<svg" in svg.data


def test_performance_import_validates_rows(account, db):
    account.client.post("/ads/campaigns", data={"name": "Manual", "platform": "Google", "objective": "Leads", "external_key": "MAN-1"})
    csv = ("campaign_key,date,impressions,clicks,conversions,spend,revenue\n"
           "MAN-1,2025-01-01,1000,50,5,25.5,120\n"            # ok
           "MAN-1,2025-01-02,1000,50,5,25.5,120\n"            # ok
           "MAN-1,2025-01-01,1000,50,5,25.5,120\n"            # duplicate day in file
           "NOPE,2025-01-03,1000,50,5,25.5,120\n"             # unknown campaign
           "MAN-1,2025-01-04,10,50,5,25.5,120\n"              # clicks > impressions
           "MAN-1,not-a-date,1000,50,5,25.5,120\n"            # bad date
           "MAN-1,2025-01-05,1000,50,5,-1,120\n"              # negative spend
           "MAN-1,2025-01-06,1000.5,50,5,1,120\n")            # fractional impressions
    assert upload(account.client, "/ads/performance/import", csv, "perf.csv").status_code == 302
    job = db.scalar(select(ImportJob).where(ImportJob.kind == "campaign_performance"))
    assert (job.rows_total, job.rows_accepted, job.rows_duplicate, job.rows_rejected) == (8, 2, 1, 5)
    rows = db.scalars(select(CampaignPerformance).order_by(CampaignPerformance.period_date)).all()
    assert len(rows) == 2 and rows[0].roas == pytest.approx(120 / 25.5, rel=1e-3) and rows[0].cvr == pytest.approx(10.0)
    again = upload(account.client, "/ads/performance/import", csv, "perf2.csv")
    assert again.status_code == 409  # identical file


def test_platform_optimisation_is_persisted_with_history(account, db, generated):
    response = account.client.post("/ads/optimization/run", data={"dataset_id": str(generated.id), "level": "platform",
                                                                  "min_share": "5", "max_share": "40"})
    assert response.status_code == 302, response.get_data(as_text=True)[:300]
    run = db.scalar(select(OptimizationRun))
    assert run.level == "platform" and run.owner_id == account.id and run.parameters["max_share_pct"] == 40
    items = db.scalars(select(OptimizationItem).where(OptimizationItem.run_id == run.id)).all()
    assert len(items) == 5
    total = sum(float(i.optimized_budget) for i in items)
    assert total == pytest.approx(float(run.total_budget), rel=1e-4)
    assert all(0.05 - 1e-6 <= float(i.optimized_budget) / total <= 0.40 + 1e-6 for i in items)
    assert run.expected_revenue_optimized > 0 and run.notes is not None
    page = account.client.get(response.headers["Location"]).get_data(as_text=True)
    assert "not guarantees" in page and "model-based estimates" in page.lower()
    assert "optimization" in account.client.get("/ads/optimization").get_data(as_text=True).lower()


def test_campaign_optimisation_respects_limits_and_budget(account, db, generated):
    response = account.client.post("/ads/optimization/run", data={
        "dataset_id": str(generated.id), "level": "campaign", "min_share": "5", "max_share": "40", "max_change": "30"})
    assert response.status_code == 302, response.get_data(as_text=True)[:400]
    run = db.scalar(select(OptimizationRun))
    items = db.scalars(select(OptimizationItem).where(OptimizationItem.run_id == run.id)).all()
    assert len(items) == 100 and all(i.campaign_id is not None for i in items)
    assert sum(float(i.optimized_budget) for i in items) == pytest.approx(float(run.total_budget), rel=1e-4)
    for item in items:
        original, optimized = float(item.original_budget), float(item.optimized_budget)
        assert abs(optimized / original - 1) <= 0.30 + 1e-3
        assert item.reason and item.action in {"Increase", "Decrease", "Hold"}
    shares = {}
    for item in items:
        shares[item.platform] = shares.get(item.platform, 0) + float(item.optimized_budget)
    assert max(shares.values()) / float(run.total_budget) <= 0.40 + 1e-4


@pytest.mark.parametrize("params", [{"level": "galaxy"}, {"min_share": "abc"}, {"min_share": "30", "max_share": "40"},
                                    {"total_budget": "-5"}, {"max_campaign_budget": "1", "level": "campaign"}])
def test_invalid_optimisation_requests_are_rejected_cleanly(account, db, generated, params):
    data = {"dataset_id": str(generated.id), "level": "platform", **params}
    assert account.client.post("/ads/optimization/run", data=data).status_code == 422
    assert db.scalar(select(func.count(OptimizationRun.id))) == 0


def test_optimisation_without_data_is_a_clear_error(account):
    assert account.client.post("/ads/optimization/run", data={"level": "platform"}).status_code == 422


def test_benchmark_runs_a_real_engine_and_persists_measurements(account, db, generated):
    response = account.client.post("/ads/benchmarks/run", data={"dataset_id": str(generated.id), "engines": ["pandas", "mapreduce"], "trials": "1"})
    assert response.status_code == 302, response.get_data(as_text=True)[:300]
    rows = db.scalars(select(BenchmarkResult)).all()
    assert {r.framework for r in rows} == {"pandas", "mapreduce"}
    for row in rows:
        assert row.status == "ok" and row.duration_seconds > 0 and row.memory_mb > 0 and row.dataset_size == 5000
        assert row.throughput_rps == pytest.approx(5000 / row.duration_seconds, rel=0.01)
        assert row.details["consistent"] == "yes"
    assert "pandas" in account.client.get("/ads/benchmarks").get_data(as_text=True)


@pytest.mark.parametrize("data", [{"engines": []}, {"engines": ["nope"]}, {"engines": ["pandas"], "trials": "9"}, {"engines": ["pandas"], "trials": "x"}])
def test_benchmark_validation(account, db, generated, data):
    assert account.client.post("/ads/benchmarks/run", data={"dataset_id": str(generated.id), **data}).status_code == 422


def test_delete_dataset_with_and_without_campaigns(account, db, generated):
    path = generated.storage_ref
    assert account.client.post(f"/ads/datasets/{generated.id}/delete", data={}).status_code == 302
    assert db.scalar(select(func.count(Dataset.id))) == 0 and db.scalar(select(func.count(Campaign.id))) == 100
    import os
    assert not os.path.exists(path)
