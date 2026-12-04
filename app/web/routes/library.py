"""內容庫：已製作的貼文，依狀態篩選，卡片預設只顯示縮圖列。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response

from app.adapters import get_uploader_adapter
from app.errors import AutotokSystemError
from app.models import AnalyticsSourceTier, CarouselPostPackage, PostPerformanceObservation, PostStatus
from app.pipeline import approve_post
from app.publisher import discard_post, mark_inbox_post_published
from app.scheduler import discard_overdue, reschedule_overdue
from app.web.ui import render, toast

router = APIRouter()

STATUS_LABEL = {
    PostStatus.DRAFT: ("備稿", ""),
    PostStatus.RESEARCHED: ("備稿", ""),
    PostStatus.GENERATING: ("生成中", ""),
    PostStatus.READY_TO_REVIEW: ("待審稿", "warn"),
    PostStatus.QUALITY_FAILED: ("品質未通過", "err"),
    PostStatus.READY: ("可發布", "ok"),
    PostStatus.SCHEDULED: ("已排程", "ok"),
    PostStatus.PUBLISHING: ("發布中", ""),
    PostStatus.PUBLISHED: ("已發布", "ok"),
    PostStatus.SENT_TO_INBOX: ("已傳到收件匣，待你在 App 發布", "warn"),
    PostStatus.FAILED: ("發布失敗", "err"),
    PostStatus.UNKNOWN: ("狀態未知", "warn"),
    PostStatus.BLOCKED_NEEDS_AUTH: ("需要授權", "warn"),
    PostStatus.DISCARDED: ("已作廢", ""),
}


def media_urls(directory: Path, artifacts_root: Path) -> list[str]:
    """把資料夾內的 slide_*.jpg 轉成 /media 網址；不在 artifacts 底下就略過。"""
    try:
        rel = directory.resolve().relative_to(artifacts_root.resolve())
    except (ValueError, OSError):
        return []
    if not directory.is_dir():
        return []
    return [f"/media/{rel.as_posix()}/{f.name}" for f in sorted(directory.glob("slide_*.jpg"))]


def post_view(p: CarouselPostPackage, artifacts_root: Path) -> dict[str, object]:
    label, kind = STATUS_LABEL.get(p.status, (p.status.value, ""))
    zh_dir = p.media_dir.parent / "zh_tw"
    return {
        "post": p,
        "status_label": label,
        "status_kind": kind,
        "target_thumbs": media_urls(p.media_dir, artifacts_root),
        "zh_thumbs": media_urls(zh_dir, artifacts_root),
    }


@router.get("/library", response_class=HTMLResponse)
def library(request: Request, status: str = "") -> HTMLResponse:
    repo = request.app.state.repo
    active = repo.get_active_account()
    artifacts_root = request.app.state.project_root / "artifacts"
    posts = repo.list_posts(account_id=active.account_id)
    groups = {"待處理": {PostStatus.READY_TO_REVIEW, PostStatus.QUALITY_FAILED, PostStatus.DRAFT, PostStatus.RESEARCHED, PostStatus.GENERATING, PostStatus.UNKNOWN, PostStatus.BLOCKED_NEEDS_AUTH}, "可發布": {PostStatus.READY, PostStatus.SCHEDULED, PostStatus.PUBLISHING}, "已發布": {PostStatus.PUBLISHED, PostStatus.SENT_TO_INBOX}, "失敗": {PostStatus.FAILED}, "已作廢": {PostStatus.DISCARDED}}
    counts = {name: sum(1 for p in posts if p.status in members) for name, members in groups.items()}
    if status in groups:
        posts = [p for p in posts if p.status in groups[status]]
    views = [post_view(p, artifacts_root) for p in posts]
    return render(request, "library.html", "library", "內容庫", views=views, counts=counts, status=status, total=len(repo.list_posts(account_id=active.account_id)))


@router.post("/library/mark-published")
def mark_published(request: Request, post_id: str = Form(...)) -> Response:
    """你在 TikTok App 按下發布後，回來標記：狀態改為已發布，Notion 跟著同步，並刪除網站上的暫存圖片。"""
    repo = request.app.state.repo
    active = repo.get_active_account()
    if next((p for p in repo.list_posts(account_id=active.account_id) if p.post_id == post_id), None) is None:
        return toast(Response(status_code=200), "找不到這篇貼文", "err")
    try:
        msg = mark_inbox_post_published(repo, request.app.state.settings, post_id)
    except AutotokSystemError as exc:
        return toast(Response(status_code=200), str(exc), "err")
    return toast(Response(status_code=200), msg)


@router.post("/library/approve")
def approve(request: Request, post_id: str = Form(...)) -> Response:
    """審稿通過：待審稿 → 可發布。"""
    repo = request.app.state.repo
    active = repo.get_active_account()
    if next((p for p in repo.list_posts(account_id=active.account_id) if p.post_id == post_id), None) is None:
        return toast(Response(status_code=200), "找不到這篇貼文", "err")
    try:
        approve_post(repo, post_id)
    except AutotokSystemError as exc:
        return toast(Response(status_code=200), str(exc), "err")
    return toast(Response(status_code=200), "已核准，會排入發布（時段已過的話會自動順延）", refresh=True)


@router.post("/library/reschedule-overdue")
def reschedule(request: Request) -> Response:
    """把過了發文時間還沒送出的可發布貼文，依序排進之後的空檔。"""
    repo = request.app.state.repo
    active = repo.get_active_account()
    results = reschedule_overdue(repo, active.account_id)
    if not results:
        return toast(Response(status_code=200), "沒有過期的貼文需要重新排程")
    moved = sum(1 for r in results if "→" in r)
    return toast(Response(status_code=200), f"已重新排程 {moved} 篇" + (f"，{len(results) - moved} 篇找不到空檔" if moved < len(results) else ""), refresh=True)


@router.post("/library/discard")
def discard(request: Request, post_id: str = Form(...)) -> Response:
    """作廢一篇：不發布、不佔時段。"""
    repo = request.app.state.repo
    active = repo.get_active_account()
    if next((p for p in repo.list_posts(account_id=active.account_id) if p.post_id == post_id), None) is None:
        return toast(Response(status_code=200), "找不到這篇貼文", "err")
    try:
        msg = discard_post(repo, request.app.state.settings, post_id)
    except AutotokSystemError as exc:
        return toast(Response(status_code=200), str(exc), "err")
    return toast(Response(status_code=200), msg, refresh=True)


@router.post("/library/discard-overdue")
def discard_overdue_route(request: Request) -> Response:
    """把過了發文時間還沒送出的貼文全部作廢。"""
    repo = request.app.state.repo
    active = repo.get_active_account()
    ids = discard_overdue(repo, active.account_id)
    return toast(Response(status_code=200), f"已作廢 {len(ids)} 篇過期貼文" if ids else "沒有過期的貼文", refresh=bool(ids))


OBSERVE_WINDOWS = (24, 72, 168)


def _count(value: str) -> int | None:
    """空白代表沒有這項資料（保留 None，不填 0）；接受 1,234 或 1.2k、1.5萬 這類寫法。"""
    raw = value.strip().replace(",", "").lower()
    if not raw:
        return None
    mult = 1
    if raw.endswith("k"):
        raw, mult = raw[:-1], 1000
    elif raw.endswith(("萬", "w")):
        raw, mult = raw[:-1], 10000
    elif raw.endswith("m"):
        raw, mult = raw[:-1], 1_000_000
    try:
        n = round(float(raw) * mult)
    except ValueError as exc:
        raise ValueError(f"看不懂的數字：{value}") from exc
    if n < 0:
        raise ValueError(f"數字不能是負的：{value}")
    return n


@router.post("/library/observe")
async def observe(request: Request) -> Response:
    """手動記錄成效（從 TikTok App 的數據分析抄過來）。同一篇、同一個觀察時間點再存一次會覆蓋。"""
    repo = request.app.state.repo
    form = await request.form()
    post_id = str(form.get("post_id", ""))
    active = repo.get_active_account()
    post = next((p for p in repo.list_posts(account_id=active.account_id) if p.post_id == post_id), None)
    if post is None:
        return toast(Response(status_code=200), "找不到這篇貼文", "err")
    try:
        window = int(str(form.get("window_hours", "72")))
        if window not in OBSERVE_WINDOWS:
            raise ValueError("觀察時間點只能是 24、72 或 168 小時")
        values = {k: _count(str(form.get(k, ""))) for k in ("views", "likes", "comments", "shares", "saves")}
    except ValueError as exc:
        return toast(Response(status_code=200), str(exc), "err")
    if all(v is None for v in values.values()):
        return toast(Response(status_code=200), "至少要填一項數字", "err")
    repo.upsert_post_observation(
        PostPerformanceObservation(
            observation_id=f"obs-{post_id}-{window}h", post_id=post_id, slot=post.slot,
            observed_at=datetime.now(UTC).isoformat(), window_hours=window,
            source_tier=AnalyticsSourceTier.CREATOR_BACKEND_VERIFIED, experiment_variant="manual", **values,
        )
    )  # fmt: skip
    return toast(Response(status_code=200), f"已記錄 {window} 小時的成效")


@router.post("/library/export")
def export_post(request: Request, post_id: str = Form(...)) -> Response:
    """匯出發布包（圖片、貼文文字、清單）。不會對 TikTok 發出任何請求。"""
    repo = request.app.state.repo
    active = repo.get_active_account()
    pkg = next((p for p in repo.list_posts(account_id=active.account_id) if p.post_id == post_id), None)
    if pkg is None:
        return toast(Response(status_code=200), "找不到這篇貼文", "err")
    try:
        plan = get_uploader_adapter("manual_export", request.app.state.settings).publish_carousel(pkg, dry_run=False)
    except AutotokSystemError as exc:
        return toast(Response(status_code=200), f"匯出失敗：{exc}", "err")
    return toast(Response(status_code=200), f"已匯出到 {plan.endpoint_or_target}")
