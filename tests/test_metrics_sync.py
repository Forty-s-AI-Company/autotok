"""自動抓成效：TikTok 貼文對回系統貼文、依發文時間記 24h／3 天／7 天、收件匣草稿公開後自動標記已發布。不連真實 TikTok。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import metrics
from app.config import AppSettings
from app.integrations.tiktok import TikTokTokens
from app.models import CarouselPostPackage, ContentSlot, PostStatus
from app.state import PostStateRepository

NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)


class FakeClient:
    def __init__(self, videos: list[dict]) -> None:
        self.videos = videos

    def list_videos(self, token: str) -> list[dict]:
        return self.videos

    def user_stats(self, token: str) -> dict:
        return {"follower_count": 321, "likes_count": 4000}

    def refresh(self, rt: str) -> TikTokTokens:  # pragma: no cover
        raise AssertionError


def _post(pid: str, title: str, caption: str, status: PostStatus) -> CarouselPostPackage:
    return CarouselPostPackage.model_construct(
        post_id=pid, account_id="carry-vietnam-tw", vi_title=title, vi_caption=caption, status=status, is_mock=False,
        slot=ContentSlot.NOON_1130, hashtags=["#a", "#b", "#c", "#d", "#e"],
    )  # fmt: skip


def test_match_by_title_or_caption_one_video_each() -> None:
    posts = [
        _post("p1", "Thèm đồ Việt ở Đài Loan?", "Tìm quanh ga trước", PostStatus.PUBLISHED),
        _post("p2", "Khác", "Ngày đầu tiên đi làm ở Đài Loan, điều mình lo nhất", PostStatus.PUBLISHED),
        _post("p3", "Không có trên TikTok", "không có", PostStatus.PUBLISHED),
    ]
    videos = [
        {"id": "v1", "title": "Thèm đồ Việt ở Đài Loan? 🇻🇳", "video_description": "..."},
        {"id": "v2", "title": "", "video_description": "Ngày đầu tiên đi làm ở Đài Loan, điều mình lo nhất lại không phải tiếng Trung #taiwan"},
    ]
    m = metrics.match_videos(posts, videos)
    assert m["p1"]["id"] == "v1" and m["p2"]["id"] == "v2" and "p3" not in m


def test_sync_records_windows_once_and_auto_marks_inbox_posts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = PostStateRepository(tmp_path / "t.db")
    posts = [_post("p1", "Thèm đồ Việt ở Đài Loan?", "x" * 30, PostStatus.PUBLISHED), _post("p2", "Bữa cơm Tết cho một người", "y" * 30, PostStatus.SENT_TO_INBOX)]
    monkeypatch.setattr(repo, "list_posts", lambda account_id=None: posts)
    monkeypatch.setattr(metrics, "_tokens", lambda repo, client, aid: TikTokTokens("act", "", 9e12))
    videos = [
        {"id": "v1", "title": "Thèm đồ Việt ở Đài Loan?", "create_time": int((NOW - timedelta(days=4)).timestamp()), "view_count": 900, "like_count": 30, "comment_count": 2, "share_count": 1},
        {"id": "v2", "title": "Bữa cơm Tết cho một người", "create_time": int((NOW - timedelta(hours=5)).timestamp()), "view_count": 50},
    ]
    marked: list[str] = []
    cfg = AppSettings(SQLITE_DB_PATH=tmp_path / "t.db")
    msg = metrics.sync_metrics(repo, cfg, "carry-vietnam-tw", client=FakeClient(videos), now=NOW, mark_published=lambda r, s, pid: marked.append(pid))  # type: ignore[arg-type]
    obs = {(o.post_id, o.window_hours): o for o in repo.list_post_observations()}
    assert set(obs) == {("p1", 24), ("p1", 72)}  # 4 天的貼文記 24h 與 3 天；5 小時的還不記
    assert obs[("p1", 72)].views == 900 and obs[("p1", 72)].saves is None
    assert marked == ["p2"] and "自動標記為已發布" in msg and "粉絲 321" in msg
    assert metrics.latest_stats(repo, "carry-vietnam-tw")["follower_count"] == 321
    metrics.sync_metrics(repo, cfg, "carry-vietnam-tw", client=FakeClient(videos), now=NOW + timedelta(hours=1), mark_published=lambda *a: None)  # type: ignore[arg-type]
    assert len(repo.list_post_observations()) == 2  # 同一個時間點不重複記


def test_no_token_is_not_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metrics, "_tokens", lambda *a: None)
    repo = PostStateRepository(tmp_path / "t.db")
    assert "沒有 TikTok 授權" in metrics.sync_metrics(repo, AppSettings(SQLITE_DB_PATH=tmp_path / "t.db"), "carry-vietnam-tw", client=FakeClient([]))  # type: ignore[arg-type]
