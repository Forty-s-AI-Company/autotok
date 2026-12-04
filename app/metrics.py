"""自動抓成效：每天用 TikTok 官方 API（video.list、user.info.stats）讀自己帳號的公開貼文數據。

- 把 TikTok 上的貼文對回系統裡的貼文（比對標題、說明開頭；照片輪播的標題就是我們送出的 vi_title）。
- 發文滿 24 小時、3 天、7 天各記一筆觀看、讚、留言、分享（收藏數 API 不提供，保留空白）；
  這些就是發文時段演算法與文案手法庫用的「本帳號成效」，不用再手動記錄。
- 收件匣草稿在 TikTok 上已經公開 → 自動改成「已發布」並刪除暫存圖片，不用再手動按「標記為已發布」。
- 帳號粉絲、總讚數等存一份最新快照（`tiktok_stats:<account_id>`）。
"""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime

from app import credentials
from app.config import AppSettings
from app.integrations.tiktok import TikTokClient, TikTokTokens
from app.models import AnalyticsSourceTier, CarouselPostPackage, PostPerformanceObservation, PostStatus
from app.state import PostStateRepository

WINDOWS = (24, 72, 168)
TRACK_STATUSES = (PostStatus.PUBLISHED, PostStatus.SENT_TO_INBOX)


def _norm(text: str) -> str:
    t = re.sub(r"#\S+", " ", str(text or "").lower())
    t = re.sub(r"[^\w]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def match_videos(posts: list[CarouselPostPackage], videos: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    """post_id → TikTok 影片資料。一支影片只配一篇；先比標題，再比說明開頭。"""
    used: set[str] = set()
    out: dict[str, dict[str, object]] = {}
    texts = {str(v.get("id")): (_norm(str(v.get("title", ""))), _norm(str(v.get("video_description", "")))) for v in videos}
    by_id = {str(v.get("id")): v for v in videos}
    for p in posts:
        title, caption = _norm(p.vi_title)[:40], _norm(p.vi_caption)[:50]
        for vid, (vt, vd) in texts.items():
            if vid in used:
                continue
            if (len(title) >= 12 and (title in vt or title in vd)) or (len(caption) >= 20 and caption in vd):
                out[p.post_id] = by_id[vid]
                used.add(vid)
                break
    return out


def _tokens(repo: PostStateRepository, client: TikTokClient, account_id: str) -> TikTokTokens | None:
    binding = repo.get_tiktok_binding(account_id)
    ref = str(binding["token_ref"]) if binding and binding.get("token_ref") else f"tiktok:{account_id}"
    raw = credentials.get_secret(ref)
    tokens = TikTokTokens.loads(raw) if raw else None
    if tokens and tokens.expires_at - time.time() < 300 and tokens.refresh_token:
        tokens = client.refresh(tokens.refresh_token)
        credentials.set_secret(f"tiktok:{account_id}", tokens.dumps())
    return tokens


def sync_metrics(
    repo: PostStateRepository,
    settings: AppSettings,
    account_id: str,
    *,
    client: TikTokClient | None = None,
    now: datetime | None = None,
    mark_published=None,  # noqa: ANN001  測試可替換；預設用 publisher.mark_inbox_post_published
) -> str:
    now = now or datetime.now(UTC)
    client = client or TikTokClient(settings)
    tokens = _tokens(repo, client, account_id)
    if tokens is None:
        return "沒有 TikTok 授權，略過抓成效"
    videos = client.list_videos(tokens.access_token)
    try:
        stats = client.user_stats(tokens.access_token)
        repo.set_app_setting(f"tiktok_stats:{account_id}", json.dumps({**stats, "at": now.isoformat()}, ensure_ascii=False))
    except Exception:  # noqa: BLE001 帳號統計抓不到不影響貼文成效
        stats = {}

    posts = [p for p in repo.list_posts(account_id=account_id) if p.status in TRACK_STATUSES and not p.is_mock]
    matched = match_videos(posts, videos)
    have = {(o.post_id, o.window_hours) for o in repo.list_post_observations(include_mock=False)}
    recorded = auto_published = 0
    by_id = {p.post_id: p for p in posts}
    for post_id, v in matched.items():
        post = by_id[post_id]
        if post.status == PostStatus.SENT_TO_INBOX:
            if mark_published is None:
                from app.publisher import mark_inbox_post_published as mark_published  # noqa: N811
            try:
                mark_published(repo, settings, post_id)
                auto_published += 1
            except Exception:  # noqa: BLE001
                pass
        created = v.get("create_time")
        if not isinstance(created, int | float):
            continue
        age_h = (now.timestamp() - float(created)) / 3600
        for w in WINDOWS:
            if age_h < w or (post_id, w) in have:
                continue
            repo.upsert_post_observation(
                PostPerformanceObservation(
                    observation_id=f"tt-{post_id}-{w}",
                    post_id=post_id,
                    slot=post.slot,
                    observed_at=now.isoformat(),
                    window_hours=w,
                    source_tier=AnalyticsSourceTier.CREATOR_BACKEND_VERIFIED,
                    views=_count(v.get("view_count")),
                    likes=_count(v.get("like_count")),
                    comments=_count(v.get("comment_count")),
                    shares=_count(v.get("share_count")),
                    saves=None,  # API 不提供收藏數
                    is_mock=False,
                )
            )
            recorded += 1
    parts = [f"TikTok 上 {len(videos)} 篇公開貼文，對到 {len(matched)} 篇，新記錄 {recorded} 筆成效"]
    if auto_published:
        parts.append(f"{auto_published} 篇收件匣草稿已在 TikTok 公開，自動標記為已發布")
    if stats.get("follower_count") is not None:
        parts.append(f"粉絲 {stats['follower_count']}")
    return "，".join(parts)


def _count(v: object) -> int | None:
    return int(v) if isinstance(v, int | float) and v >= 0 else None


def latest_stats(repo: PostStateRepository, account_id: str) -> dict[str, object]:
    try:
        return json.loads(repo.get_app_setting(f"tiktok_stats:{account_id}", "") or "{}")
    except ValueError:
        return {}
