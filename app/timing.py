"""發文時段演算法：替每條內容線（主題）算出最適合的發文時間。

做法（三層，資料越多越相信實際成效）：
1. 受眾活躍曲線：依受眾的作息估計每小時滑 TikTok 的人有多少（0–1）。
   預設曲線是依「在台越南移工、留學生、上班族」的作息推估的經驗值，不是量測資料：
   早上通勤、午休 12 點、下班後到睡前（20–23 點最高），凌晨最低。
2. 主題加權：同一個時間，不同主題的吸引力不同。家庭與情緒在睡前最容易引起共鳴；
   生活實用資訊在午休最常被收藏；成長與副業在下班後最有動力看。
3. 實際成效：內容庫手動記錄的觀看數，換算成「這個時段比平常好幾倍」，
   用經驗貝氏收縮（每個時段先假設有 3 篇表現普通的貼文）避免一兩篇爆文就把時段整個帶走。

TikTok 會先把新貼文推給一小群人看前 1–3 小時的反應，所以時段的分數是「發文後 3 小時內」
活躍度的加權和（越接近發文越重要），而不是只看發文那一刻。

最後在 06:00–23:30 每 15 分鐘一個候選時間，三條內容線互相至少間隔 MIN_GAP，
找總分最高的組合。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from itertools import combinations, permutations
from statistics import median
from zoneinfo import ZoneInfo

from app.markets import SLOT_KINDS, MarketProfile
from app.models import CarouselPostPackage, ContentSlot, PostPerformanceObservation, PostStatus

STEP_MIN = 15
EARLIEST, LATEST = 6 * 60, 23 * 60 + 30  # 候選時間範圍（當地時間，分鐘）
MIN_GAP = 150  # 兩篇之間至少間隔 2.5 小時，不要擠在一起互搶流量
WINDOW = ((0, 1.0), (60, 0.7), (120, 0.45))  # 發文後第 0／1／2 小時的權重
PRIOR_POSTS = 3  # 經驗貝氏：每個時段先假設有幾篇「普通表現」
LIFT_CLAMP = (0.5, 2.0)  # 實際成效最多把時段分數乘以 0.5–2 倍
OBS_WINDOW_PREFERENCE = (72, 168, 24)  # 同一篇有多筆紀錄時，優先用 3 天的觀看數

# 每小時活躍度（0–23 時，當地時間）。在台越南受眾：工廠午休 12 點、下班加班後 20–23 點最多人滑手機
VI_TW_ACTIVITY = (
    0.35, 0.15, 0.08, 0.05, 0.05, 0.12, 0.35, 0.50, 0.40, 0.30, 0.30, 0.45,
    0.85, 0.60, 0.30, 0.30, 0.35, 0.55, 0.65, 0.75, 0.90, 1.00, 0.95, 0.70,
)  # fmt: skip
# 一般受眾（其他市場範本）：早通勤、午休、晚上 19–22 點
GENERAL_ACTIVITY = (
    0.30, 0.15, 0.08, 0.05, 0.05, 0.10, 0.30, 0.55, 0.50, 0.35, 0.35, 0.50,
    0.80, 0.65, 0.40, 0.40, 0.45, 0.60, 0.70, 0.85, 0.95, 1.00, 0.85, 0.55,
)  # fmt: skip

# 主題加權：(開始時, 結束時, 倍數)，沒列到的時間是 1.0
TRACK_AFFINITY: dict[ContentSlot, tuple[tuple[int, int, float], ...]] = {
    # 家庭與情緒：睡前想家、夜深最有共鳴；清晨也有一點
    ContentSlot.MORNING_0700: ((21, 24, 1.25), (6, 8, 1.1), (11, 14, 0.9)),
    # 生活與文化（實用資訊）：午休最常被收藏、通勤時段也不錯
    ContentSlot.NOON_1130: ((11, 14, 1.25), (7, 9, 1.1), (22, 24, 0.9)),
    # 創作與成長（副業、學習）：下班後最有動力
    ContentSlot.EVENING_1800: ((18, 22, 1.2), (7, 9, 1.05), (22, 24, 0.9)),
}


@dataclass
class SlotAdvice:
    slot: ContentSlot
    track: str
    current: str  # 目前設定的 HH:MM
    suggested: str  # 建議的 HH:MM
    score: float  # 0–100，同一帳號內可比較
    lift: float  # 實際成效換算的倍數（1.0 = 沒有資料或普通）
    samples: int  # 用到幾篇有觀看數的貼文
    reason: str


def activity_curve(market: MarketProfile) -> tuple[float, ...]:
    return VI_TW_ACTIVITY if market.template_id == "vi-tw" or market.target_language == "vi" else GENERAL_ACTIVITY


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _activity_at(curve: tuple[float, ...], minute: int) -> float:
    """每小時的值在小時中間，中間用線性內插，讓 15 分鐘的候選時間也有平滑的分數。"""
    pos = (minute % 1440) / 60 - 0.5
    lo = int(pos // 1) % 24
    frac = pos - int(pos // 1)
    return curve[lo] * (1 - frac) + curve[(lo + 1) % 24] * frac


def _affinity(slot: ContentSlot, minute: int) -> float:
    hour = (minute % 1440) / 60
    for start, end, mult in TRACK_AFFINITY.get(slot, ()):
        if start <= hour < end:
            return mult
    return 1.0


def performance_lift(
    posts: list[CarouselPostPackage],
    observations: list[PostPerformanceObservation],
    timezone: str,
) -> dict[int, tuple[float, int]]:
    """把手動記錄的觀看數換算成「每個 2 小時區段比中位數好幾倍」：{區段開始的小時: (倍數, 篇數)}。"""
    by_post = {p.post_id: p for p in posts if p.status == PostStatus.PUBLISHED and not p.is_mock}
    views: dict[str, int] = {}
    rank = {w: i for i, w in enumerate(OBS_WINDOW_PREFERENCE)}
    best: dict[str, int] = {}
    for o in observations:
        if o.is_mock or o.views is None or o.post_id not in by_post:
            continue
        r = rank.get(o.window_hours, len(rank))
        if o.post_id not in best or r < best[o.post_id]:
            best[o.post_id], views[o.post_id] = r, o.views
    if len(views) < 2:
        return {}
    mid = median(views.values()) or 1
    tz = ZoneInfo(timezone)
    ratios: dict[int, list[float]] = defaultdict(list)
    for pid, v in views.items():
        at = datetime.fromisoformat(by_post[pid].scheduled_at_taipei).astimezone(tz)
        ratios[at.hour // 2 * 2].append(max(v, 1) / mid)
    out: dict[int, tuple[float, int]] = {}
    for bucket, rs in ratios.items():
        shrunk = (sum(rs) + PRIOR_POSTS * 1.0) / (len(rs) + PRIOR_POSTS)
        out[bucket] = (min(max(shrunk, LIFT_CLAMP[0]), LIFT_CLAMP[1]), len(rs))
    return out


def score_matrix(market: MarketProfile, lift: dict[int, tuple[float, int]]) -> dict[ContentSlot, dict[int, float]]:
    curve = activity_curve(market)
    candidates = range(EARLIEST, LATEST + 1, STEP_MIN)
    scores: dict[ContentSlot, dict[int, float]] = {}
    for slot in SLOT_KINDS:
        row = {}
        for m in candidates:
            reach = sum(w * _activity_at(curve, m + off + 30) for off, w in WINDOW)
            perf = lift.get((m // 60) // 2 * 2, (1.0, 0))[0]
            row[m] = reach * _affinity(slot, m) * perf
        scores[slot] = row
    return scores


def suggest_slot_times(
    market: MarketProfile,
    posts: list[CarouselPostPackage] | None = None,
    observations: list[PostPerformanceObservation] | None = None,
) -> list[SlotAdvice]:
    """回傳每條開著的內容線的建議時間（依時間排序）。關掉的內容線不排。"""
    lift = performance_lift(posts or [], observations or [], market.timezone)
    scores = score_matrix(market, lift)
    slots = [s for s in SLOT_KINDS if market.is_active(s)] or list(SLOT_KINDS)
    candidates = sorted(next(iter(scores.values())))
    best: tuple[float, tuple[int, ...], tuple[ContentSlot, ...]] = (-1.0, (), ())
    for times in combinations(candidates, len(slots)):
        if any(b - a < MIN_GAP for a, b in zip(times, times[1:], strict=False)):
            continue
        for order in permutations(slots):
            total = sum(scores[s][t] for s, t in zip(order, times, strict=True))
            if total > best[0]:
                best = (total, times, order)
    top = max(max(row.values()) for row in scores.values()) or 1.0
    advice = []
    for slot, minute in zip(best[2], best[1], strict=True):
        f, n = lift.get((minute // 60) // 2 * 2, (1.0, 0))
        hour = minute // 60
        why = "活躍度高峰" if hour >= 20 else "午休" if 11 <= hour < 14 else "下班後" if 17 <= hour < 20 else "通勤" if hour < 10 else "白天空檔"
        if n:
            why += f"；這個時段 {n} 篇實際觀看是中位數的 {f:.1f} 倍"
        advice.append(
            SlotAdvice(
                slot=slot,
                track=market.track_name(slot),
                current=market.time_for(slot),
                suggested=_hhmm(minute),
                score=round(scores[slot][minute] / top * 100, 1),
                lift=round(f, 2),
                samples=n,
                reason=why,
            )
        )
    return sorted(advice, key=lambda a: a.suggested)


def apply_suggestion(market: MarketProfile, advice: list[SlotAdvice]) -> MarketProfile:
    for a in advice:
        market.slot_times[a.slot.value] = a.suggested
    return market
