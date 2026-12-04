"""製作與同步流程（不依賴 Web），網頁操作台與排程器共用。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from app.config import AppSettings
from app.copywriting import guide_for
from app.editorial import (
    EditorialDraft,
    EditorialProvider,
    EditorialRequest,
    TopicBrief,
    get_editorial_provider,
)
from app.errors import AutotokSystemError, MediaValidationError
from app.fit import FLAG_AD, FLAG_COMPLIANCE, CaseFit
from app.markets import MarketProfile
from app.models import CarouselPostPackage, ContentSlot, PostStatus, TopicCandidateStatus, TopicOpportunity
from app.notion_sync import NotionSyncService
from app.production import ChatGPTCodexCliCarouselGenerator, produce_carousel_with_qa_retry
from app.research_service import CASE_WINDOW_DAYS, refit_account, topic_from_case
from app.state import PostStateRepository

Progress = Callable[[str], None]
MIN_AUTO_FIT = 40.0


def make_post_id(account_id: str, date_str: str, slot: ContentSlot, default_account_id: str = "carry-vietnam-tw") -> str:
    tag = slot.value.split("_")[0].replace(":", "")
    if account_id == default_account_id:
        return f"post-{date_str}-{tag}"
    return f"post-{account_id}-{date_str}-{tag}"


def draft_path(project_root: Path, date_str: str, post_id: str) -> Path:
    return project_root / "artifacts" / "daily_production" / date_str / post_id / "draft.json"


def brief_from_topic(repo: PostStateRepository, topic: TopicOpportunity) -> TopicBrief:
    brief = TopicBrief(title=topic.title_zh_tw, angle=topic.angle)
    cases = {c.case_id: c for c in repo.list_research_cases(days=None)}
    notes = [
        f"- {cases[c].creator}（{cases[c].narrative_category}）：{cases[c].hook_notes[:140]}"
        for c in topic.research_case_ids
        if c in cases
    ]
    brief.source_summary = "\n".join(notes[:5])
    return brief


def produce_post(
    repo: PostStateRepository,
    cfg: AppSettings,
    root: Path,
    *,
    account_id: str,
    date_str: str,
    slot: ContentSlot,
    engine: str,
    count: int | None,
    brief: TopicBrief,
    progress: Progress = lambda msg: None,
    editorial_provider: EditorialProvider | None = None,
) -> CarouselPostPackage:
    """文案 → 生圖 → 品質檢查 → 存貼文。engine：codex / procedural / sample。"""
    account = repo.get_account(account_id)
    if account is None:
        raise AutotokSystemError("找不到帳號")
    market = repo.get_market_profile(account_id)
    post_id = make_post_id(account_id, date_str, slot)
    out_base = root / "artifacts" / "daily_production" / date_str
    draft: EditorialDraft | None = None
    if engine == "sample":
        draft_path(root, date_str, post_id).unlink(missing_ok=True)
    else:
        progress("產生文案")
        provider = editorial_provider or get_editorial_provider(cfg, workdir=root)
        draft = provider.generate(
            EditorialRequest(
                topic=brief,
                market=market,
                track_name=market.track_name(slot),
                account_handle=account.handle,
                brand_label=account.display_name,
                slide_count=count,
                copy_guide=guide_for(repo, account_id, f"{date_str}|{slot.value}"),
            )
        )
        draft_file = draft_path(root, date_str, post_id)
        draft_file.parent.mkdir(parents=True, exist_ok=True)
        draft_file.write_text(draft.model_dump_json(indent=2), encoding="utf-8")
    progress(f"製作 {count or '自動'} 張圖片並檢查品質")
    codex = ChatGPTCodexCliCarouselGenerator(model=cfg.codex_model, sandbox=cfg.codex_image_sandbox) if engine == "codex" else None
    custom = "\n".join([brief.title, *brief.points]) if engine == "sample" and brief.title else ""
    try:
        pkg, _, _ = produce_carousel_with_qa_retry(
            slot=slot,
            post_id=post_id,
            scheduled_date_str=date_str,
            output_base_dir=out_base,
            account_id=account_id,
            account_handle=account.handle,
            custom_content=custom,
            target_slide_count=count,
            use_codex_cli=engine == "codex",
            codex_generator=codex,
            draft=draft,
            market=market if draft else None,
            brand_label=account.display_name if draft else None,
            text_mode=cfg.text_render_mode,
        )
    except MediaValidationError as exc:
        failed = getattr(exc, "package", None)
        if failed is not None:
            repo.upsert_post(failed)
        raise
    except Exception as exc:
        # 舊圖可能已被清掉：貼文不能繼續顯示為可發布
        if repo.get_post_status(post_id) is not None:
            repo.update_status(post_id, PostStatus.FAILED, last_error=f"重新生成失敗：{exc}")
        raise
    if engine == "sample":
        pkg.is_mock = True
    elif pkg.status == PostStatus.READY and needs_review(market, draft):
        pkg.status = PostStatus.READY_TO_REVIEW  # 先停在待審稿，核准後才會排入發布
    repo.upsert_post(pkg)
    return pkg


COVER_EDITABLE = (PostStatus.READY, PostStatus.READY_TO_REVIEW)


def apply_cover_option(repo: PostStateRepository, post: CarouselPostPackage, option_index: int) -> str:
    """把封面（第 1 頁）標題換成候選之一；原本的標題放回候選，之後可以換回來。只重新排字，不重畫照片。"""
    from app.production import render_overlay_pair, split_zh

    if post.status not in COVER_EDITABLE:
        raise AutotokSystemError("只有「可發布」或「待審稿」的貼文能換封面標題", code="COVER_LOCKED")
    post_dir = post.media_dir.parent
    draft_file = post_dir / "draft.json"
    if not (post_dir / "bg" / "slide_01.jpg").is_file() or not draft_file.is_file():
        raise AutotokSystemError("這篇是舊做法產生的（文字直接畫在圖裡），不能只換封面標題，請重新製作", code="COVER_NOT_OVERLAY")
    draft = EditorialDraft.model_validate_json(draft_file.read_text(encoding="utf-8"))
    if not 0 <= option_index < len(draft.cover_options):
        raise AutotokSystemError("找不到這個封面標題候選", code="COVER_NOT_FOUND")
    from app.editorial import CoverOption

    cover = draft.slides[0]
    old_zh_head, zh_body = split_zh(cover.zh_tw)
    chosen = draft.cover_options[option_index]
    draft.cover_options[option_index] = CoverOption(title=cover.title, zh_tw=old_zh_head)
    cover.title = chosen.title
    cover.zh_tw = f"{chosen.zh_tw}：{zh_body}" if "：" in cover.zh_tw else chosen.zh_tw
    draft_file.write_text(draft.model_dump_json(indent=2), encoding="utf-8")

    market = repo.get_market_profile(post.account_id)
    account = repo.get_account(post.account_id)
    vi_path = render_overlay_pair(
        post_dir, 1, post.slide_count, cover.title, cover.body, cover.zh_tw,
        script=market.script, brand=account.display_name if account else "", handle=account.handle if account else "",
    )  # fmt: skip
    import hashlib

    first = post.slides[0]
    first.vi_text = f"{cover.title} — {cover.body}"
    first.zh_tw_translation = cover.zh_tw
    first.sha256 = hashlib.sha256(vi_path.read_bytes()).hexdigest()
    repo.upsert_post(post)
    return f"封面標題已換成「{chosen.zh_tw}」"


def needs_review(market: MarketProfile, draft: EditorialDraft | None) -> bool:
    """依帳號的審稿設定決定這篇要不要先給人看過。"""
    if market.review_mode == "all":
        return True
    return market.review_mode == "risky" and draft is not None and bool(draft.risk_flags)


def approve_post(repo: PostStateRepository, post_id: str) -> None:
    """待審稿 → 可發布。已經錯過時段的話，排程器會自動順延到下一個空檔。"""
    if repo.get_post_status(post_id) != PostStatus.READY_TO_REVIEW:
        raise AutotokSystemError("這篇不是待審稿的貼文", code="NOT_IN_REVIEW")
    repo.update_status(post_id, PostStatus.READY, last_error=None)


def sync_post_to_notion(
    repo: PostStateRepository,
    cfg: AppSettings,
    account_id: str,
    post: CarouselPostPackage,
    progress: Progress = lambda msg: None,
) -> str:
    service = NotionSyncService.for_account(repo, cfg, account_id)
    if service is None:
        raise AutotokSystemError("尚未綁定 Notion")
    progress("上傳圖片並建立頁面")
    result = service.sync_post_to_notion(post, zh_media_dir=post.media_dir.parent / "zh_tw")
    return f"已同步到 Notion：{result.notion_page_url}"


def pick_topic(
    repo: PostStateRepository,
    account_id: str,
    market: MarketProfile,
    slot: ContentSlot,
    *,
    min_fit: float = MIN_AUTO_FIT,
) -> tuple[TopicOpportunity | None, str]:
    """為指定內容線挑一個題目：真實來源案例、適配度夠、近 90 天沒用過；優先配對建議時段。"""
    cases = [c for c in repo.list_research_cases(days=CASE_WINDOW_DAYS) if not c.is_mock and c.evidence_level.value != "mock_fixture"]
    if not cases:
        return None, "沒有可用的研究案例"
    stored = repo.list_case_fits(account_id)
    if len(stored) < len(cases):
        refit_account(repo, account_id, market)
        stored = repo.list_case_fits(account_id)
    ranked: list[tuple[int, float, object]] = []
    for c in cases:
        row = stored.get(c.case_id)
        if row is None or float(row["score"]) < min_fit:  # type: ignore[arg-type]
            continue
        if str(row["flag"] or "") in (FLAG_COMPLIANCE, FLAG_AD):
            continue  # 自動挑選沒有人工把關：需合規審核或廣告樣本只能由人手動送去製作
        match = 0 if str(row["recommended_slot"]) == slot.value else 1
        ranked.append((match, -float(row["score"]), c))  # type: ignore[arg-type]
    ranked.sort(key=lambda t: (t[0], t[1]))
    if not ranked:
        return None, f"沒有適配度達 {int(min_fit)} 分的案例"
    reasons: list[str] = []
    for _, _, case in ranked:
        existing = repo.get_topic_opportunity(f"topic-{account_id}-{case.case_id}")  # type: ignore[attr-defined]
        if existing is not None and existing.status == TopicCandidateStatus.APPROVED:
            continue
        row = stored[case.case_id]  # type: ignore[attr-defined]
        fit = CaseFit(
            case_id=case.case_id,  # type: ignore[attr-defined]
            score=float(row["score"]),
            reason=str(row["reason"]),
            flag=str(row["flag"]),
            recommended_slot=ContentSlot(str(row["recommended_slot"])) if row["recommended_slot"] else slot,
            parts=_parts(case, market),
        )
        topic, why = topic_from_case(repo, account_id=account_id, market=market, case=case, fit=fit)  # type: ignore[arg-type]
        if topic is not None:
            return topic, ""
        reasons.append(why)
    return None, reasons[0] if reasons else "案例都已使用過"


IDEA_PREFIX = "idea-"
REUSE_AFTER_DAYS = 30
REUSE_NOTE = "（重做舊題目：請換一個全新的切角、封面標題與重點，不要重複上次的內容與例子）"


def add_topic_ideas(repo: PostStateRepository, account_id: str, lines: list[str], slot: ContentSlot | None = None) -> int:
    """手動加入題目點子（例如讀者留言裡的好問題）。自動製作會優先用這些題目。回傳新增幾筆。"""
    import hashlib
    from datetime import UTC, datetime

    from app.models import TopicScoreBreakdown

    added = 0
    for raw in lines:
        title = raw.strip()[:120]
        if not title:
            continue
        tid = f"{IDEA_PREFIX}{account_id}-{hashlib.sha1(title.encode('utf-8')).hexdigest()[:10]}"
        if repo.get_topic_opportunity(tid) is not None:
            continue
        score = TopicScoreBreakdown(
            taiwan_audience_relevance=60, follow_motivation=60, share_save_motivation=60,
            carousel_adaptability=60, data_credibility=60, weighted_total=60,
        )  # fmt: skip
        repo.upsert_topic_opportunity(
            TopicOpportunity(
                topic_id=tid, title_vi=title, title_zh_tw=title, angle="讀者想知道的問題或手動加入的題目，請直接、具體地回答",
                recommended_slot=slot or ContentSlot.NOON_1130, score_breakdown=score, dedup_90d_passed=False,
                dedup_reason="手動題目", experiment_hypothesis="讀者提問型題目是否提高收藏與留言",
                created_at=datetime.now(UTC).isoformat(),
            ),
            account_id=account_id,
        )  # fmt: skip
        added += 1
    return added


def pending_ideas(repo: PostStateRepository, account_id: str) -> list[TopicOpportunity]:
    ids = repo.list_topic_ids(account_id=account_id, status=TopicCandidateStatus.CANDIDATE.value, prefix=IDEA_PREFIX)
    return [t for t in (repo.get_topic_opportunity(i) for i in ids) if t is not None]


def pick_idea(repo: PostStateRepository, account_id: str, slot: ContentSlot) -> TopicOpportunity | None:
    """手動題目點子優先（同內容線的先用），舊的先用。"""
    ideas = pending_ideas(repo, account_id)
    ideas.sort(key=lambda t: (t.recommended_slot != slot, t.created_at))
    return ideas[0] if ideas else None


def pick_reuse_topic(repo: PostStateRepository, account_id: str, *, min_age_days: int = REUSE_AFTER_DAYS) -> TopicOpportunity | None:
    """新題目用完時：拿至少 min_age_days 天前用過的舊題目，換新切角重做（不是原樣重發，TikTok 會擋重複內容）。"""
    from datetime import UTC, datetime, timedelta

    cutoff = (datetime.now(UTC) - timedelta(days=min_age_days)).isoformat()
    for tid in repo.list_topic_ids(account_id=account_id, status=TopicCandidateStatus.APPROVED.value):
        topic = repo.get_topic_opportunity(tid)
        if topic is not None and topic.created_at < cutoff:
            return topic
    return None


def mark_topic_reused(repo: PostStateRepository, account_id: str, topic: TopicOpportunity) -> None:
    """重做過的舊題目把時間更新成現在，之後 30 天不會再被挑到。"""
    from datetime import UTC, datetime

    topic.created_at = datetime.now(UTC).isoformat()
    topic.status = TopicCandidateStatus.APPROVED
    repo.upsert_topic_opportunity(topic, account_id=account_id)


def _parts(case, market: MarketProfile) -> dict[str, float]:  # noqa: ANN001
    from app.fit import score_case

    return score_case(case, market).parts


def mark_topic_used(repo: PostStateRepository, account_id: str, topic: TopicOpportunity) -> None:
    topic.status = TopicCandidateStatus.APPROVED
    repo.upsert_topic_opportunity(topic, account_id=account_id)
