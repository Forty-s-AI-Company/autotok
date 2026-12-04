"""文案手法庫：持續研究爆款文案與 hashtag，並用本帳號的實際成效修正，讓文案越寫越好。

循環（每週一次，跟著每日研究一起跑；研究頁也能手動更新）：
1. 網路搜尋近期同市場的爆款圖文／短影音：封面鉤子、標題寫法、貼文結構、CTA、hashtag 組合。
2. 加上本帳號自己的成效（內容庫手動記錄的觀看數）：哪些 hashtag、哪些標題表現比中位數好。
3. 把「目前的手法庫 + 新發現 + 自己的成效」交給 LLM 合併成新版手法庫：留下仍有效的、淘汰過時的、加入新的。
4. 之後每篇文案都會帶著手法庫寫（每篇輪流優先試一種鉤子，避免篇篇同一招），hashtag 從建議池挑。

著作權：只整理「手法」，範例一律用自己的話改寫，不保存他人原文。
資料存在 app_settings：`copy_playbook:<account_id>`（目前版本）與 `copy_playbook_prev:<account_id>`（上一版，可還原）。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.markets import MarketProfile
from app.models import CarouselPostPackage, PostPerformanceObservation, PostStatus
from app.state import PostStateRepository

REFRESH_EVERY = timedelta(days=7)
MIN_POSTS_FOR_TAG = 2  # 一個 hashtag 至少用在幾篇有觀看數的貼文，才算有成效資料
OBS_WINDOW_PREFERENCE = (72, 168, 24)


class HookPattern(BaseModel):
    pattern: str = Field(min_length=1, max_length=120, description="鉤子手法，例如「數字清單＋具體好處」")
    example: str = Field(default="", max_length=160, description="用自己的話寫的示範（發布語言），不是別人的原文")
    why: str = Field(default="", max_length=160)


class HashtagEntry(BaseModel):
    tag: str
    kind: Literal["broad", "niche", "community", "topic"] = "niche"
    note: str = Field(default="", max_length=120)

    @field_validator("tag")
    @classmethod
    def _norm(cls, v: str) -> str:
        t = "#" + re.sub(r"\s+", "", str(v)).lstrip("#")
        if len(t) < 2 or len(t) > 60:
            raise ValueError("hashtag 長度不合理")
        return t


class CopyPlaybook(BaseModel):
    version: int = 0
    updated_at: str = ""
    hooks: list[HookPattern] = Field(default_factory=list)
    caption_structures: list[str] = Field(default_factory=list)
    ctas: list[str] = Field(default_factory=list)
    avoid: list[str] = Field(default_factory=list)
    hashtags: list[HashtagEntry] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    changes: list[str] = Field(default_factory=list, description="這一版和上一版差在哪（繁體中文）")

    def capped(self) -> CopyPlaybook:
        seen: set[str] = set()
        tags = []
        for h in self.hashtags:
            if h.tag.lower() not in seen:
                seen.add(h.tag.lower())
                tags.append(h)
        return self.model_copy(
            update={
                "hooks": self.hooks[:12],
                "caption_structures": [s[:200] for s in self.caption_structures][:8],
                "ctas": [s[:160] for s in self.ctas][:8],
                "avoid": [s[:160] for s in self.avoid][:8],
                "hashtags": tags[:30],
                "sources": [s for s in self.sources if s.startswith("http")][:20],
                "changes": [s[:200] for s in self.changes][:8],
            }
        )


def _key(account_id: str, prev: bool = False) -> str:
    return f"copy_playbook{'_prev' if prev else ''}:{account_id}"


def load_playbook(repo: PostStateRepository, account_id: str) -> CopyPlaybook:
    try:
        return CopyPlaybook.model_validate_json(repo.get_app_setting(_key(account_id), "") or "{}")
    except ValueError:
        return CopyPlaybook()


def save_playbook(repo: PostStateRepository, account_id: str, playbook: CopyPlaybook) -> None:
    current = repo.get_app_setting(_key(account_id), "")
    if current:
        repo.set_app_setting(_key(account_id, prev=True), current)
    repo.set_app_setting(_key(account_id), playbook.model_dump_json())


def needs_refresh(playbook: CopyPlaybook, now: datetime) -> bool:
    if not playbook.updated_at:
        return True
    try:
        return now - datetime.fromisoformat(playbook.updated_at) >= REFRESH_EVERY
    except ValueError:
        return True


# ---------------------------------------------------------------------------
# 本帳號成效
# ---------------------------------------------------------------------------


@dataclass
class TagStat:
    tag: str
    posts: int
    lift: float  # 平均觀看 ÷ 全部貼文觀看中位數


@dataclass
class Performance:
    tags: list[TagStat]
    top_titles: list[tuple[str, int]]
    bottom_titles: list[tuple[str, int]]
    posts_with_views: int


def own_performance(posts: list[CarouselPostPackage], observations: list[PostPerformanceObservation]) -> Performance:
    by_post = {p.post_id: p for p in posts if p.status == PostStatus.PUBLISHED and not p.is_mock}
    rank = {w: i for i, w in enumerate(OBS_WINDOW_PREFERENCE)}
    best: dict[str, tuple[int, int]] = {}
    for o in observations:
        if o.is_mock or o.views is None or o.post_id not in by_post:
            continue
        r = rank.get(o.window_hours, len(rank))
        if o.post_id not in best or r < best[o.post_id][0]:
            best[o.post_id] = (r, o.views)
    views = {pid: v for pid, (_, v) in best.items()}
    if not views:
        return Performance([], [], [], 0)
    mid = median(views.values()) or 1
    per_tag: dict[str, list[int]] = defaultdict(list)
    for pid, v in views.items():
        for t in by_post[pid].hashtags:
            per_tag[t.lower()].append(v)
    tags = sorted(
        (TagStat(t, len(vs), round(sum(vs) / len(vs) / mid, 2)) for t, vs in per_tag.items() if len(vs) >= MIN_POSTS_FOR_TAG),
        key=lambda s: -s.lift,
    )
    ranked = sorted(views.items(), key=lambda kv: -kv[1])
    title = lambda pid: by_post[pid].vi_title  # noqa: E731
    return Performance(
        tags=tags,
        top_titles=[(title(pid), v) for pid, v in ranked[:3]],
        bottom_titles=[(title(pid), v) for pid, v in ranked[-3:]] if len(ranked) > 3 else [],
        posts_with_views=len(views),
    )


def performance_text(perf: Performance) -> str:
    if not perf.posts_with_views:
        return "（本帳號還沒有記錄觀看數，這次只看外部研究）"
    lines = [f"有觀看數的貼文：{perf.posts_with_views} 篇"]
    if perf.top_titles:
        lines.append("表現最好的標題：" + "；".join(f"「{t}」{v} 次" for t, v in perf.top_titles))
    if perf.bottom_titles:
        lines.append("表現最差的標題：" + "；".join(f"「{t}」{v} 次" for t, v in perf.bottom_titles))
    if perf.tags:
        lines.append("hashtag 成效（平均觀看 ÷ 中位數）：" + "、".join(f"{s.tag} {s.lift}×（{s.posts} 篇）" for s in perf.tags[:15]))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 研究 + 合併
# ---------------------------------------------------------------------------


def build_copy_research_prompt(market: MarketProfile, playbook: CopyPlaybook, perf: Performance) -> str:
    keywords = "、".join(market.seed_keywords) or "（未設定，請依受眾自行判斷）"
    current = playbook.model_dump(exclude={"version", "updated_at", "changes"}) if playbook.version else {}
    return f"""你是 TikTok 爆款文案研究員兼文案教練。請用網路搜尋，研究近期在這個市場表現好的公開圖文輪播與短影音的「文案手法」，然後更新我們的文案手法庫。

市場：{market.audience or '未指定'}；發布語言：{market.target_language_label}（{market.target_language}）；地區：{market.country}
種子關鍵字：{keywords}
帳號內容方向：{market.content_brief or '（未提供）'}

要研究的：
1. 封面／第一句的鉤子手法（提問、數字清單、反差、痛點、身分認同……），以及哪種最常出現在高互動內容。
2. 標題與貼文文案的結構（開頭、分段、表情符號、長度、結尾）。
3. CTA 寫法（收藏、分享、留言提問、追蹤），哪些自然、哪些讓人反感。
4. hashtag：這個受眾實際在用的標籤，分成 broad（大眾廣泛）、niche（小眾精準）、community（社群身分）、topic（主題專屬）。
5. 應該避免的寫法（誇大、標題黨、違反 TikTok 規範、和內容無關的熱門標籤）。

本帳號自己的成效（請優先參考，外部研究為輔）：
{performance_text(perf)}

目前的手法庫（請在這個基礎上更新：保留仍有效的、刪除過時或成效差的、加入新發現的；沒有就從零開始）：
{json.dumps(current, ensure_ascii=False) if current else '（尚無）'}

規則：
- 只寫你實際看到或查到的手法；sources 放你實際開啟過的網址。
- 著作權：example 一律用你自己的話、用發布語言寫的示範句，不可逐字抄別人的標題或文案。
- hashtag 不要捏造熱門程度；note 用繁體中文說明為什麼用。不要放與受眾無關的大標籤。
- pattern、why、caption_structures、ctas、avoid、note、changes 用繁體中文；example 與 ctas 的範例句可用發布語言。
- 數量上限：hooks 12、caption_structures 8、ctas 8、avoid 8、hashtags 30、sources 20、changes 8。

只輸出一個 JSON 物件，不要其他文字：
{{"hooks": [{{"pattern": "", "example": "", "why": ""}}], "caption_structures": [""], "ctas": [""], "avoid": [""],
"hashtags": [{{"tag": "#...", "kind": "broad|niche|community|topic", "note": ""}}], "sources": ["https://..."],
"changes": ["這一版相較目前手法庫改了什麼"]}}"""


def parse_playbook(text: str, previous: CopyPlaybook, now: datetime) -> CopyPlaybook:
    from app.editorial import extract_json

    data = extract_json(text)
    hooks = [h for h in (data.get("hooks") or []) if isinstance(h, dict)]
    tags = []
    for t in data.get("hashtags") or []:
        try:
            tags.append(HashtagEntry.model_validate(t if isinstance(t, dict) else {"tag": t}))
        except ValueError:
            continue
    pb = CopyPlaybook(
        version=previous.version + 1,
        updated_at=now.isoformat(),
        hooks=[HookPattern.model_validate({k: str(v)[:160] for k, v in h.items() if k in ("pattern", "example", "why")}) for h in hooks if h.get("pattern")],
        caption_structures=[str(x) for x in data.get("caption_structures") or [] if str(x).strip()],
        ctas=[str(x) for x in data.get("ctas") or [] if str(x).strip()],
        avoid=[str(x) for x in data.get("avoid") or [] if str(x).strip()],
        hashtags=tags,
        sources=[str(x) for x in data.get("sources") or []],
        changes=[str(x) for x in data.get("changes") or [] if str(x).strip()],
    ).capped()
    if not pb.hooks or not pb.hashtags:
        raise ValueError("研究結果缺少鉤子手法或 hashtag")
    return pb


def run_copy_research(repo: PostStateRepository, cfg, account_id: str, market: MarketProfile, *, ask=None, now: datetime | None = None) -> str:  # noqa: ANN001
    """執行一次文案研究並更新手法庫。ask(prompt) -> 文字；預設用研究的網搜後端（Codex CLI 優先，其次 Anthropic）。"""
    now = now or datetime.now(UTC)
    if ask is None:
        from app.research_providers import LlmWebSearchProvider

        provider = LlmWebSearchProvider(cfg, market)
        avail = provider.availability()
        if not avail.ok:
            raise RuntimeError(avail.reason)
        ask = provider.ask
    previous = load_playbook(repo, account_id)
    perf = own_performance(repo.list_posts(account_id=account_id), repo.list_post_observations(include_mock=False))
    text = ask(build_copy_research_prompt(market, previous, perf))
    try:
        pb = parse_playbook(text, previous, now)
    except ValueError as exc:
        raise RuntimeError(f"文案研究沒有回傳可用的結果：{exc}") from exc
    save_playbook(repo, account_id, pb)
    return f"文案手法庫更新到第 {pb.version} 版：{len(pb.hooks)} 種鉤子、{len(pb.hashtags)} 個 hashtag"


def refresh_if_due(repo: PostStateRepository, cfg, account_id: str, market: MarketProfile, *, ask=None, now: datetime | None = None) -> str:  # noqa: ANN001
    """每日研究時順便檢查：手法庫超過 7 天沒更新才研究。失敗不影響每日研究，只回傳說明。"""
    now = now or datetime.now(UTC)
    if not needs_refresh(load_playbook(repo, account_id), now):
        return ""
    try:
        return run_copy_research(repo, cfg, account_id, market, ask=ask, now=now)
    except Exception as exc:  # noqa: BLE001
        return f"文案研究這次沒成功（下次研究會再試）：{str(exc)[:120]}"


# ---------------------------------------------------------------------------
# 給文案引擎的指引
# ---------------------------------------------------------------------------


def copy_guide(playbook: CopyPlaybook, perf: Performance, *, seed: str = "") -> str:
    """寫進文案提示詞的一段。seed（例如日期＋時段）決定這篇優先試哪一種鉤子，讓每篇輪流。"""
    if not playbook.hooks and not perf.tags:
        return ""
    lines = [f"文案手法庫（第 {playbook.version} 版，依爆款研究與本帳號成效整理；靈活運用，不要每篇都同一招）："]
    if playbook.hooks:
        idx = int(hashlib.sha1(seed.encode()).hexdigest(), 16) % len(playbook.hooks) if seed else 0
        pick = playbook.hooks[idx]
        lines.append(f"這篇封面優先試這種鉤子：{pick.pattern}" + (f"（示範：{pick.example}）" if pick.example else ""))
        lines.append("其他可用的鉤子：" + "；".join(h.pattern for i, h in enumerate(playbook.hooks) if i != idx))
    if playbook.caption_structures:
        lines.append("貼文結構參考：" + "；".join(playbook.caption_structures))
    if playbook.ctas:
        lines.append("CTA 參考：" + "；".join(playbook.ctas))
    if playbook.avoid:
        lines.append("避免：" + "；".join(playbook.avoid))
    good = [s for s in perf.tags if s.lift >= 1.2][:6]
    weak = [s for s in perf.tags if s.lift <= 0.7][:6]
    if playbook.hashtags or good:
        pool = "、".join(f"{h.tag}（{h.kind}）" for h in playbook.hashtags)
        lines.append(f"hashtag 建議池：{pool}" if pool else "")
        if good:
            lines.append("本帳號成效好的 hashtag（優先用）：" + "、".join(f"{s.tag} {s.lift}×" for s in good))
        if weak:
            lines.append("本帳號成效差的 hashtag（少用）：" + "、".join(f"{s.tag} {s.lift}×" for s in weak))
        lines.append("hashtag 組合：5 個 = 1–2 個廣泛 + 2 個小眾或社群 + 1 個這篇主題專屬；一定要和這篇內容相關。")
    return "\n".join(x for x in lines if x)


def guide_for(repo: PostStateRepository, account_id: str, seed: str) -> str:
    return copy_guide(
        load_playbook(repo, account_id),
        own_performance(repo.list_posts(account_id=account_id), repo.list_post_observations(include_mock=False)),
        seed=seed,
    )
