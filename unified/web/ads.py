"""Project 2 pages: datasets, campaigns, creatives, performance, optimisation and benchmarks."""

from __future__ import annotations

import dataclasses

from flask import Blueprint, Response, redirect, render_template, request, url_for

from ad_engine.creatives import build_creative, render_ad_preview_html, render_artwork_svg
from ..models import Campaign, CampaignVideoMapping, Creative, Dataset, OptimizationRun, YoutubeVideo
from ..services import ads_service as svc
from ..services.common import ServiceError, get_owned
from sqlalchemy import select
from . import charts, get_db, settings
from .helpers import owner_id, stored_upload

bp = Blueprint("ads", __name__, url_prefix="/ads", template_folder="templates")
ARTWORK_SIZES = {"Facebook": (600, 314), "Instagram": (400, 400), "TikTok": (270, 480), "YouTube": (480, 270), "Google": (240, 240)}


def _render_overview(error=None, errors=None, status=200, form=None):
    db, owner = get_db(), owner_id()
    dataset_id = request.args.get("dataset") or None
    platform = request.args.get("platform") or None
    datasets = svc.list_datasets(db, owner)
    if dataset_id:
        get_owned(db, Dataset, dataset_id, owner)
    rows = svc.campaign_totals(db, owner, dataset_id, platform)
    platforms = svc.platform_totals(rows)
    cfg = {}
    if platforms:
        labels = [p["platform"] for p in platforms]
        cfg = dict(roas=charts.simple_bar(labels, [round(p["roas"] or 0, 2) for p in platforms], "ROAS (x)"),
                   spend=charts.grouped_bar(labels, {"Spend": [round(p["spend"]) for p in platforms], "Revenue": [round(p["revenue"]) for p in platforms]}),
                   ctr=charts.simple_bar(labels, [round(p["ctr_pct"] or 0, 2) for p in platforms], "CTR (%)", "#e9a23b"))
    html = render_template("ads/overview.html", page="ads", datasets=datasets, rows=rows, platforms=platforms, charts=cfg,
                           dataset_id=dataset_id, platform=platform, error=error, errors=errors or {}, form=form or {},
                           max_records=settings().max_web_dataset_records, status_options=svc.CAMPAIGN_STATUSES)
    return html, status


@bp.get("")
def overview():
    return _render_overview()


def _handle(action, error_form=None):
    try:
        return action()
    except ServiceError as error:
        # No rollback here: a failed import is recorded as a "failed" job, while its data changes were already
        # undone by the savepoint inside the service.
        return _render_overview(error.message, error.field_errors, error.status_code, error_form)


@bp.post("/datasets/generate")
def generate_dataset():
    def action():
        try:
            records, seed = int(request.form.get("records", "0")), int(request.form.get("seed", "42"))
        except ValueError:
            return _render_overview("Records and seed must be whole numbers.", {}, 422)
        dataset, job = svc.generate_dataset(get_db(), owner_id(), records, seed, request.form.get("name"), settings())
        return redirect(url_for("imports.detail", job_id=job.id))
    return _handle(action)


@bp.post("/datasets/import")
def import_dataset():
    def action():
        dataset, job = svc.register_dataset(get_db(), owner_id(), stored_upload(), request.form.get("name"), "uploaded")
        return redirect(url_for("imports.detail", job_id=job.id))
    return _handle(action)


@bp.post("/datasets/<dataset_id>/delete")
def delete_dataset(dataset_id):
    svc.delete_dataset(get_db(), owner_id(), dataset_id, request.form.get("delete_campaigns") == "on")
    return redirect(url_for("ads.overview"))


@bp.post("/performance/import")
def import_performance():
    def action():
        job = svc.import_performance(get_db(), owner_id(), stored_upload())
        return redirect(url_for("imports.detail", job_id=job.id))
    return _handle(action)


@bp.post("/campaigns")
def create_campaign():
    def action():
        campaign = svc.create_campaign(get_db(), owner_id(), request.form.to_dict())
        return redirect(url_for("ads.campaign_detail", campaign_id=campaign.id))
    return _handle(action, request.form.to_dict())


@bp.get("/campaigns/<campaign_id>")
def campaign_detail(campaign_id):
    db, owner = get_db(), owner_id()
    campaign = get_owned(db, Campaign, campaign_id, owner)
    totals = next(t for t in svc.campaign_totals(db, owner) if t["campaign"].id == campaign.id)
    series = svc.campaign_series(db, owner, campaign.id, request.args.get("grain", "month") if request.args.get("grain") in ("day", "week", "month") else "month")
    creative = db.scalar(select(Creative).where(Creative.campaign_id == campaign.id, Creative.owner_id == owner).limit(1))
    preview = None
    if creative is not None:
        spec = build_creative(campaign.external_key, campaign.platform, campaign.objective, campaign.target_audience or "")
        preview = render_ad_preview_html(dataclasses.replace(spec, headline=creative.headline, description=creative.description,
                                                              cta=creative.call_to_action))
    links = db.execute(select(CampaignVideoMapping, YoutubeVideo).join(
        YoutubeVideo, (YoutubeVideo.id == CampaignVideoMapping.video_pk) & (YoutubeVideo.owner_id == owner))
        .where(CampaignVideoMapping.campaign_id == campaign.id, CampaignVideoMapping.owner_id == owner)).all()
    labels = [p["period"].strftime("%Y-%m-%d") for p in series]
    return render_template("ads/campaign.html", page="ads", campaign=campaign, totals=totals, creative=creative, preview=preview,
                           links=links, status_options=svc.CAMPAIGN_STATUSES, errors={},
                           charts=dict(money=charts.lines(labels, {"Spend": [round(p["spend"], 2) for p in series],
                                                                    "Revenue": [round(p["revenue"], 2) for p in series]}),
                                       funnel=charts.lines(labels, {"Clicks": [p["clicks"] for p in series],
                                                                     "Conversions": [p["conversions"] for p in series]})))


@bp.get("/campaigns/<campaign_id>/artwork.svg")
def artwork(campaign_id):
    campaign = get_owned(get_db(), Campaign, campaign_id, owner_id())
    spec = build_creative(campaign.external_key, campaign.platform, campaign.objective, campaign.target_audience or "")
    width, height = ARTWORK_SIZES.get(campaign.platform, (600, 314))
    response = Response(render_artwork_svg(spec, width, height), mimetype="image/svg+xml")
    response.headers["Cache-Control"] = "private, max-age=300"
    return response


@bp.post("/campaigns/<campaign_id>/edit")
def edit_campaign(campaign_id):
    try:
        svc.update_campaign(get_db(), owner_id(), campaign_id, request.form.to_dict())
    except ServiceError as error:
        get_db().rollback()
        return render_template("error.html", page="ads", code=error.status_code, msg=error.message + " " + " ".join(
            m for ms in error.field_errors.values() for m in ms)), error.status_code
    return redirect(url_for("ads.campaign_detail", campaign_id=campaign_id))


@bp.post("/campaigns/<campaign_id>/delete")
def delete_campaign(campaign_id):
    svc.delete_campaign(get_db(), owner_id(), campaign_id)
    return redirect(url_for("ads.overview"))


# ------------------------------------------------------------------ optimisation
@bp.get("/optimization")
def optimization():
    db, owner = get_db(), owner_id()
    return render_template("ads/optimization.html", page="ads", datasets=svc.list_datasets(db, owner), runs=svc.list_runs(db, owner),
                           error=None)


@bp.post("/optimization/run")
def run_optimization():
    db, owner = get_db(), owner_id()
    try:
        run = svc.run_optimization(db, owner, request.form.get("dataset_id") or None, request.form.get("level", "platform"),
                                   request.form.to_dict())
    except ServiceError as error:
        db.rollback()
        return render_template("ads/optimization.html", page="ads", datasets=svc.list_datasets(db, owner), runs=svc.list_runs(db, owner),
                               error=error.message), error.status_code
    return redirect(url_for("ads.optimization_detail", run_id=run.id))


@bp.get("/optimization/<run_id>")
def optimization_detail(run_id):
    run = get_owned(get_db(), OptimizationRun, run_id, owner_id())
    items = sorted(run.items, key=lambda i: float(i.optimized_budget), reverse=True)
    by_platform: dict[str, list[float]] = {}
    for item in items:
        agg = by_platform.setdefault(item.platform or item.entity_key, [0.0, 0.0])
        agg[0] += float(item.original_budget)
        agg[1] += float(item.optimized_budget)
    labels = list(by_platform)
    cfg = charts.grouped_bar(labels, {"Original daily budget": [round(by_platform[k][0], 2) for k in labels],
                                      "Optimised daily budget": [round(by_platform[k][1], 2) for k in labels]})
    return render_template("ads/optimization_run.html", page="ads", run=run, items=items, chart_cfg=cfg)


# ------------------------------------------------------------------ benchmarks
@bp.get("/benchmarks")
def benchmarks():
    db, owner = get_db(), owner_id()
    results = svc.list_benchmarks(db, owner)
    cfg = None
    ok = [r for r in results if r.status == "ok" and r.duration_seconds]
    if ok:
        sizes = sorted({r.dataset_size for r in ok})
        cfg = charts.grouped_bar([f"{s:,}" for s in sizes], {
            fw: [next((round(r.duration_seconds, 3) for r in ok if r.framework == fw and r.dataset_size == s), None) for s in sizes]
            for fw in sorted({r.framework for r in ok})})
    return render_template("ads/benchmarks.html", page="ads", datasets=svc.list_datasets(db, owner), results=results, chart_cfg=cfg,
                           engines=svc.ENGINES, error=None)


@bp.post("/benchmarks/run")
def run_benchmark():
    db, owner = get_db(), owner_id()
    try:
        svc.run_benchmark(db, owner, request.form.get("dataset_id"), request.form.getlist("engines"),
                          int(request.form.get("trials", "1") or 1), settings())
    except (ServiceError, ValueError) as error:
        db.rollback()
        message = error.message if isinstance(error, ServiceError) else "Trials must be a whole number."
        status = error.status_code if isinstance(error, ServiceError) else 422
        return render_template("ads/benchmarks.html", page="ads", datasets=svc.list_datasets(db, owner), results=svc.list_benchmarks(db, owner),
                               chart_cfg=None, engines=svc.ENGINES, error=message), status
    return redirect(url_for("ads.benchmarks"))
