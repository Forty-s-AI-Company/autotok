"""2026-12 優化：審稿關卡、每日篇數設定。"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import AppSettings
from app.editorial import EditorialDraft
from app.errors import AutotokSystemError
from app.markets import MarketProfile
from app.models import ContentSlot, PostStatus
from app.pipeline import approve_post, make_post_id, needs_review
from app.production import produce_carousel_with_qa_retry
from app.state import PostStateRepository
from app.web.main import create_app


def _draft(flags: list[str]) -> EditorialDraft:
    return EditorialDraft.model_construct(risk_flags=flags)


@pytest.mark.parametrize(
    ("mode", "flags", "expected"),
    [("off", ["簽證"], False), ("risky", [], False), ("risky", ["簽證資訊要再確認"], True), ("all", [], True)],
)
def test_needs_review_follows_account_setting(mode: str, flags: list[str], expected: bool) -> None:
    market = MarketProfile(review_mode=mode)  # type: ignore[arg-type]
    assert needs_review(market, _draft(flags)) is expected


def test_needs_review_without_draft_only_in_all_mode() -> None:
    assert needs_review(MarketProfile(review_mode="risky"), None) is False
    assert needs_review(MarketProfile(review_mode="all"), None) is True


def _post(tmp_path: Path, repo: PostStateRepository, status: PostStatus) -> str:
    slot = ContentSlot.NOON_1130
    pkg, _, _ = produce_carousel_with_qa_retry(
        slot=slot, post_id=make_post_id("carry-vietnam-tw", "2026-10-20", slot), scheduled_date_str="2026-10-20",
        output_base_dir=tmp_path / "artifacts" / "d", account_id="carry-vietnam-tw",
    )  # fmt: skip
    pkg.is_mock = False
    pkg.status = status
    repo.upsert_post(pkg)
    return pkg.post_id


def test_approve_moves_review_to_ready_only(tmp_path: Path) -> None:
    repo = PostStateRepository(tmp_path / "t.db")
    pid = _post(tmp_path, repo, PostStatus.READY_TO_REVIEW)
    approve_post(repo, pid)
    assert repo.get_post_status(pid) == PostStatus.READY
    with pytest.raises(AutotokSystemError):
        approve_post(repo, pid)  # 已經是可發布，不能再核准


def test_library_approve_button_and_route(tmp_path: Path) -> None:
    cfg = AppSettings(SQLITE_DB_PATH=tmp_path / "t.db", NOTION_TOKEN="")
    app = create_app(tmp_path, cfg, allowed_hosts={"testserver"})
    repo = app.state.repo
    pid = _post(tmp_path, repo, PostStatus.READY_TO_REVIEW)
    client = TestClient(app)
    client.headers.update({"X-AutoTok-Token": app.state.csrf_token})
    page = client.get("/library")
    assert "/library/approve" in page.text
    r = client.post("/library/approve", data={"post_id": pid})
    assert r.status_code == 200 and repo.get_post_status(pid) == PostStatus.READY


def test_schedule_save_sets_slots_and_review_mode(tmp_path: Path) -> None:
    cfg = AppSettings(SQLITE_DB_PATH=tmp_path / "t.db", NOTION_TOKEN="")
    app = create_app(tmp_path, cfg, allowed_hosts={"testserver"})
    client = TestClient(app)
    client.headers.update({"X-AutoTok-Token": app.state.csrf_token})
    form = {"account_id": "carry-vietnam-tw", "slots_present": "1", "review_mode": "all"}
    form[f"slot_{ContentSlot.MORNING_0700.value}"] = "on"
    form[f"slot_{ContentSlot.EVENING_1800.value}"] = "on"
    client.post("/schedule/save", data=form)
    m = app.state.repo.get_market_profile("carry-vietnam-tw")
    assert m.active_slots == [ContentSlot.MORNING_0700.value, ContentSlot.EVENING_1800.value] and m.review_mode == "all"
    # 全部取消要拒絕，設定不變
    client.post("/schedule/save", data={"account_id": "carry-vietnam-tw", "slots_present": "1"})
    assert app.state.repo.get_market_profile("carry-vietnam-tw").active_slots == m.active_slots


# ---------- Vercel Blob 圖片託管 ----------

import httpx  # noqa: E402

from app.config import redact_sensitive  # noqa: E402
from app.publisher import VercelBlobImageHost, image_host_from_settings  # noqa: E402


class FakeBlob:
    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.deleted: list[str] = []

    def put_blob(self, pathname, body, *, access, content_type=None, allow_overwrite=False):  # noqa: ANN001, ANN201
        assert access == "public" and allow_overwrite
        self.store[pathname] = body
        return object()

    def query_blobs(self, *, prefix=None):  # noqa: ANN001, ANN201
        return [type("B", (), {"url": f"https://store.public.blob.vercel-storage.com/{k}"})() for k in self.store if k.startswith(prefix or "")]

    def delete_blob(self, urls):  # noqa: ANN001, ANN201
        self.deleted.extend(urls)


def test_blob_host_uploads_returns_verified_domain_urls_and_cleans_up(tmp_path: Path) -> None:
    fake = FakeBlob()
    files = []
    for i in (1, 2):
        f = tmp_path / f"slide_0{i}.jpg"
        f.write_bytes(b"jpg" * i)
        files.append(f)

    def site(req: httpx.Request) -> httpx.Response:  # 網站的 /blob 代理
        key = "media/" + req.url.path.split("/blob/", 1)[1]
        return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=fake.store[key])

    host = VercelBlobImageHost("https://studio.example.com/blob", api=fake, transport=httpx.MockTransport(site), sleep=lambda s: None)
    urls = host.upload("post-1", files)
    assert urls == ["https://studio.example.com/blob/post-1/slide_01.jpg", "https://studio.example.com/blob/post-1/slide_02.jpg"]
    assert set(fake.store) == {"media/post-1/slide_01.jpg", "media/post-1/slide_02.jpg"}
    host.cleanup("post-1")
    assert len(fake.deleted) == 2


def test_blob_host_selected_by_settings_and_token_redacted(tmp_path: Path) -> None:
    cfg = AppSettings(
        SQLITE_DB_PATH=tmp_path / "t.db", IMAGE_HOST_BLOB=True, TIKTOK_VERIFIED_IMAGE_URL_PREFIX="https://studio.example.com/blob",
        BLOB_READ_WRITE_TOKEN="vercel_blob_rw_abc123_XYZ",
    )  # fmt: skip
    assert isinstance(image_host_from_settings(cfg), VercelBlobImageHost)
    assert "abc123" not in redact_sensitive("token vercel_blob_rw_abc123_XYZ failed")


# ---------- 照片＋程式排字（TEXT_RENDER_MODE=overlay）與封面候選 ----------

import random  # noqa: E402

from PIL import Image  # noqa: E402

from app.editorial import CoverOption, DraftSlide  # noqa: E402
from app.errors import MediaValidationError  # noqa: E402
from app.models import TikTokAccountProfile  # noqa: E402,F401
from app.pipeline import apply_cover_option  # noqa: E402


class FakeCodex:
    """寫出隨機雜訊照片當背景；plain 指定的頁第一次會給純色圖（模擬單調照片）。"""

    SLIDE_SCENE_BRIEFS = {s: ["scene"] * 6 for s in ContentSlot}

    def __init__(self, plain: set[int] | None = None) -> None:
        self.calls: list[list[int]] = []
        self.plain = set(plain or ())

    def generate_backgrounds_via_codex(self, *, briefs, raw_png_dir, indices, scene_style=None):  # noqa: ANN001, ANN201
        self.calls.append(list(indices))
        for i in indices:
            if i in self.plain:
                self.plain.discard(i)
                Image.new("RGB", (900, 1200), (120, 120, 120)).save(raw_png_dir / f"bg_{i:02d}.png")
                continue
            rnd = random.Random(i * 7919 + len(self.calls))
            im = Image.frombytes("RGB", (90, 120), bytes(rnd.randrange(256) for _ in range(90 * 120 * 3)))
            im.resize((900, 1200), Image.Resampling.NEAREST).save(raw_png_dir / f"bg_{i:02d}.png")


def _overlay_draft() -> EditorialDraft:
    slides = [
        DraftSlide(title=f"Tiêu đề trang {i} về cuộc sống ở Đài Loan", body=f"Nội dung chi tiết số {i}, ngắn gọn và cụ thể.", zh_tw=f"第{i}頁標題：第{i}頁的說明文字", scene_prompt=f"scene {i}")
        for i in range(1, 5)
    ]
    return EditorialDraft(
        title="5 điều cần biết", zh_tw_title="五件事", caption="Nội dung bài viết", zh_tw_caption="貼文內容",
        hashtags=["#a", "#b", "#c", "#d", "#e"], slides=slides,
        cover_options=[CoverOption(title="Bạn đã biết điều này chưa?", zh_tw="你知道這件事嗎？")],
    )  # fmt: skip


def _produce_overlay(tmp_path: Path, codex: FakeCodex):  # noqa: ANN202
    return produce_carousel_with_qa_retry(
        slot=ContentSlot.NOON_1130, post_id="post-2026-12-05-1130", scheduled_date_str="2026-12-05",
        output_base_dir=tmp_path / "artifacts" / "d", account_id="carry-vietnam-tw", account_handle="@carry.vietnam.tw",
        use_codex_cli=True, codex_generator=codex, draft=_overlay_draft(), market=MarketProfile(), brand_label="Carry",
        text_mode="overlay",
    )  # fmt: skip


def test_overlay_mode_generates_one_text_free_photo_per_slide(tmp_path: Path) -> None:
    codex = FakeCodex()
    pkg, report, zh_dir = _produce_overlay(tmp_path, codex)
    assert pkg.status == PostStatus.READY and report.passed and not pkg.is_mock
    assert codex.calls == [[1, 2, 3, 4]]  # 一頁一張照片，兩種語言共用
    for d in (pkg.media_dir, zh_dir):
        assert sorted(f.name for f in d.glob("slide_*.jpg")) == [f"slide_0{i}.jpg" for i in range(1, 5)]
        with Image.open(d / "slide_01.jpg") as im:
            assert im.size == (1080, 1350)


def test_overlay_mode_redraws_only_the_plain_photo(tmp_path: Path) -> None:
    codex = FakeCodex(plain={2})
    pkg, _, _ = _produce_overlay(tmp_path, codex)
    assert pkg.status == PostStatus.READY and codex.calls == [[1, 2, 3, 4], [2]]


def test_overlay_mode_text_problems_fail_without_redrawing(tmp_path: Path) -> None:
    codex = FakeCodex()
    draft = _overlay_draft()
    draft.slides[1].title = draft.slides[0].title
    draft.slides[1].body = draft.slides[0].body
    with pytest.raises(MediaValidationError):
        produce_carousel_with_qa_retry(
            slot=ContentSlot.NOON_1130, post_id="post-x", scheduled_date_str="2026-12-05", output_base_dir=tmp_path / "a",
            use_codex_cli=True, codex_generator=codex, draft=draft, market=MarketProfile(), text_mode="overlay",
        )  # fmt: skip
    assert codex.calls == [[1, 2, 3, 4]]  # 文案重複不會白燒生圖額度


def test_cover_option_swaps_title_and_rerenders_only_the_cover(tmp_path: Path) -> None:
    repo = PostStateRepository(tmp_path / "t.db")
    pkg, _, _ = _produce_overlay(tmp_path, FakeCodex())
    pkg.status = PostStatus.READY_TO_REVIEW
    (pkg.media_dir.parent / "draft.json").write_text(_overlay_draft().model_dump_json(), encoding="utf-8")
    repo.upsert_post(pkg)
    before = [s.sha256 for s in pkg.slides]
    msg = apply_cover_option(repo, pkg, 0)
    after = next(p for p in repo.list_posts() if p.post_id == pkg.post_id)
    assert "你知道這件事嗎" in msg and after.slides[0].vi_text.startswith("Bạn đã biết")
    assert after.slides[0].sha256 != before[0] and [s.sha256 for s in after.slides[1:]] == before[1:]
    draft = EditorialDraft.model_validate_json((pkg.media_dir.parent / "draft.json").read_text(encoding="utf-8"))
    assert draft.cover_options[0].zh_tw == "第1頁標題"  # 原本的標題留在候選裡，可以換回來
    after.status = PostStatus.SENT_TO_INBOX
    with pytest.raises(AutotokSystemError):
        apply_cover_option(repo, after, 0)


# ---------- 手動記錄成效 ----------


def test_manual_observation_is_saved_and_shown_on_analytics(tmp_path: Path) -> None:
    cfg = AppSettings(SQLITE_DB_PATH=tmp_path / "t.db", NOTION_TOKEN="")
    app = create_app(tmp_path, cfg, allowed_hosts={"testserver"})
    repo = app.state.repo
    pid = _post(tmp_path, repo, PostStatus.PUBLISHED)
    client = TestClient(app)
    client.headers.update({"X-AutoTok-Token": app.state.csrf_token})
    assert "/library/observe" in client.get("/library").text
    client.post("/library/observe", data={"post_id": pid, "window_hours": "72", "views": "1.2k", "likes": "85", "saves": ""})
    obs = repo.list_post_observations(include_mock=False)
    assert len(obs) == 1 and obs[0].views == 1200 and obs[0].likes == 85 and obs[0].saves is None and obs[0].window_hours == 72
    client.post("/library/observe", data={"post_id": pid, "window_hours": "72", "views": "1500"})  # 同一時間點再存是覆蓋
    assert [o.views for o in repo.list_post_observations(include_mock=False)] == [1500]
    page = client.get("/analytics").text
    assert "1,500" in page
    bad = client.post("/library/observe", data={"post_id": pid, "window_hours": "72", "views": "abc"})
    assert "err" in bad.headers.get("HX-Trigger", "") and [o.views for o in repo.list_post_observations(include_mock=False)] == [1500]


# ---------- 題目來源：手動題目點子、舊題目換切角重做 ----------

from datetime import UTC, datetime, timedelta  # noqa: E402

from app.models import TopicCandidateStatus  # noqa: E402
from app.pipeline import add_topic_ideas, mark_topic_reused, mark_topic_used, pending_ideas, pick_idea, pick_reuse_topic  # noqa: E402


def test_topic_ideas_are_added_once_and_preferred_by_slot(tmp_path: Path) -> None:
    repo = PostStateRepository(tmp_path / "t.db")
    assert add_topic_ideas(repo, "carry-vietnam-tw", ["在台灣怎麼申請健保卡？", "  ", "在台灣怎麼申請健保卡？"]) == 1
    add_topic_ideas(repo, "carry-vietnam-tw", ["早上的題目"], ContentSlot.MORNING_0700)
    assert len(pending_ideas(repo, "carry-vietnam-tw")) == 2
    pick = pick_idea(repo, "carry-vietnam-tw", ContentSlot.MORNING_0700)
    assert pick is not None and pick.title_zh_tw == "早上的題目"
    mark_topic_used(repo, "carry-vietnam-tw", pick)
    assert [t.title_zh_tw for t in pending_ideas(repo, "carry-vietnam-tw")] == ["在台灣怎麼申請健保卡？"]


def test_reuse_only_topics_used_long_enough_ago(tmp_path: Path) -> None:
    repo = PostStateRepository(tmp_path / "t.db")
    add_topic_ideas(repo, "carry-vietnam-tw", ["舊題目"])
    topic = pick_idea(repo, "carry-vietnam-tw", ContentSlot.NOON_1130)
    assert topic is not None
    mark_topic_used(repo, "carry-vietnam-tw", topic)
    assert pick_reuse_topic(repo, "carry-vietnam-tw") is None  # 剛用過
    topic.created_at = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    topic.status = TopicCandidateStatus.APPROVED
    repo.upsert_topic_opportunity(topic, account_id="carry-vietnam-tw")
    again = pick_reuse_topic(repo, "carry-vietnam-tw")
    assert again is not None and again.topic_id == topic.topic_id
    mark_topic_reused(repo, "carry-vietnam-tw", again)
    assert pick_reuse_topic(repo, "carry-vietnam-tw") is None  # 重做後 30 天內不會再挑到


def test_research_page_adds_ideas(tmp_path: Path) -> None:
    cfg = AppSettings(SQLITE_DB_PATH=tmp_path / "t.db", NOTION_TOKEN="")
    app = create_app(tmp_path, cfg, allowed_hosts={"testserver"})
    client = TestClient(app)
    client.headers.update({"X-AutoTok-Token": app.state.csrf_token})
    assert "/research/ideas" in client.get("/research").text
    client.post("/research/ideas", data={"text": "題目一\n題目二", "slot": ContentSlot.EVENING_1800.value})
    ideas = pending_ideas(app.state.repo, "carry-vietnam-tw")
    assert {t.title_zh_tw for t in ideas} == {"題目一", "題目二"} and all(t.recommended_slot == ContentSlot.EVENING_1800 for t in ideas)


def test_layout_picks_font_by_text_and_wraps_mixed_text() -> None:
    from app.layout import _font, _script_of, wrap_text

    assert _script_of("Carry | Đài Loan × Việt Nam") == "latin" and _script_of("Carry | 台灣") == "cjk"
    lines = wrap_text("在 7-Eleven、全家都能直接加值，最低 100 元。搭捷運、公車、YouBike 都能用。", _font(40, "cjk", bold=False), 806)
    assert all("YouBike"[:3] not in ln[-3:] or "YouBike" in ln for ln in lines)  # 英文字詞不被拆開
    assert "".join(lines).replace(" ", "") == "在7-Eleven、全家都能直接加值，最低100元。搭捷運、公車、YouBike都能用。"


# --- 作廢 -----------------------------------------------------------------


def test_discard_overdue_only_touches_past_unsent_posts(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from app.scheduler import discard_overdue

    repo = PostStateRepository(tmp_path / "t.db")
    old = _post(tmp_path, repo, PostStatus.READY)  # 2026-10-20 11:30
    gone = discard_overdue(repo, "carry-vietnam-tw", datetime(2026, 10, 25, tzinfo=UTC))
    assert gone == [old] and repo.get_post_status(old) == PostStatus.DISCARDED
    assert discard_overdue(repo, "carry-vietnam-tw", datetime(2026, 10, 25, tzinfo=UTC)) == []
    repo.update_status(old, PostStatus.READY)
    assert discard_overdue(repo, "carry-vietnam-tw", datetime(2026, 10, 20, 4, tzinfo=UTC)) == []  # 還沒到發文時間


def test_discard_inbox_draft_cleans_hosted_images_and_frees_slot(tmp_path: Path) -> None:
    from app.publisher import discard_post
    from app.scheduler import _occupied

    class Host:
        cleaned: list[str] = []

        def cleanup(self, post_id: str) -> None:
            self.cleaned.append(post_id)

    repo = PostStateRepository(tmp_path / "t.db")
    pid = _post(tmp_path, repo, PostStatus.SENT_TO_INBOX)
    host = Host()
    msg = discard_post(repo, AppSettings(SQLITE_DB_PATH=tmp_path / "t.db"), pid, image_host=host)  # type: ignore[arg-type]
    assert "TikTok App" in msg and host.cleaned == [pid]
    assert repo.get_post_status(pid) == PostStatus.DISCARDED
    assert pid not in _occupied({p.post_id: p for p in repo.list_posts()}).values()
    with pytest.raises(AutotokSystemError):
        discard_post(repo, AppSettings(SQLITE_DB_PATH=tmp_path / "t.db"), pid, image_host=host)  # type: ignore[arg-type]


def test_library_discard_routes(tmp_path: Path) -> None:
    cfg = AppSettings(SQLITE_DB_PATH=tmp_path / "t.db", NOTION_TOKEN="")
    app = create_app(tmp_path, cfg, allowed_hosts={"testserver"})
    repo = app.state.repo
    pid = _post(tmp_path, repo, PostStatus.READY)
    client = TestClient(app)
    client.headers.update({"X-AutoTok-Token": app.state.csrf_token})
    page = client.get("/library")
    assert "/library/discard" in page.text and "/library/discard-overdue" in page.text
    client.post("/library/discard-overdue")
    assert repo.get_post_status(pid) == PostStatus.DISCARDED
    assert "已作廢" in client.get("/library").text


# --- 發文時段演算法 ---------------------------------------------------------------


def test_suggested_times_are_spread_and_match_topic() -> None:
    from app.timing import MIN_GAP, suggest_slot_times

    market = MarketProfile(template_id="vi-tw")
    advice = suggest_slot_times(market)
    assert len(advice) == 3
    minutes = [int(a.suggested[:2]) * 60 + int(a.suggested[3:]) for a in advice]
    assert all(b - a >= MIN_GAP for a, b in zip(minutes, minutes[1:], strict=False))
    by_slot = {a.slot: int(a.suggested[:2]) for a in advice}
    assert 11 <= by_slot[ContentSlot.NOON_1130] <= 13  # 生活實用 → 午休
    assert by_slot[ContentSlot.MORNING_0700] >= 20  # 家庭與情緒 → 睡前


def test_suggestion_respects_inactive_slots_and_apply() -> None:
    from app.timing import apply_suggestion, suggest_slot_times

    market = MarketProfile(template_id="vi-tw", active_slots=[ContentSlot.NOON_1130.value])
    advice = suggest_slot_times(market)
    assert [a.slot for a in advice] == [ContentSlot.NOON_1130]
    apply_suggestion(market, advice)
    assert market.time_for(ContentSlot.NOON_1130) == advice[0].suggested


def test_real_views_shift_the_score_but_are_shrunk() -> None:
    from app.models import CarouselPostPackage, PostPerformanceObservation
    from app.timing import performance_lift

    def pkg(pid: str, when: str) -> CarouselPostPackage:
        return CarouselPostPackage.model_construct(post_id=pid, status=PostStatus.PUBLISHED, is_mock=False, scheduled_at_taipei=when)

    posts = [pkg("a", "2026-11-01T12:00:00+08:00"), pkg("b", "2026-11-02T21:00:00+08:00"), pkg("c", "2026-11-03T21:00:00+08:00")]
    obs = [
        PostPerformanceObservation(observation_id=f"o{p.post_id}", post_id=p.post_id, observed_at="2026-11-05T00:00:00+00:00", window_hours=72, views=v, is_mock=False)
        for p, v in zip(posts, (100, 400, 1000), strict=True)
    ]
    lift = performance_lift(posts, obs, "Asia/Taipei")
    assert lift[20][0] > 1.0 > lift[12][0]
    assert lift[12][0] >= 0.5  # 一篇就不會把時段打到谷底
    assert performance_lift(posts[:1], obs[:1], "Asia/Taipei") == {}  # 少於 2 篇不算
