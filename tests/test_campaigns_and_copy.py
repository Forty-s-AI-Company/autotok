"""主題活動（主題＋持續時間）與文案手法庫（爆款文案研究＋本帳號成效）。不呼叫真實的 Codex 或網路。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import scheduler as sched
from app.campaigns import (
    active_campaign,
    add_campaign,
    campaign_brief,
    list_campaigns,
    record_campaign_post,
    stop_campaign,
)
from app.config import AppSettings
from app.copywriting import (
    CopyPlaybook,
    HashtagEntry,
    HookPattern,
    copy_guide,
    load_playbook,
    own_performance,
    parse_playbook,
    refresh_if_due,
    run_copy_research,
)
from app.editorial import EditorialRequest, TopicBrief, build_prompt
from app.markets import MarketProfile
from app.models import CarouselPostPackage, ContentSlot, PostPerformanceObservation, PostStatus
from app.state import PostStateRepository
from app.web.main import create_app

ACC = "carry-vietnam-tw"
NOON, EVENING = ContentSlot.NOON_1130, ContentSlot.EVENING_1800


@pytest.fixture
def repo(tmp_path: Path) -> PostStateRepository:
    return PostStateRepository(tmp_path / "t.db")


# --- 主題活動 -------------------------------------------------------------


def test_campaign_duration_covers_exactly_the_chosen_days(repo: PostStateRepository) -> None:
    start = date(2026, 12, 6)
    week = add_campaign(repo, ACC, theme="農曆新年", slots=[NOON], duration="7", start=start)
    forever = add_campaign(repo, ACC, theme="省錢妙招", slots=[EVENING], duration="forever", start=start)
    assert week.end_date == "2026-12-12" and forever.end_date is None
    assert week.covers(NOON, start) and week.covers(NOON, start + timedelta(days=6))
    assert not week.covers(NOON, start + timedelta(days=7)) and not week.covers(NOON, start - timedelta(days=1))
    assert not week.covers(EVENING, start)  # 沒選的時段不受影響
    assert forever.covers(EVENING, start + timedelta(days=3650))
    assert week.status(start + timedelta(days=8)) == "已結束" and week.status(start - timedelta(days=1)) == "未開始"


def test_newest_campaign_wins_and_stop_ends_it(repo: PostStateRepository) -> None:
    d = date(2026, 12, 6)
    add_campaign(repo, ACC, theme="舊活動", slots=[NOON], duration="30", start=d)
    newer = add_campaign(repo, ACC, theme="新活動", slots=[NOON], duration="7", start=d)
    assert active_campaign(repo, ACC, NOON, d).theme == "新活動"  # type: ignore[union-attr]
    stop_campaign(repo, ACC, newer.campaign_id)
    assert active_campaign(repo, ACC, NOON, d).theme == "舊活動"  # type: ignore[union-attr]
    with pytest.raises(ValueError):
        add_campaign(repo, ACC, theme="x", slots=[NOON], duration="3", start=d)


def test_campaign_brief_avoids_subtopics_already_done(repo: PostStateRepository) -> None:
    c = add_campaign(repo, ACC, theme="在台灣過年", slots=[NOON], duration="7", start=date(2026, 12, 6), details="返鄉機票\n年假規定")
    record_campaign_post(repo, ACC, c.campaign_id, "post-1", "買返鄉機票的 3 個時機")
    c = list_campaigns(repo, ACC)[0]
    brief = campaign_brief(c, date(2026, 12, 7))
    assert brief.title == "在台灣過年" and not brief.points  # 方向放在切角，不讓每篇照同一組重點寫
    assert "第 2 篇" in brief.angle and "活動第 2 天" in brief.angle
    assert "買返鄉機票的 3 個時機" in brief.angle and "年假規定" in brief.angle


def test_scheduler_produces_from_the_campaign_and_records_it(repo: PostStateRepository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    add_campaign(repo, ACC, theme="在台灣過年", slots=[NOON], duration="7", start=date(2026, 12, 6))
    seen: list[TopicBrief] = []

    def fake_produce(repo_, cfg, root, *, account_id, date_str, slot, engine, count, brief, **kw):  # noqa: ANN001, ANN202
        seen.append(brief)
        return CarouselPostPackage.model_construct(post_id=f"post-{date_str}-{slot.value[:5]}", slides=[None] * 6, zh_tw_title="年假怎麼請", status=PostStatus.READY)

    monkeypatch.setattr(sched, "produce_post", fake_produce)
    monkeypatch.setattr(sched, "pick_idea", lambda *a, **k: pytest.fail("活動期間不該走一般選題"))
    summary = sched._default_produce(repo, AppSettings(SQLITE_DB_PATH=tmp_path / "t.db"), tmp_path, ACC, "2026-12-07", NOON)
    assert "主題活動「在台灣過年」" in summary and seen[0].title == "在台灣過年"
    c = list_campaigns(repo, ACC)[0]
    assert c.used_titles == ["年假怎麼請"] and len(c.post_ids) == 1


def test_plan_labels_campaign_slots(repo: PostStateRepository, tmp_path: Path) -> None:
    market = repo.get_market_profile(ACC)
    market.auto_enabled = True
    repo.save_market_profile(ACC, market)
    now = datetime(2026, 12, 6, 1, 0, tzinfo=UTC)  # 台北 09:00
    add_campaign(repo, ACC, theme="在台灣過年", slots=[EVENING], duration="7", start=date(2026, 12, 6))
    actions = sched.plan(repo, AppSettings(SQLITE_DB_PATH=tmp_path / "t.db", NOTION_TOKEN=""), now)
    texts = [a.text for a in actions if a.kind == "produce"]
    assert any("主題活動「在台灣過年」" in t and market.time_for(EVENING) in t for t in texts)
    assert any(market.track_name(NOON) in t for t in texts)


# --- 文案手法庫 -----------------------------------------------------------

SAMPLE = {
    "hooks": [{"pattern": "數字清單＋好處", "example": "3 cách tiết kiệm", "why": "好收藏"}, {"pattern": "提問痛點", "example": "Mới sang Đài?"}],
    "caption_structures": ["第一句重複封面鉤子，接三點重點"],
    "ctas": ["請收藏起來下次用"],
    "avoid": ["保證收入"],
    "hashtags": [{"tag": "nguoivietodailoan", "kind": "community"}, {"tag": "#taiwan", "kind": "broad"}, {"tag": "#Taiwan", "kind": "broad"}, {"tag": "bad tag", "kind": "niche"}],
    "sources": ["https://www.tiktok.com/@x/photo/1", "not a url"],
    "changes": ["新增提問型鉤子"],
}


def test_parse_playbook_normalises_and_versions() -> None:
    now = datetime(2026, 12, 6, tzinfo=UTC)
    pb = parse_playbook("說明文字 " + json.dumps(SAMPLE, ensure_ascii=False), CopyPlaybook(version=3), now)
    assert pb.version == 4 and pb.updated_at == now.isoformat()
    assert [h.tag for h in pb.hashtags] == ["#nguoivietodailoan", "#taiwan", "#badtag"]  # 補 #、去空白、不分大小寫去重
    assert pb.sources == ["https://www.tiktok.com/@x/photo/1"]
    with pytest.raises(ValueError):
        parse_playbook(json.dumps({"hooks": [], "hashtags": []}), CopyPlaybook(), now)


def test_copy_research_saves_new_version_and_keeps_the_previous(repo: PostStateRepository, tmp_path: Path) -> None:
    prompts: list[str] = []

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        return json.dumps(SAMPLE, ensure_ascii=False)

    cfg = AppSettings(SQLITE_DB_PATH=tmp_path / "t.db")
    market = MarketProfile(template_id="vi-tw", audience="在台越南人")
    msg = run_copy_research(repo, cfg, ACC, market, ask=ask)
    assert "第 1 版" in msg and load_playbook(repo, ACC).version == 1
    run_copy_research(repo, cfg, ACC, market, ask=ask)
    assert load_playbook(repo, ACC).version == 2
    assert "數字清單＋好處" in prompts[1]  # 第二次研究會帶上目前的手法庫，在它的基礎上更新
    assert "不可逐字抄" in prompts[0]
    assert repo.get_app_setting(f"copy_playbook_prev:{ACC}")  # 上一版留著可還原


def test_refresh_only_when_a_week_old_and_never_breaks_research(repo: PostStateRepository, tmp_path: Path) -> None:
    cfg = AppSettings(SQLITE_DB_PATH=tmp_path / "t.db")
    market = MarketProfile()
    now = datetime(2026, 12, 6, tzinfo=UTC)
    calls = []
    ok = lambda p: calls.append(p) or json.dumps(SAMPLE)  # noqa: E731
    assert "第 1 版" in refresh_if_due(repo, cfg, ACC, market, ask=ok, now=now)
    assert refresh_if_due(repo, cfg, ACC, market, ask=ok, now=now + timedelta(days=3)) == ""
    assert len(calls) == 1

    def broken(p: str) -> str:
        raise RuntimeError("網路斷線")

    assert "沒成功" in refresh_if_due(repo, cfg, ACC, market, ask=broken, now=now + timedelta(days=8))
    assert load_playbook(repo, ACC).version == 1


def _pkg(pid: str, tags: list[str], title: str) -> CarouselPostPackage:
    return CarouselPostPackage.model_construct(post_id=pid, status=PostStatus.PUBLISHED, is_mock=False, hashtags=tags, vi_title=title)


def test_own_hashtag_performance_and_guide() -> None:
    posts = [_pkg("a", ["#good", "#x"], "A"), _pkg("b", ["#good", "#y"], "B"), _pkg("c", ["#weak", "#x"], "C"), _pkg("d", ["#weak", "#y"], "D")]
    views = {"a": 3000, "b": 2500, "c": 300, "d": 400}
    obs = [
        PostPerformanceObservation(observation_id=f"o{k}", post_id=k, observed_at="2026-12-01T00:00:00+00:00", window_hours=72, views=v, is_mock=False)
        for k, v in views.items()
    ]
    perf = own_performance(posts, obs)
    lift = {s.tag: s.lift for s in perf.tags}
    assert lift["#good"] > 1.5 > 1 > 0.5 > lift["#weak"]
    assert perf.top_titles[0] == ("A", 3000)
    pb = CopyPlaybook(version=2, hooks=[HookPattern(pattern="數字清單"), HookPattern(pattern="提問痛點"), HookPattern(pattern="反差")], hashtags=[HashtagEntry(tag="#taiwan", kind="broad")])
    g1, g2 = copy_guide(pb, perf, seed="2026-12-06|n"), copy_guide(pb, perf, seed="2026-12-06|n")
    assert g1 == g2 and "第 2 版" in g1 and "#good" in g1 and "少用" in g1 and "#taiwan（broad）" in g1
    picks = {copy_guide(pb, perf, seed=f"2026-12-{d:02d}|n").split("這篇封面優先試這種鉤子：")[1].split("\n")[0] for d in range(1, 20)}
    assert len(picks) > 1  # 不同天輪流試不同鉤子


def test_editorial_prompt_includes_the_guide() -> None:
    req = EditorialRequest(topic=TopicBrief(title="題目"), market=MarketProfile(), track_name="生活", copy_guide="文案手法庫（第 9 版")
    assert "文案手法庫（第 9 版" in build_prompt(req)
    assert "文案手法庫" not in build_prompt(EditorialRequest(topic=TopicBrief(title="題目"), market=MarketProfile(), track_name="生活"))


# --- 研究頁 ---------------------------------------------------------------


def test_research_page_creates_and_stops_campaigns(tmp_path: Path) -> None:
    cfg = AppSettings(SQLITE_DB_PATH=tmp_path / "t.db", NOTION_TOKEN="")
    app = create_app(tmp_path, cfg, allowed_hosts={"testserver"})
    client = TestClient(app)
    client.headers.update({"X-AutoTok-Token": app.state.csrf_token})
    page = client.get("/research")
    assert "主題活動" in page.text and "文案手法庫" in page.text
    form = {"theme": "在台灣過年", "details": "", "duration": "30", "start": "2026-12-06", f"slot_{NOON.value}": "on"}
    assert client.post("/research/campaigns", data=form).status_code == 200
    c = list_campaigns(app.state.repo, ACC)[0]
    assert c.end_date == "2027-01-04" and c.slots == [NOON.value]
    assert "在台灣過年" in client.get("/research").text
    client.post("/research/campaigns/stop", data={"campaign_id": c.campaign_id})
    assert list_campaigns(app.state.repo, ACC)[0].stopped
    bad = client.post("/research/campaigns", data={"theme": "x", "duration": "7", "start": "2026-12-06"})
    assert "至少要選一個時段" in bad.headers.get("HX-Trigger", "") or bad.status_code == 200
