"""成效：只顯示真實觀察資料；沒有資料就明講，不用模擬數字填空。"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.analytics import AnalyticsAgent, compute_post_observation_metrics
from app.web.ui import render

router = APIRouter()
MIN_POSTS_FOR_ADVICE = 3


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:.1f}%"


@router.get("/analytics", response_class=HTMLResponse)
def analytics(request: Request) -> HTMLResponse:
    repo = request.app.state.repo
    active = repo.get_active_account()
    market = repo.get_market_profile(active.account_id)
    post_ids = {p.post_id for p in repo.list_posts(account_id=active.account_id)}
    all_obs = repo.list_post_observations(include_mock=True)
    real = [o for o in repo.list_post_observations(include_mock=False) if o.post_id in post_ids]
    hidden_mock = sum(1 for o in all_obs if o.is_mock)

    summaries = []
    rows = []
    best = ""
    if real:
        agent = AnalyticsAgent()
        views_by_slot: dict[str, list[int]] = {}
        for o in real:
            if o.views is not None:
                views_by_slot.setdefault(o.slot.value, []).append(o.views)
        for s in agent.summarize_by_slot(real):
            v = views_by_slot.get(s.slot.value, [])
            summaries.append(
                {
                    "avg_views": f"{sum(v) / len(v):,.0f}" if v else "—",
                    "avg_views_n": sum(v) / len(v) if v else None,
                    "views_n": len(v),
                    "slot": s.slot,
                    "track": market.track_name(s.slot),
                    "time": market.time_for(s.slot),
                    "posts": s.post_count,
                    "full_rate": _pct(s.avg_full_engagement_rate),
                    "save_share": _pct(s.avg_save_share_ratio),
                    "verified": s.verified_new_followers_total,
                    "correlated": s.correlated_new_followers_total,
                    "partial": s.partial_rate_post_count,
                }
            )
        for o in real:
            m = compute_post_observation_metrics(o)
            rows.append({"o": o, "rate": _pct(m.rate_value), "rate_kind": m.rate_type.value})
        ranked = sorted((x for x in summaries if x["avg_views_n"] is not None), key=lambda x: -x["avg_views_n"])  # type: ignore[operator]
        if len(ranked) >= 2:
            top = ranked[0]
            reliable = all(int(x["views_n"]) >= MIN_POSTS_FOR_ADVICE for x in ranked)  # type: ignore[call-overload]
            best = f"目前平均觀看最高的時段是 {top['time']} {top['track']}（平均 {top['avg_views']}）" + (
                "。" if reliable else f"；每個時段至少要有 {MIN_POSTS_FOR_ADVICE} 篇資料才可靠，先繼續記錄。"
            )
    last_observed = max((o.observed_at for o in real), default=None)
    return render(
        request, "analytics.html", "analytics", "成效",
        summaries=summaries, rows=rows, hidden_mock=hidden_mock, last_observed=last_observed, best=best,
    )  # fmt: skip
