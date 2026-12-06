"""Project 1: YouTube sentiment import, validation, duplicate handling, analytics and history."""

from pathlib import Path
import pandas as pd
import pytest
from sqlalchemy import func, select

from helpers import upload
from unified.models import ImportJob, ImportRejection, SentimentAnalysis, YoutubeComment, YoutubeVideo
from unified.services import sentiment_service as svc

REAL_CSV = Path(__file__).resolve().parent.parent / "data" / "classified_comments.csv"


def import_ok(account, frame, **form):
    response = upload(account.client, "/sentiment/import/comments", frame, "classified_comments.csv", **form)
    assert response.status_code == 302, response.get_data(as_text=True)[:500]
    return response


def test_import_persists_comments_with_original_values(account, db, project1_csv):
    import_ok(account, project1_csv, method="Project 1 pipeline")
    assert db.scalar(select(func.count(YoutubeComment.id))) == 60
    comment = db.scalar(select(YoutubeComment).where(YoutubeComment.source_comment_id == "c0004"))
    row = project1_csv[project1_csv.comment_id == "c0004"].iloc[0]
    assert comment.comment_text == row.comment and comment.sentiment == row.sentiment
    assert comment.sentiment_score == pytest.approx(row.sentiment_score) and comment.confidence == pytest.approx(row.confidence)
    assert comment.like_count == row.like_count and comment.reply_count == row.reply_count
    assert comment.published_at.isoformat().startswith(row.published_at[:10])
    assert comment.owner_id == account.id
    video = db.scalar(select(YoutubeVideo))
    assert video.video_id == "VID12345678" and video.title is None and video.channel_name is None  # nothing invented


def test_commenter_handles_are_not_stored(account, db, project1_csv):
    import_ok(account, project1_csv, method="Project 1 pipeline")
    hashes = set(db.scalars(select(YoutubeComment.author_hash)))
    assert all(h and len(h) == 64 and not h.startswith("@") for h in hashes)
    assert len(hashes) == 17  # distinct commenters are still countable
    dump = " ".join(db.scalars(select(YoutubeComment.comment_text))) + " ".join(h for h in hashes)
    assert "@user" not in dump


def test_analysis_record_matches_the_data(account, db, project1_csv):
    import_ok(account, project1_csv, method="Project 1 pipeline")
    analysis = db.scalar(select(SentimentAnalysis))
    assert (analysis.total_comments, analysis.positive_count, analysis.neutral_count, analysis.negative_count) == (60, 20, 20, 20)
    assert float(analysis.positive_pct) == pytest.approx(33.333, abs=0.001) and analysis.method == "Project 1 pipeline"
    assert analysis.owner_id == account.id and analysis.source == "comments"


def test_reimporting_the_identical_file_is_refused(account, db, project1_csv):
    import_ok(account, project1_csv, method="Project 1 pipeline")
    again = upload(account.client, "/sentiment/import/comments", project1_csv, "again.csv", method="Project 1 pipeline")
    assert again.status_code == 409 and b"already imported" in again.data
    assert db.scalar(select(func.count(YoutubeComment.id))) == 60
    assert db.scalar(select(func.count(SentimentAnalysis.id))) == 1


def test_overlapping_file_only_adds_new_comments_and_reports_duplicates(account, db, project1_csv):
    import_ok(account, project1_csv.iloc[:40], method="First batch")
    import_ok(account, project1_csv, method="Second batch")
    assert db.scalar(select(func.count(YoutubeComment.id))) == 60
    job = db.scalars(select(ImportJob).order_by(ImportJob.started_at)).all()[-1]
    assert (job.rows_total, job.rows_accepted, job.rows_duplicate, job.rows_rejected) == (60, 20, 40, 0)
    assert job.status == "completed_with_errors"
    assert db.scalar(select(func.count(SentimentAnalysis.id))) == 2  # history of analyses is kept


def test_duplicate_ids_inside_one_file_are_reported_not_silently_dropped(account, db, project1_csv):
    frame = pd.concat([project1_csv.iloc[:5], project1_csv.iloc[:2]])
    import_ok(account, frame, method="dups")
    job = db.scalar(select(ImportJob))
    assert job.rows_accepted == 5 and job.rows_duplicate == 2
    reasons = [r.reason for r in db.scalars(select(ImportRejection))]
    assert len(reasons) == 2 and all("duplicate" in r for r in reasons)


def test_invalid_rows_are_rejected_with_reasons(account, db, project1_csv):
    frame = project1_csv.iloc[:10].copy().astype(object)
    frame.loc[0, "sentiment"] = "Happy"
    frame.loc[1, "comment_id"] = ""
    frame.loc[2, "published_at"] = "not-a-date"
    frame.loc[3, "sentiment_score"] = "7"
    frame.loc[4, "confidence"] = "abc"
    frame.loc[5, "like_count"] = "-3"
    frame.loc[6, "comment"] = "   "
    frame.loc[7, "video_id"] = "bad id!"
    response = import_ok(account, frame, method="mixed quality")
    job = db.scalar(select(ImportJob))
    assert job.rows_total == 10 and job.rows_accepted == 2 and job.rows_rejected == 8 and job.status == "completed_with_errors"
    reasons = " | ".join(r.reason for r in db.scalars(select(ImportRejection)))
    for fragment in ("unrecognised sentiment", "comment_id", "published_at", "sentiment_score", "confidence", "like_count",
                     "comment text is empty", "video_id"):
        assert fragment in reasons
    detail = account.client.get(response.headers["Location"])
    assert detail.status_code == 200 and b"Rejected and skipped rows" in detail.data
    download = account.client.get(response.headers["Location"] + "/rejections.csv")
    assert download.mimetype == "text/csv" and download.get_data(as_text=True).count("\n") >= 9


def test_missing_required_columns_fail_the_import_and_save_nothing(account, db, project1_csv):
    response = upload(account.client, "/sentiment/import/comments", project1_csv.drop(columns=["sentiment"]), "x.csv", method="manual run")
    assert response.status_code == 422 and b"missing required columns" in response.data
    assert db.scalar(select(func.count(YoutubeComment.id))) == 0
    assert db.scalar(select(ImportJob.status)) == "failed"
    # a failed import does not block a corrected retry
    import_ok(account, project1_csv, method="Project 1 pipeline")


@pytest.mark.parametrize("content,expected", [(b"", 422), (b"comment_id,video_id,comment,sentiment\n", 422), (b"\x00\x01\x02binary", 422)])
def test_empty_header_only_and_binary_files(account, db, content, expected):
    assert upload(account.client, "/sentiment/import/comments", content, "x.csv", method="manual run").status_code == expected
    assert db.scalar(select(func.count(YoutubeComment.id))) == 0


def test_only_csv_files_and_size_limit(account):
    assert upload(account.client, "/sentiment/import/comments", b"a,b\n1,2\n", "notes.txt", method="manual run").status_code == 422
    assert upload(account.client, "/sentiment/import/comments", b"a" * (6 * 1024 * 1024), "big.csv", method="manual run").status_code in (413, 422)
    assert account.client.post("/sentiment/import/comments", data={"method": "m"}).status_code == 422


def test_import_is_atomic_when_something_fails_midway(account, db, project1_csv, monkeypatch):
    original = svc.create_analysis

    def boom(*a, **k):
        raise RuntimeError("simulated crash after the comments were inserted")
    monkeypatch.setattr(svc, "create_analysis", boom)
    with pytest.raises(RuntimeError):
        upload(account.client, "/sentiment/import/comments", project1_csv, "x.csv", method="manual run")
    monkeypatch.setattr(svc, "create_analysis", original)
    assert db.scalar(select(func.count(YoutubeComment.id))) == 0
    import_ok(account, project1_csv, method="Project 1 pipeline")  # and the file can be imported again afterwards
    assert db.scalar(select(func.count(YoutubeComment.id))) == 60


def test_utf8_bom_and_alternative_column_names(account, db):
    csv = "\ufeffid,videoId,text,label,publishedAt,likes\nz1,abcDEF12345,great video,positive,2020-05-01,3\n"
    import_ok(account, csv, method="renamed columns")
    comment = db.scalar(select(YoutubeComment))
    assert comment.source_comment_id == "z1" and comment.sentiment == "Positive" and comment.like_count == 3


def test_distribution_trend_engagement_and_extremes(account, db, project1_csv):
    import_ok(account, project1_csv, method="manual run")
    video = db.scalar(select(YoutubeVideo))
    dist = svc.distribution(db, account.id, video.id)
    assert dist["total"] == 60 and dist["counts"] == {"Positive": 20, "Neutral": 20, "Negative": 20}
    assert sum(dist["pct"].values()) == pytest.approx(100)
    trend = svc.trend(db, account.id, video.id, "month")
    assert sum(p["total"] for p in trend["series"]) == 60 and len(trend["series"]) == 3 and trend["undated"] == 0
    assert len(svc.trend(db, account.id, video.id, "day")["series"]) > 3
    with pytest.raises(svc.ValidationFailed):
        svc.trend(db, account.id, video.id, "fortnight")
    engagement = {e["sentiment"]: e for e in svc.engagement(db, account.id, video.id)}
    expected = project1_csv.groupby("sentiment").like_count.mean()
    assert engagement["Positive"]["avg_likes"] == pytest.approx(expected["Positive"])
    assert sum(e["like_share_pct"] for e in engagement.values()) == pytest.approx(100)
    extremes = svc.trend_extremes(trend["series"], min_comments=5)
    assert extremes and {"most_positive", "most_negative"} <= set(extremes)
    assert svc.trend_extremes(trend["series"], min_comments=500) is None


def test_top_comments_search_and_paging(account, db, project1_csv):
    import_ok(account, project1_csv, method="manual run")
    video = db.scalar(select(YoutubeVideo))
    top = svc.top_comments(db, account.id, video.id, "Positive", 3)
    assert [c.like_count for c in top] == sorted((c.like_count for c in top), reverse=True) and all(c.sentiment == "Positive" for c in top)
    rows, total = svc.comments_page(db, account.id, video.id, "Negative", None, 1, 10)
    assert total == 20 and len(rows) == 10
    rows, total = svc.comments_page(db, account.id, video.id, None, "number 7", 1)
    assert total == 1 and "number 7" in rows[0].comment_text
    assert svc.comments_page(db, account.id, video.id, None, "100%_wild\\card", 1)[1] == 0  # wildcards are escaped


def test_analysis_history_and_comparison(account, db, project1_csv):
    import_ok(account, project1_csv.iloc[:30], method="first")
    import_ok(account, project1_csv, method="second")
    video = db.scalar(select(YoutubeVideo))
    history = svc.analysis_history(db, account.id, video.id)
    assert [a.total_comments for a in history] == [60, 30]
    comparison = svc.compare_analyses(db, account.id, history[1].id, history[0].id)
    assert comparison["delta_comments"] == 30


def test_video_pages_render_with_real_numbers(account, db, project1_csv):
    import_ok(account, project1_csv, method="manual run")
    video = db.scalar(select(YoutubeVideo))
    html = account.client.get(f"/sentiment/videos/{video.id}").get_data(as_text=True)
    assert "33.3%" in html and "Analysis history" in html and "carries no video title" in html
    assert account.client.get(f"/sentiment/videos/{video.id}?grain=week&sentiment=Positive&q=number&page=1").status_code == 200
    assert account.client.get(f"/sentiment/videos/{video.id}?grain=bogus").status_code == 200
    assert account.client.get("/sentiment").status_code == 200


def test_metadata_import_updates_video_and_manual_edit(account, db, project1_csv):
    import_ok(account, project1_csv, method="manual run")
    meta = "video_id,title,channel_name,url,published_at\nVID12345678,Great Ad,Some Channel,https://www.youtube.com/watch?v=VID12345678,2019-01-01\nBAD ID,x,y,z,w\n"
    response = upload(account.client, "/sentiment/import/metadata", meta, "meta.csv")
    assert response.status_code == 302
    video = db.scalar(select(YoutubeVideo).where(YoutubeVideo.video_id == "VID12345678"))
    db.refresh(video)
    assert video.title == "Great Ad" and video.channel_name == "Some Channel"
    assert db.scalar(select(ImportJob.rows_rejected).where(ImportJob.kind == "youtube_video_metadata")) == 1
    assert account.client.post(f"/sentiment/videos/{video.id}/edit", data={"title": "T" * 400}).status_code == 422
    assert account.client.post(f"/sentiment/videos/{video.id}/edit", data={"title": "New", "url": "javascript:alert(1)"}).status_code == 422
    assert account.client.post(f"/sentiment/videos/{video.id}/edit", data={"title": "New", "url": "https://example.com"}).status_code == 302


def test_aggregated_results_import(account, db):
    csv = "video_id,positive_count,neutral_count,negative_count,method\nAGG1234567,50,30,20,External tool\nAGG7654321,x,1,1,bad\n"
    assert upload(account.client, "/sentiment/import/results", csv, "agg.csv").status_code == 302
    analysis = db.scalar(select(SentimentAnalysis).where(SentimentAnalysis.source == "aggregate"))
    assert analysis.total_comments == 100 and float(analysis.positive_pct) == 50 and analysis.method == "External tool"
    assert db.scalar(select(ImportJob.rows_rejected).where(ImportJob.kind == "sentiment_results")) == 1


def test_delete_video_removes_comments_and_analyses(account, db, project1_csv):
    import_ok(account, project1_csv, method="manual run")
    video = db.scalar(select(YoutubeVideo))
    assert account.client.post(f"/sentiment/videos/{video.id}/delete").status_code == 302
    assert db.scalar(select(func.count(YoutubeComment.id))) == 0 and db.scalar(select(func.count(SentimentAnalysis.id))) == 0


@pytest.mark.skipif(not REAL_CSV.exists(), reason="the original Project 1 export is not in this checkout")
def test_real_project1_export_is_imported_faithfully(account, db):
    source = pd.read_csv(REAL_CSV)
    response = upload(account.client, "/sentiment/import/comments", REAL_CSV.read_bytes(), "classified_comments.csv", method="Project 1 export")
    assert response.status_code == 302
    job = db.scalar(select(ImportJob))
    assert job.rows_total == len(source) and job.rows_accepted + job.rows_rejected + job.rows_duplicate == len(source)
    video = db.scalar(select(YoutubeVideo))
    dist = svc.distribution(db, account.id, video.id)
    valid = source[source.sentiment.str.title().isin(["Positive", "Neutral", "Negative"])]
    for label in ("Positive", "Neutral", "Negative"):
        assert dist["counts"][label] <= int((valid.sentiment.str.title() == label).sum())
    assert dist["total"] == job.rows_accepted
    assert job.rows_accepted >= 0.99 * len(source), f"too many rejected: {job.rows_rejected} rejected, {job.rows_duplicate} duplicates"
    assert db.scalar(select(func.count(func.distinct(YoutubeComment.author_hash)))) > 100
