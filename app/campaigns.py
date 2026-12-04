"""主題活動：指定主題、內容線（時段）與持續時間（一週、一個月、永久直到刪除）。

活動期間，選定時段每天自動製作的貼文都改用這個主題；每篇會避開這個活動已經做過的子題目，
所以一週、一個月下來內容不會重複。到期或按「停止」後，該時段回到原本的選題方式（題目點子 → 研究案例 → 舊題目換切角）。

資料存在 app_settings（`campaigns:<account_id>`，JSON 陣列），不需要新資料表。
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, date, datetime, timedelta

from pydantic import BaseModel, Field

from app.editorial import TopicBrief
from app.models import ContentSlot
from app.state import PostStateRepository

DURATIONS: dict[str, int | None] = {"7": 7, "30": 30, "forever": None}
DURATION_LABEL = {"7": "一週", "30": "一個月", "forever": "永久（直到刪除）"}
MAX_USED_TITLES = 60  # 避開清單最多記幾個，太長會讓提示詞過長


class Campaign(BaseModel):
    campaign_id: str
    theme: str = Field(min_length=1, max_length=120)
    details: str = Field(default="", max_length=2000, description="方向與重點，一行一點（可空白）")
    slots: list[str] = Field(min_length=1)
    start_date: str  # YYYY-MM-DD（含）
    end_date: str | None = None  # YYYY-MM-DD（含）；None = 永久
    created_at: str = ""
    stopped: bool = False
    used_titles: list[str] = Field(default_factory=list)
    post_ids: list[str] = Field(default_factory=list)

    def covers(self, slot: ContentSlot, d: date) -> bool:
        if self.stopped or slot.value not in self.slots:
            return False
        if d.isoformat() < self.start_date:
            return False
        return self.end_date is None or d.isoformat() <= self.end_date

    def status(self, today: date) -> str:
        if self.stopped:
            return "已停止"
        if today.isoformat() < self.start_date:
            return "未開始"
        if self.end_date is not None and today.isoformat() > self.end_date:
            return "已結束"
        return "進行中"


def _key(account_id: str) -> str:
    return f"campaigns:{account_id}"


def list_campaigns(repo: PostStateRepository, account_id: str) -> list[Campaign]:
    raw = repo.get_app_setting(_key(account_id), "[]")
    try:
        items = json.loads(raw)
    except ValueError:
        return []
    out = []
    for it in items if isinstance(items, list) else []:
        try:
            out.append(Campaign.model_validate(it))
        except ValueError:
            continue
    return out


def _save(repo: PostStateRepository, account_id: str, campaigns: list[Campaign]) -> None:
    repo.set_app_setting(_key(account_id), json.dumps([c.model_dump() for c in campaigns], ensure_ascii=False))


def add_campaign(
    repo: PostStateRepository,
    account_id: str,
    *,
    theme: str,
    slots: list[ContentSlot],
    duration: str,
    start: date,
    details: str = "",
) -> Campaign:
    if duration not in DURATIONS:
        raise ValueError("持續時間只能是一週、一個月或永久")
    if not slots:
        raise ValueError("至少要選一個時段")
    days = DURATIONS[duration]
    c = Campaign(
        campaign_id=f"c-{secrets.token_hex(4)}",
        theme=theme.strip(),
        details=details.strip(),
        slots=[s.value for s in slots],
        start_date=start.isoformat(),
        end_date=(start + timedelta(days=days - 1)).isoformat() if days else None,
        created_at=datetime.now(UTC).isoformat(),
    )
    campaigns = list_campaigns(repo, account_id)
    campaigns.append(c)
    _save(repo, account_id, campaigns)
    return c


def stop_campaign(repo: PostStateRepository, account_id: str, campaign_id: str) -> bool:
    campaigns = list_campaigns(repo, account_id)
    hit = next((c for c in campaigns if c.campaign_id == campaign_id), None)
    if hit is None:
        return False
    hit.stopped = True
    _save(repo, account_id, campaigns)
    return True


def delete_campaign(repo: PostStateRepository, account_id: str, campaign_id: str) -> bool:
    campaigns = list_campaigns(repo, account_id)
    kept = [c for c in campaigns if c.campaign_id != campaign_id]
    if len(kept) == len(campaigns):
        return False
    _save(repo, account_id, kept)
    return True


def active_campaign(repo: PostStateRepository, account_id: str, slot: ContentSlot, d: date) -> Campaign | None:
    """同一時段有好幾個活動重疊時，用最新建立的。"""
    hits = [c for c in list_campaigns(repo, account_id) if c.covers(slot, d)]
    return max(hits, key=lambda c: c.created_at) if hits else None


def campaign_brief(c: Campaign, d: date) -> TopicBrief:
    """把活動轉成文案引擎的題目：主題固定，每篇自己挑一個還沒做過的具體子題目。"""
    day_n = (d - date.fromisoformat(c.start_date)).days + 1
    angle = (
        f"這是主題活動「{c.theme}」的第 {len(c.post_ids) + 1} 篇（活動第 {day_n} 天）。"
        "請在這個主題底下，自己挑一個具體、實用、還沒做過的子題目，標題要直接講出這個子題目。"
    )
    if c.details:
        # 方向是整個活動共用的，放在切角裡；不放 points（points 會要求每篇都照同一組重點展開，內容就重複了）
        angle += f"\n活動方向與重點（挑其中適合這篇的發揮）：\n{c.details}"
    if c.used_titles:
        angle += "\n這個活動已經做過下列子題目，不要重複或只換句話說：\n" + "\n".join(f"- {t}" for t in c.used_titles[-MAX_USED_TITLES:])
    return TopicBrief(title=c.theme, angle=angle)


def record_campaign_post(repo: PostStateRepository, account_id: str, campaign_id: str, post_id: str, title: str) -> None:
    campaigns = list_campaigns(repo, account_id)
    hit = next((c for c in campaigns if c.campaign_id == campaign_id), None)
    if hit is None:
        return
    if post_id not in hit.post_ids:
        hit.post_ids.append(post_id)
    if title and title not in hit.used_titles:
        hit.used_titles = [*hit.used_titles, title][-MAX_USED_TITLES:]
    _save(repo, account_id, campaigns)
