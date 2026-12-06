"""Chart.js configuration builders for the shared ``chart`` macro."""

from __future__ import annotations

SENTIMENT_COLORS = {"Positive": "#1f8a5b", "Neutral": "#8a99a6", "Negative": "#c43a52"}
PALETTE = ["#0b7a75", "#e9a23b", "#3568b5", "#c43a52", "#7a5cc2", "#1f8a5b", "#8a99a6"]


def _base(kind: str, labels, datasets, legend=True, stacked=False, y_title: str | None = None) -> dict:
    options = {"responsive": True, "maintainAspectRatio": False, "plugins": {"legend": {"display": legend}}}
    if kind in ("bar", "line"):
        options["scales"] = {"x": {"stacked": stacked}, "y": {"stacked": stacked, "beginAtZero": True,
                                                              **({"title": {"display": True, "text": y_title}} if y_title else {})}}
    return {"type": kind, "data": {"labels": list(labels), "datasets": datasets}, "options": options}


def sentiment_doughnut(counts: dict) -> dict:
    labels = list(counts)
    return _base("doughnut", labels, [{"data": [counts[k] for k in labels], "backgroundColor": [SENTIMENT_COLORS[k] for k in labels]}])


def sentiment_trend(series: list[dict], percent: bool = False) -> dict:
    labels = [p["period"].strftime("%Y-%m-%d") for p in series]
    datasets = []
    for label in ("Positive", "Neutral", "Negative"):
        values = [(p[label] * 100 / p["total"]) if percent and p["total"] else p[label] for p in series]
        datasets.append({"label": label, "data": values, "backgroundColor": SENTIMENT_COLORS[label]})
    return _base("bar", labels, datasets, stacked=True, y_title="% of comments" if percent else "Comments")


def simple_bar(labels, values, label: str, color: str = "#0b7a75", horizontal: bool = False) -> dict:
    cfg = _base("bar", labels, [{"label": label, "data": values, "backgroundColor": color}], legend=False)
    if horizontal:
        cfg["options"]["indexAxis"] = "y"
    return cfg


def grouped_bar(labels, series: dict[str, list], colors=None) -> dict:
    colors = colors or PALETTE
    return _base("bar", labels, [{"label": name, "data": data, "backgroundColor": colors[i % len(colors)]}
                                 for i, (name, data) in enumerate(series.items())])


def lines(labels, series: dict[str, list], colors=None) -> dict:
    colors = colors or PALETTE
    return _base("line", labels, [{"label": name, "data": data, "borderColor": colors[i % len(colors)],
                                   "backgroundColor": colors[i % len(colors)], "tension": 0.25, "pointRadius": 2}
                                  for i, (name, data) in enumerate(series.items())])
