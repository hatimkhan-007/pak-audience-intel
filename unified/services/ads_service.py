"""Project 2 (digital advertising): datasets, campaigns, creatives, performance, optimisation and benchmarks.

Raw dataset files stay on disk (content-addressed, per user). PostgreSQL stores their metadata and checksums,
plus campaign rows and *daily* campaign performance (at most campaigns x days rows, independent of how many
millions of raw records the file holds).
"""

from __future__ import annotations

import os
import tempfile
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from ad_engine.analytics import build_aggregates
from ad_engine.benchmark_analysis import run_benchmarks
from ad_engine.budget_optimizer import BudgetOptimizer
from ad_engine.campaign_optimizer import CampaignOptimizer
from ad_engine.campaigns import build_campaign_catalog
from ad_engine.creatives import build_creative
from ad_engine.data_generator import generate_csv
from ad_engine.metrics_calculator import add_ratios

from ..config import Settings
from ..models import (BenchmarkResult, Campaign, CampaignPerformance, Creative, Dataset, OptimizationItem,
                      OptimizationRun)
from . import imports
from .common import Conflict, NotFound, ValidationFailed, get_owned

PERF_BATCH = 5000
PLATFORMS = ("Facebook", "Instagram", "Google", "TikTok", "YouTube")
ENGINES = ("pandas", "mapreduce", "pyspark")
CAMPAIGN_STATUSES = ("Draft", "Active", "Paused", "Completed")
PERF_ALIASES = {
    "campaign_key": ("campaign_key", "campaign_id", "external_key", "campaign"),
    "date": ("date", "period_date", "day"),
    "impressions": ("impressions",), "clicks": ("clicks",), "conversions": ("conversions",),
    "spend": ("spend", "cost"), "revenue": ("revenue",),
}


def _money(value) -> Decimal:
    return Decimal(str(round(float(value), 2)))


def _kpis(impressions: float, clicks: float, conversions: float, spend: float, revenue: float) -> dict:
    frame = add_ratios(pd.DataFrame([{"impressions": impressions, "clicks": clicks, "spend": spend,
                                       "conversions": conversions, "revenue": revenue}]))
    row = frame.iloc[0]

    def value(name):
        return None if pd.isna(row[name]) else float(row[name])
    return {"ctr": value("ctr_pct"), "cpc": value("cpc"), "cpa": value("cpa"), "cvr": value("conversion_rate_pct"),
            "roas": value("roas"), "cpm": value("cpm")}


# ------------------------------------------------------------------------------------------- datasets
def _dataset_name(name: str | None, fallback: str) -> str:
    name = " ".join((name or "").split())[:200]
    return name or fallback


def register_dataset(db: Session, owner_id, stored: imports.StoredFile, name: str | None, source_kind: str,
                     seed: int | None = None, import_kind: str = "campaign_dataset") -> tuple[Dataset, imports.ImportJob]:
    """Validate a campaign-dataset CSV (chunked), then persist dataset metadata, campaigns, creatives and performance."""
    job = imports.start_job(db, owner_id, import_kind, stored)
    tally = imports.Tally()
    try:
        with db.begin_nested():
            if db.scalar(select(Dataset.id).where(Dataset.owner_id == owner_id, Dataset.sha256 == stored.sha256)):
                raise Conflict("This dataset file is already registered in your account.")
            try:
                result = build_aggregates(stored.path)
            except ValueError as error:
                raise ValidationFailed(str(error)) from error
            quality = result.quality
            tally.total, tally.accepted, tally.rejected = quality.rows_in, quality.rows_valid, quality.rows_rejected
            if quality.rows_valid == 0:
                raise ValidationFailed("The dataset contains no valid records.")
            if quality.rows_rejected:
                tally.rejections.append((0, "; ".join(quality.issues) or f"{quality.rows_rejected} rows failed validation", ""))
            daily = result.frames["campaign_daily"]
            totals = add_ratios(pd.DataFrame([daily[["impressions", "clicks", "spend", "conversions", "revenue"]].sum()]))
            dates = pd.to_datetime(daily["date"])
            meta = {
                "columns": list(pd.read_csv(stored.path, nrows=0).columns), "chunks": result.chunks,
                "aggregation_seconds": round(result.elapsed_seconds, 3), "date_min": str(dates.min().date()),
                "date_max": str(dates.max().date()), "platforms": sorted(daily["platform"].unique().tolist()),
                "rows_rejected": quality.rows_rejected, "quality_issues": quality.issues,
                "totals": {k: float(totals.iloc[0][k]) for k in ("impressions", "clicks", "spend", "conversions", "revenue",
                                                                  "ctr_pct", "cpc", "cpa", "conversion_rate_pct", "roas", "cpm")
                           if not pd.isna(totals.iloc[0][k])},
            }
            dataset = Dataset(owner_id=owner_id, name=_dataset_name(name, stored.display_name), storage_ref=str(stored.path),
                              format="csv", record_count=quality.rows_valid, size_bytes=stored.size, sha256=stored.sha256,
                              source_kind=source_kind, seed=seed, meta=meta)
            db.add(dataset)
            db.flush()
            created = _materialize(db, owner_id, dataset, daily, seed or 42)
            meta["campaigns"] = created
            dataset.meta = dict(meta)
            summary = {"dataset_id": str(dataset.id), "campaigns": created, "records": quality.rows_valid}
    except (ValidationFailed, Conflict) as error:
        imports.fail_job(db, job, error.message)
        raise
    except Exception as error:
        imports.fail_job(db, job, f"Unexpected error: {type(error).__name__}")
        raise
    imports.finish_job(db, job, tally, summary)
    return dataset, job


def _materialize(db: Session, owner_id, dataset: Dataset, daily: pd.DataFrame, seed: int) -> int:
    catalog = build_campaign_catalog(daily, seed)
    taken = set(db.scalars(select(Campaign.external_key).where(Campaign.owner_id == owner_id)))
    key_to_pk: dict[str, uuid.UUID] = {}
    for row in catalog.itertuples():
        key = row.campaign_id if row.campaign_id not in taken else f"{row.campaign_id}~{dataset.sha256[:6]}"
        taken.add(key)
        campaign = Campaign(
            owner_id=owner_id, dataset_id=dataset.id, external_key=key, name=row.campaign_name, platform=row.platform,
            objective=row.objective, target_audience=row.target_audience, status=row.status,
            start_date=row.start_date.date(), end_date=row.end_date.date(), budget=_money(row.budget), budget_is_simulated=True)
        db.add(campaign)
        db.flush()
        key_to_pk[row.campaign_id] = campaign.id
        creative = build_creative(row.campaign_id, row.platform, row.objective, row.target_audience)
        db.add(Creative(owner_id=owner_id, campaign_id=campaign.id, headline=creative.headline, description=creative.description,
                        call_to_action=creative.cta, media_ref=f"generated:artwork:{key}", target_audience=row.target_audience,
                        platform=row.platform, is_simulated=True))
    frame = add_ratios(daily.copy())
    rows = []
    for r in frame.itertuples():
        rows.append({
            "owner_id": owner_id, "campaign_id": key_to_pk[r.campaign_id], "period_date": pd.Timestamp(r.date).date(),
            "impressions": int(r.impressions), "clicks": int(r.clicks), "conversions": int(r.conversions),
            "spend": _money(r.spend), "revenue": _money(r.revenue),
            "ctr": None if pd.isna(r.ctr_pct) else float(r.ctr_pct), "cpc": None if pd.isna(r.cpc) else float(r.cpc),
            "cpa": None if pd.isna(r.cpa) else float(r.cpa), "cvr": None if pd.isna(r.conversion_rate_pct) else float(r.conversion_rate_pct),
            "roas": None if pd.isna(r.roas) else float(r.roas), "cpm": None if pd.isna(r.cpm) else float(r.cpm)})
    for start in range(0, len(rows), PERF_BATCH):
        db.execute(insert(CampaignPerformance), rows[start:start + PERF_BATCH])
    return len(key_to_pk)


def generate_dataset(db: Session, owner_id, records: int, seed: int, name: str | None, settings: Settings) -> tuple[Dataset, imports.ImportJob]:
    """Generate reproducible simulated data (bounded for web requests; use the CLI for multi-million records)."""
    if not 1000 <= records <= settings.max_web_dataset_records:
        raise ValidationFailed(f"Records must be between 1,000 and {settings.max_web_dataset_records:,} "
                               "(use `python manage.py generate-dataset` for larger datasets).", {"records": ["Out of range."]})
    if not 0 <= seed <= 2**31 - 1:
        raise ValidationFailed("Seed must be a non-negative integer.", {"seed": ["Out of range."]})
    owner_dir = settings.upload_dir / str(owner_id)
    owner_dir.mkdir(parents=True, exist_ok=True)
    handle, tmp = tempfile.mkstemp(dir=owner_dir, suffix=".gen")
    os.close(handle)
    tmp_path = Path(tmp)
    try:
        generate_csv(records, tmp_path, seed=seed)
        stored = imports.StoredFile(tmp_path, *_digest(tmp_path), f"simulated_{records}_seed{seed}.csv")
        final = owner_dir / f"{stored.sha256}.csv"
        if final.exists():
            tmp_path.unlink()
        else:
            os.replace(tmp_path, final)
        stored = imports.StoredFile(final, stored.sha256, stored.size, stored.display_name)
        return register_dataset(db, owner_id, stored, name or f"Simulated {records:,} records (seed {seed})", "generated", seed)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _digest(path: Path) -> tuple[str, int]:
    import hashlib
    h, size = hashlib.sha256(), 0
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def list_datasets(db: Session, owner_id) -> list[Dataset]:
    return list(db.scalars(select(Dataset).where(Dataset.owner_id == owner_id).order_by(Dataset.created_at.desc())))


def delete_dataset(db: Session, owner_id, dataset_id, delete_campaigns: bool) -> None:
    dataset = get_owned(db, Dataset, dataset_id, owner_id)
    if delete_campaigns:
        db.execute(delete(Campaign).where(Campaign.owner_id == owner_id, Campaign.dataset_id == dataset.id))
    path = Path(dataset.storage_ref)
    db.delete(dataset)
    db.flush()
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


# ------------------------------------------------------------------------------------------- campaigns
def validate_campaign_form(form: dict) -> dict:
    errors, out = {}, {}
    name = " ".join((form.get("name") or "").split())
    if not 2 <= len(name) <= 200:
        errors["name"] = ["Enter a name (2 to 200 characters)."]
    out["name"] = name
    platform = (form.get("platform") or "").strip()
    if not 1 <= len(platform) <= 40:
        errors["platform"] = ["Choose a platform."]
    out["platform"] = platform
    objective = " ".join((form.get("objective") or "").split())
    if not 2 <= len(objective) <= 60:
        errors["objective"] = ["Enter an objective (2 to 60 characters)."]
    out["objective"] = objective
    out["target_audience"] = " ".join((form.get("target_audience") or "").split())[:120] or None
    status = form.get("status") or "Draft"
    if status not in CAMPAIGN_STATUSES:
        errors["status"] = ["Choose a valid status."]
    out["status"] = status
    try:
        budget = Decimal((form.get("budget") or "0").strip() or "0")
        if budget < 0 or budget > Decimal("100000000000"):
            raise ValueError
    except (ValueError, ArithmeticError):
        errors["budget"] = ["Enter a budget of zero or more."]
        budget = Decimal(0)
    out["budget"] = budget.quantize(Decimal("0.01"))
    for key in ("start_date", "end_date"):
        raw = (form.get(key) or "").strip()
        try:
            out[key] = date.fromisoformat(raw) if raw else None
        except ValueError:
            errors[key] = ["Use the format YYYY-MM-DD."]
            out[key] = None
    if out.get("start_date") and out.get("end_date") and out["end_date"] < out["start_date"]:
        errors["end_date"] = ["The end date cannot be before the start date."]
    if errors:
        raise ValidationFailed("Please correct the highlighted fields.", errors)
    return out


def create_campaign(db: Session, owner_id, form: dict) -> Campaign:
    data = validate_campaign_form(form)
    key = " ".join((form.get("external_key") or "").split())[:64] or f"MANUAL-{uuid.uuid4().hex[:8].upper()}"
    if db.scalar(select(Campaign.id).where(Campaign.owner_id == owner_id, Campaign.external_key == key)):
        raise Conflict("A campaign with this key already exists.", {"external_key": ["Already in use."]})
    campaign = Campaign(owner_id=owner_id, external_key=key, budget_is_simulated=False, **data)
    db.add(campaign)
    db.flush()
    creative = build_creative(key, data["platform"], data["objective"], data["target_audience"] or "")
    db.add(Creative(owner_id=owner_id, campaign_id=campaign.id, headline=creative.headline, description=creative.description,
                    call_to_action=creative.cta, media_ref=f"generated:artwork:{key}", target_audience=data["target_audience"],
                    platform=data["platform"], is_simulated=True))
    db.flush()
    return campaign


def update_campaign(db: Session, owner_id, campaign_id, form: dict) -> Campaign:
    campaign = get_owned(db, Campaign, campaign_id, owner_id)
    for key, value in validate_campaign_form(form).items():
        setattr(campaign, key, value)
    db.flush()
    return campaign


def delete_campaign(db: Session, owner_id, campaign_id) -> None:
    db.delete(get_owned(db, Campaign, campaign_id, owner_id))
    db.flush()


def campaign_totals(db: Session, owner_id, dataset_id=None, platform: str | None = None) -> list[dict]:
    """One row per campaign with summed performance and derived KPIs (observed values)."""
    totals = (select(CampaignPerformance.campaign_id.label("cid"),
                     func.coalesce(func.sum(CampaignPerformance.impressions), 0).label("impressions"),
                     func.coalesce(func.sum(CampaignPerformance.clicks), 0).label("clicks"),
                     func.coalesce(func.sum(CampaignPerformance.conversions), 0).label("conversions"),
                     func.coalesce(func.sum(CampaignPerformance.spend), 0).label("spend"),
                     func.coalesce(func.sum(CampaignPerformance.revenue), 0).label("revenue"),
                     func.min(CampaignPerformance.period_date).label("first_day"),
                     func.max(CampaignPerformance.period_date).label("last_day"))
              .where(CampaignPerformance.owner_id == owner_id).group_by(CampaignPerformance.campaign_id).subquery())
    query = select(Campaign, totals).outerjoin(totals, totals.c.cid == Campaign.id).where(Campaign.owner_id == owner_id)
    if dataset_id:
        query = query.where(Campaign.dataset_id == dataset_id)
    if platform:
        query = query.where(Campaign.platform == platform)
    out = []
    for row in db.execute(query.order_by(Campaign.external_key)):
        campaign = row[0]
        m = {k: float(row._mapping[k] or 0) for k in ("impressions", "clicks", "conversions", "spend", "revenue")}
        out.append({"campaign": campaign, **m, **_kpis(**m), "first_day": row._mapping["first_day"], "last_day": row._mapping["last_day"]})
    return out


def campaign_series(db: Session, owner_id, campaign_id, grain: str = "month") -> list[dict]:
    get_owned(db, Campaign, campaign_id, owner_id)
    if grain not in ("day", "week", "month"):
        raise ValidationFailed("grain must be day, week or month")
    period = func.date_trunc(grain, CampaignPerformance.period_date).label("period")
    rows = db.execute(select(period, func.sum(CampaignPerformance.impressions), func.sum(CampaignPerformance.clicks),
                             func.sum(CampaignPerformance.conversions), func.sum(CampaignPerformance.spend),
                             func.sum(CampaignPerformance.revenue)).where(
        CampaignPerformance.owner_id == owner_id, CampaignPerformance.campaign_id == campaign_id)
        .group_by(period).order_by(period)).all()
    return [{"period": r[0], "impressions": int(r[1]), "clicks": int(r[2]), "conversions": int(r[3]),
             "spend": float(r[4]), "revenue": float(r[5])} for r in rows]


def platform_totals(rows: list[dict]) -> list[dict]:
    frame = pd.DataFrame([{k: r[k] for k in ("impressions", "clicks", "conversions", "spend", "revenue")}
                          | {"platform": r["campaign"].platform} for r in rows])
    if frame.empty:
        return []
    grouped = add_ratios(frame.groupby("platform")[["impressions", "clicks", "spend", "conversions", "revenue"]].sum().reset_index())
    return grouped.replace({np.nan: None}).to_dict("records")


# ------------------------------------------------------------------------------------------- performance import
def import_performance(db: Session, owner_id, stored: imports.StoredFile) -> imports.ImportJob:
    """Import daily performance rows for campaigns you already own (matched by campaign key)."""
    job = imports.start_job(db, owner_id, "campaign_performance", stored)
    tally = imports.Tally()
    try:
        with db.begin_nested():
            header = pd.read_csv(stored.path, nrows=0, encoding="utf-8-sig")
            lowered = {str(c).strip().lower(): c for c in header.columns}
            mapping = {}
            for canonical, aliases in PERF_ALIASES.items():
                for alias in aliases:
                    if alias in lowered:
                        mapping[canonical] = lowered[alias]
                        break
            missing = [c for c in PERF_ALIASES if c not in mapping]
            if missing:
                raise ValidationFailed("The file is missing columns: " + ", ".join(missing) +
                                       ". Expected campaign_key, date, impressions, clicks, conversions, spend, revenue.")
            keys = {c.external_key: c.id for c in db.scalars(select(Campaign).where(Campaign.owner_id == owner_id))}
            existing = {(cid, d) for cid, d in db.execute(select(CampaignPerformance.campaign_id, CampaignPerformance.period_date)
                                                          .where(CampaignPerformance.owner_id == owner_id))}
            seen, batch, row_number = set(), [], 1
            reader = pd.read_csv(stored.path, chunksize=5000, dtype=str, keep_default_na=False, encoding="utf-8-sig",
                                 usecols=list(mapping.values()))
            rename = {v: k for k, v in mapping.items()}
            for chunk in reader:
                for raw in chunk.rename(columns=rename).to_dict("records"):
                    row_number += 1
                    tally.total += 1
                    try:
                        record = _validate_performance(raw, keys)
                    except ValueError as error:
                        tally.reject(row_number, str(error), str(raw)[:200])
                        continue
                    pair = (record["campaign_id"], record["period_date"])
                    if pair in existing or pair in seen:
                        tally.duplicate_row(row_number, f"performance for {raw['campaign_key']} on {record['period_date']} already exists")
                        continue
                    seen.add(pair)
                    record["owner_id"] = owner_id
                    batch.append(record)
                    tally.accepted += 1
                    if len(batch) >= PERF_BATCH:
                        db.execute(insert(CampaignPerformance), batch)
                        batch = []
            if batch:
                db.execute(insert(CampaignPerformance), batch)
            if tally.total == 0:
                raise ValidationFailed("The file contains no data rows.")
    except ValidationFailed as error:
        imports.fail_job(db, job, error.message)
        raise
    except Exception as error:
        imports.fail_job(db, job, f"Unexpected error: {type(error).__name__}")
        raise
    return imports.finish_job(db, job, tally, {})


def _validate_performance(raw: dict, keys: dict) -> dict:
    key = (raw.get("campaign_key") or "").strip()
    if key not in keys:
        raise ValueError(f"unknown campaign {key[:40]!r} (create or import the campaign first)")
    parsed = pd.to_datetime((raw.get("date") or "").strip(), errors="coerce")
    if pd.isna(parsed):
        raise ValueError("date is missing or could not be parsed")
    numbers = {}
    for field in ("impressions", "clicks", "conversions", "spend", "revenue"):
        try:
            value = float((raw.get(field) or "").strip())
        except ValueError as error:
            raise ValueError(f"{field} is missing or not a number") from error
        if value < 0 or value != value or value in (float("inf"),):
            raise ValueError(f"{field} must be zero or more")
        numbers[field] = value
    for field in ("impressions", "clicks", "conversions"):
        if numbers[field] != int(numbers[field]):
            raise ValueError(f"{field} must be a whole number")
    if numbers["clicks"] > numbers["impressions"] or numbers["conversions"] > numbers["clicks"]:
        raise ValueError("clicks cannot exceed impressions and conversions cannot exceed clicks")
    kpis = _kpis(**numbers)
    return {"campaign_id": keys[key], "period_date": parsed.date(), "impressions": int(numbers["impressions"]),
            "clicks": int(numbers["clicks"]), "conversions": int(numbers["conversions"]),
            "spend": _money(numbers["spend"]), "revenue": _money(numbers["revenue"]), **kpis}


# ------------------------------------------------------------------------------------------- optimisation
def _daily_frame(db: Session, owner_id, dataset_id) -> pd.DataFrame:
    query = (select(Campaign.external_key, Campaign.platform, CampaignPerformance.period_date, CampaignPerformance.spend,
                    CampaignPerformance.revenue)
             .join(CampaignPerformance, (CampaignPerformance.campaign_id == Campaign.id) & (CampaignPerformance.owner_id == owner_id))
             .where(Campaign.owner_id == owner_id))
    if dataset_id:
        query = query.where(Campaign.dataset_id == dataset_id)
    frame = pd.DataFrame(db.execute(query).all(), columns=["campaign_id", "platform", "date", "spend", "revenue"])
    for column in ("spend", "revenue"):
        frame[column] = frame[column].astype(float)
    frame["date"] = pd.to_datetime(frame["date"])
    return frame


def run_optimization(db: Session, owner_id, dataset_id, level: str, params: dict) -> OptimizationRun:
    """Fit response curves on the stored daily history, recommend an allocation and persist the run."""
    if level not in ("platform", "campaign"):
        raise ValidationFailed("level must be platform or campaign")
    if dataset_id:
        get_owned(db, Dataset, dataset_id, owner_id)
    daily = _daily_frame(db, owner_id, dataset_id)
    if daily.empty:
        raise ValidationFailed("There is no campaign performance to optimise yet. Import or generate a dataset first.")
    try:
        low = float(params.get("min_share", 5)) / 100
        high = float(params.get("max_share", 40)) / 100
        budget = params.get("total_budget")
        budget = float(budget) if budget not in (None, "") else None
        if budget is not None and not 0 < budget < 1e12:
            raise ValueError
        max_change = float(params.get("max_change", 50)) / 100
        min_campaign = float(params.get("min_campaign_budget") or 0)
        max_campaign = float(params.get("max_campaign_budget") or 0) or None
    except (ValueError, TypeError) as error:
        raise ValidationFailed("One of the optimisation parameters is not a valid number.") from error
    try:
        if level == "platform":
            optimizer = BudgetOptimizer(low, high).fit(daily.groupby(["platform", "date"], as_index=False)[["spend", "revenue"]].sum())
            result = optimizer.recommend(budget)
            table = result.table
            items = [{"entity_key": r.platform, "platform": r.platform, "campaign_id": None, "original": r.current_daily_spend,
                      "optimized": r.recommended_daily_spend, "revenue": r.recommended_daily_spend * r.projected_roas,
                      "roas": r.projected_roas, "action": "Increase" if r.change_pp > 0.01 else "Decrease" if r.change_pp < -0.01 else "Hold",
                      "reason": f"Marginal ROAS {r.marginal_roas:.2f}x at the recommended spend; elasticity {r.elasticity:.2f}."}
                     for r in table.itertuples()]
        else:
            optimizer = CampaignOptimizer(max_change, min_campaign, max_campaign, (low, high)).fit(daily)
            result = optimizer.recommend_campaigns(budget)
            keys = {c.external_key: c for c in db.scalars(select(Campaign).where(Campaign.owner_id == owner_id))}
            items = [{"entity_key": r.campaign_id, "platform": r.platform, "campaign_id": keys[r.campaign_id].id if r.campaign_id in keys else None,
                      "original": r.current_daily_spend, "optimized": r.recommended_daily_spend,
                      "revenue": r.recommended_daily_spend * r.projected_roas, "roas": r.projected_roas, "action": r.action, "reason": r.reason}
                     for r in result.table.itertuples()]
    except ValueError as error:
        raise ValidationFailed(str(error)) from error

    run = OptimizationRun(
        owner_id=owner_id, dataset_id=dataset_id, level=level, total_budget=_money(result.total_daily_budget),
        parameters={"min_share_pct": low * 100, "max_share_pct": high * 100, "max_change_pct": max_change * 100,
                    "min_campaign_budget": min_campaign, "max_campaign_budget": max_campaign, "budget_unit": "per day",
                    "model": "power-law response curves, exact constrained allocation"},
        expected_revenue_current=float(result.current_revenue), expected_revenue_optimized=float(result.recommended_revenue),
        expected_roas_current=float(result.current_roas), expected_roas_optimized=float(result.recommended_roas),
        notes=list(result.notes))
    db.add(run)
    db.flush()
    db.execute(insert(OptimizationItem), [{
        "owner_id": owner_id, "run_id": run.id, "campaign_id": i["campaign_id"], "entity_key": i["entity_key"],
        "platform": i["platform"], "original_budget": _money(i["original"]), "optimized_budget": _money(i["optimized"]),
        "expected_revenue": float(i["revenue"]), "expected_roas": float(i["roas"]), "action": i["action"], "reason": i["reason"]}
        for i in items])
    return run


def list_runs(db: Session, owner_id) -> list[OptimizationRun]:
    return list(db.scalars(select(OptimizationRun).where(OptimizationRun.owner_id == owner_id)
                           .order_by(OptimizationRun.created_at.desc())))


def get_run(db: Session, owner_id, run_id) -> OptimizationRun:
    return get_owned(db, OptimizationRun, run_id, owner_id)


# ------------------------------------------------------------------------------------------- benchmarks
def run_benchmark(db: Session, owner_id, dataset_id, engines: list[str], trials: int, settings: Settings) -> list[BenchmarkResult]:
    dataset = get_owned(db, Dataset, dataset_id, owner_id)
    if dataset.record_count > settings.max_web_dataset_records:
        raise ValidationFailed("This dataset is too large to benchmark from the web interface; use the command line.")
    engines = [e for e in engines if e in ENGINES]
    if not engines:
        raise ValidationFailed("Choose at least one framework.")
    if not 1 <= trials <= 3:
        raise ValidationFailed("Trials must be between 1 and 3.")
    path = Path(dataset.storage_ref)
    if not path.exists():
        raise NotFound("The dataset file is no longer available on this server.")
    frame = run_benchmarks({int(dataset.record_count): path}, tuple(engines), trials)
    saved = []
    for r in frame.to_dict("records"):
        def num(name):
            value = r.get(name)
            return None if value is None or (isinstance(value, float) and np.isnan(value)) else float(value)
        row = BenchmarkResult(
            owner_id=owner_id, dataset_id=dataset.id, dataset_size=int(r["records"]), framework=r["engine"], status=r["status"],
            duration_seconds=num("seconds"), startup_seconds=num("startup_seconds"), memory_mb=num("peak_mem_mb"),
            throughput_rps=num("throughput_rps"), trials=int(r["trials"]) if num("trials") is not None else None,
            details={k: (None if (isinstance(v, float) and np.isnan(v)) else v) for k, v in r.items()
                     if k in ("first_trial_seconds", "warm_seconds", "consistent", "vs_pandas", "phases", "detail")})
        db.add(row)
        saved.append(row)
    db.flush()
    return saved


def list_benchmarks(db: Session, owner_id) -> list[BenchmarkResult]:
    return list(db.scalars(select(BenchmarkResult).where(BenchmarkResult.owner_id == owner_id)
                           .order_by(BenchmarkResult.benchmarked_at.desc(), BenchmarkResult.dataset_size)))
