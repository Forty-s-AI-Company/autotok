"""命令列介面（CLI）入口。

提供以下子命令（支援 `python -m app <command>`）：
1. `generate-mock-media <dir>`：生成 6 張 1080×1350、標記 TEST/MOCK 的獨立測試 JPEG（01–06）。
2. `verify-media <dir>`：嚴格檢查目錄內是否為 6 張獨立 1080×1350 真實 JPEG、無 PNG、無重複圖、順序 01–06。
3. `publish`：執行六張照片輪播發布流程（預設 `--dry-run` 輸出安全發布計畫；未設定 `ALLOW_LIVE_PUBLISH=true` 與明確授權前，阻擋任何真實公開發布）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.adapters import get_uploader_adapter
from app.analytics import (
    AnalyticsAgent,
    build_mock_observations_fixture,
    load_observations_from_json,
)
from app.config import AppSettings, redact_sensitive
from app.errors import AutotokSystemError
from app.media import generate_mock_carousel_media, verify_carousel_directory
from app.models import ContentSlot, SourceType
from app.notion_schema import NotionInspector
from app.notion_sync import NotionSyncService
from app.production import (
    ChatGPTCodexCliCarouselGenerator,
    produce_carousel_with_qa_retry,
)
from app.research import (
    INITIAL_SEED_KEYWORDS,
    JsonFileResearchProvider,
    MockResearchProvider,
    build_topic_opportunities_from_cases,
    compute_engagement_metrics,
)
from app.state import PostStateRepository
from app.web.main import run_server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app",
        description="TikTok 越南市場 AI 成長與自動化發布系統（Phase 1 CLI）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. generate-mock-media
    gen_parser = sub.add_parser(
        "generate-mock-media",
        help="生成 6 張可重現、標記 TEST/MOCK 的 1080x1350 獨立 JPEG 測試圖（順序 01–06）",
    )
    gen_parser.add_argument(
        "output_dir",
         nargs="?",
        default="artifacts/mock_media/post_001",
        help="輸出目錄路徑（預設：artifacts/mock_media/post_001）",
    )
    gen_parser.add_argument(
        "--post-id",
        default="mock-post-001",
        help="測試貼文識別碼（預設：mock-post-001）",
    )

    # 2. verify-media
    verify_parser = sub.add_parser(
        "verify-media",
        help="檢查目標目錄是否包含合規的 6 張 1080x1350 真實 JPEG 照片輪播（01–06）",
    )
    verify_parser.add_argument(
        "media_dir",
        help="待驗證之六張照片目錄路徑",
    )

    # 3. publish
    pub_parser = sub.add_parser(
        "publish",
        help="執行或預覽六張照片輪播發布計畫（預設要求 --dry-run；真實發布預設禁用）",
    )
    pub_parser.add_argument(
        "--media-dir",
        default="artifacts/mock_media/post_001",
        help="六張 JPEG 所在目錄（若不存在且為 dry-run，將自動生成 mock 測試圖）",
    )
    pub_parser.add_argument(
        "--post-id",
        default="mock-post-001",
        help="貼文識別碼（預設：mock-post-001）",
    )
    pub_parser.add_argument(
        "--adapter",
        choices=["mock", "official_api", "autotok_candidate", "manual_export"],
        default=None,
        help="指定發布通道 Adapter（預設讀取 DEFAULT_UPLOADER_ADAPTER 或 mock）",
    )
    pub_parser.add_argument(
        "--post-mode",
        choices=["DIRECT_POST", "MEDIA_UPLOAD"],
        default="DIRECT_POST",
        help="官方 API 發布模式：DIRECT_POST（直接發布）或 MEDIA_UPLOAD（送入草稿/收件匣）",
    )
    mode_group = pub_parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="僅輸出安全的發文計畫與媒體驗證結果，不產生任何外部副作用",
    )
    mode_group.add_argument(
        "--live",
        action="store_true",
        default=False,
        help="嘗試執行正式發布（必須同時設定環境變數 ALLOW_LIVE_PUBLISH=true 與有效憑證，否則會被安全攔截）",
    )

    # 4. seed-keywords (Phase 2)
    kw_parser = sub.add_parser(
        "seed-keywords",
        help="初始化並列出越南市場搜尋關鍵字字典（MASTER_SPEC.md 第 5.2 節）",
    )
    kw_parser.add_argument(
        "--add-vi",
        default=None,
        help="擴充新越南文關鍵字",
    )
    kw_parser.add_argument(
        "--add-zh",
        default=None,
        help="擴充新關鍵字之繁體中文翻譯",
    )
    kw_parser.add_argument(
        "--intent",
        default="研究過程擴充之受眾搜尋意圖",
        help="擴充關鍵字之搜尋意圖說明",
    )

    # 5. research-batch (Phase 2)
    res_parser = sub.add_parser(
        "research-batch",
        help="執行批次市場研究（目標 30–50 篇，不足如實標示）、互動率口徑計算、90 天去重與主題機會評分",
    )
    res_parser.add_argument(
        "--provider",
        choices=["mock", "json_file"],
        default="mock",
        help="研究資料來源（mock 供測試，json_file 載入真實公開擷取案例）",
    )
    res_parser.add_argument(
        "--input-file",
        default=None,
        help="當 --provider json_file 時，指定輸入之 JSON/JSONL 檔案路徑",
    )
    res_parser.add_argument(
        "--max-cases",
        type=int,
        default=35,
        help="單次批次研究上限（目標 30–50 篇，預設 35）",
    )

    # 6. inspect-notion (Phase 2)
    sub.add_parser(
        "inspect-notion",
        help="唯讀探測既有 Notion 資料庫真實 Schema 與欄位映射（不修改或清除任何歷史資料）",
    )

    # 7. produce-daily (Phase 3)
    prod_parser = sub.add_parser(
        "produce-daily",
        help="執行每日三時段（07:00 / 11:30 / 18:00）越南文六頁輪播製圖、繁中對照圖渲染與品質 Gate 重試管線",
    )
    prod_parser.add_argument(
        "--date",
        default="2026-10-21",
        help="目標發布日期 YYYY-MM-DD（Asia/Taipei，預設：2026-10-21）",
    )
    prod_parser.add_argument(
        "--slot",
        choices=["all", "07:00", "11:30", "18:00"],
        default="all",
        help="指定生產時段（all 代表一次生產隔日三篇共 18 張越文圖 + 18 張中文對照圖）",
    )
    prod_parser.add_argument(
        "--output-dir",
        default="artifacts/daily_production",
        help="輸出根目錄（預設：artifacts/daily_production）",
    )
    prod_parser.add_argument(
        "--engine",
        choices=["auto", "codex", "mock"],
        default="auto",
        help="圖像生成引擎：codex（強制使用 ChatGPT CLI image_gen）、mock（本地快速渲染測試）、auto（有 ChatGPT CLI 時自動使用 codex）",
    )
    prod_parser.add_argument(
        "--codex-model",
        default=None,
        help="指定 ChatGPT Codex CLI 模型（預設讀取 CODEX_MODEL 或使用 gpt-6-sol）",
    )

    # 8. sync-notion (Phase 4)
    sync_parser = sub.add_parser(
        "sync-notion",
        help="將每日三時段（或指定時段）通過品質 Gate 的 6 張越文 JPEG、6 張繁中對照 JPEG 與逐頁翻譯同步寫入 Notion 資料庫",
    )
    sync_parser.add_argument(
        "--date",
        default="2026-10-21",
        help="目標發布日期 YYYY-MM-DD（Asia/Taipei，預設：2026-10-21）",
    )
    sync_parser.add_argument(
        "--slot",
        choices=["all", "07:00", "11:30", "18:00"],
        default="all",
        help="指定要同步至 Notion 的時段（預設：all）",
    )
    sync_parser.add_argument(
        "--output-dir",
        default="artifacts/daily_production",
        help="生產圖片所在根目錄（若尚未生產則自動先執行 produce_carousel_with_qa_retry）",
    )
    sync_parser.add_argument(
        "--engine",
        choices=["auto", "codex", "mock"],
        default="auto",
        help="圖像生成引擎：codex / mock / auto（預設 auto）",
    )
    sync_parser.add_argument(
        "--codex-model",
        default=None,
        help="指定 ChatGPT Codex CLI 模型（預設讀取 CODEX_MODEL 或使用 gpt-6-sol）",
    )

    # 9. gui (Phase 4 Web Dashboard GUI)
    gui_parser = sub.add_parser(
        "gui",
        help="啟動本機輕量級 Web 圖形化預覽與控制台介面 (預設 http://127.0.0.1:31026)",
    )
    gui_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="監聽位址（預設：127.0.0.1）",
    )
    gui_parser.add_argument(
        "--port",
        type=int,
        default=31026,
        help="監聽埠號（預設：31026）",
    )

    # 9b. scheduler（由系統排程每 10 分鐘呼叫 tick）
    sched_parser = sub.add_parser("scheduler", help="自動排程：依各帳號當地時間執行到期的研究、製作、同步與發布")
    sched_parser.add_argument(
        "action", choices=["tick", "reschedule-overdue", "discard-overdue", "suggest-times", "copy-research"],
        help="tick：執行一次到期的工作（冪等）；reschedule-overdue：把過期未發的可發布貼文排進之後的空檔；discard-overdue：把過期未發的貼文全部作廢；suggest-times：用演算法算每條內容線的最佳發文時間（加 --apply 套用）；copy-research：立即研究爆款文案與 hashtag，更新文案手法庫",
    )  # fmt: skip
    sched_parser.add_argument("--dry-run", action="store_true", help="只列出規劃，不執行也不寫入")
    sched_parser.add_argument("--apply", action="store_true", help="suggest-times：把建議時間存進帳號設定")
    sched_parser.add_argument("--account", default=None, help="只處理指定帳號 ID")

    # 10. analytics-report (Phase 5)
    analytics_parser = sub.add_parser(
        "analytics-report",
        help="執行 Phase 5 成效回饋分析、增粉歸因可信度分級與下週選題評分權重優化報告",
    )
    analytics_parser.add_argument(
        "--mode",
        choices=["mock", "json", "db"],
        default="mock",
        help="成效來源模式：mock（載入離線演練樣本）、json（從 --input-json 載入）、db（僅分析 SQLite 既有紀錄）",
    )
    analytics_parser.add_argument(
        "--input-json",
        default=None,
        help="當 --mode json 時，指定輸入之成效觀察 JSON 檔案路徑",
    )
    analytics_parser.add_argument(
        "--output-md",
        default="artifacts/analytics/weekly_optimization_report.md",
        help="輸出的繁體中文 Markdown 優化報告路徑",
    )

    return parser


def _utf8_output() -> None:
    """Windows 主控台與排程記錄預設是 cp950，印越南文或 emoji 會直接當掉；改成 UTF-8，無法顯示的字元用替代字。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = AppSettings()

    try:
        if args.command == "generate-mock-media":
            out_dir = Path(args.output_dir)
            pkg = generate_mock_carousel_media(out_dir, post_id=args.post_id)
            repo = PostStateRepository(settings.sqlite_db_path)
            repo.upsert_post(pkg)
            output = {
                "action": "generate-mock-media",
                "post_id": pkg.post_id,
                "media_dir": str(pkg.media_dir),
                "slide_count": len(pkg.slides),
                "slides": [
                    {
                        "index": s.index,
                        "file": s.image_path.name if s.image_path else None,
                        "sha256": s.sha256,
                    }
                    for s in pkg.slides
                ],
                "status": pkg.status.value,
            }
            print(redact_sensitive(json.dumps(output, ensure_ascii=False, indent=2)))
            return 0

        if args.command == "verify-media":
            report = verify_carousel_directory(Path(args.media_dir), raise_on_error=False)
            print(redact_sensitive(report.model_dump_json(indent=2)))
            return 0 if report.passed else 1

        if args.command == "publish":
            # 若未明確傳入 --dry-run 且未傳入 --live，則若 ALLOW_LIVE_PUBLISH 未啟用時立即阻擋
            if not args.dry_run and not args.live:
                print(
                    json.dumps(
                        {
                            "error": "BLOCKED_LIVE_PUBLISH_DISABLED",
                            "message": "正式 publish 預設禁用。請加上 `--dry-run` 輸出安全發文計畫，或在獲得授權後設定 ALLOW_LIVE_PUBLISH=true 並搭配 `--live`。",
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    file=sys.stderr,
                )
                return 2

            is_dry_run = bool(args.dry_run and not args.live)
            media_dir = Path(args.media_dir)

            # 若目錄尚不存在且為 dry-run，自動建立可重現的 6 張測試 JPEG
            if is_dry_run and not media_dir.exists():
                pkg = generate_mock_carousel_media(media_dir, post_id=args.post_id)
            else:
                # 讀取既有目錄並建立測試 Package 物件以供驗證與排程預覽
                pkg = generate_mock_carousel_media(media_dir, post_id=args.post_id) if not media_dir.exists() else _package_from_existing_dir(media_dir, post_id=args.post_id)

            adapter_name = args.adapter or settings.default_uploader_adapter
            adapter = get_uploader_adapter(adapter_name, settings=settings)

            plan = adapter.publish_carousel(
                pkg,
                dry_run=is_dry_run,
                post_mode=args.post_mode,
            )

            repo = PostStateRepository(settings.sqlite_db_path)
            pkg.status = plan.status
            repo.upsert_post(pkg)

            print(redact_sensitive(plan.model_dump_json(indent=2)))
            return 0

        if args.command == "seed-keywords":
            repo = PostStateRepository(settings.sqlite_db_path)
            repo.upsert_seed_keywords(INITIAL_SEED_KEYWORDS)
            if args.add_vi and args.add_zh:
                from app.models import SeedKeywordEntry

                extra = SeedKeywordEntry(
                    keyword_vi=args.add_vi.strip(),
                    translation_zh_tw=args.add_zh.strip(),
                    intent=args.intent.strip(),
                    timeliness="trending",
                    source="research_expanded",
                )
                repo.upsert_seed_keywords([extra])

            all_keywords = repo.list_seed_keywords()
            output = {
                "action": "seed-keywords",
                "total_count": len(all_keywords),
                "keywords": [k.model_dump() for k in all_keywords],
            }
            print(redact_sensitive(json.dumps(output, ensure_ascii=False, indent=2)))
            return 0

        if args.command == "research-batch":
            repo = PostStateRepository(settings.sqlite_db_path)
            repo.upsert_seed_keywords(INITIAL_SEED_KEYWORDS)

            if args.provider == "json_file":
                if not args.input_file:
                    print(
                        json.dumps(
                            {
                                "error": "MISSING_INPUT_FILE",
                                "message": "使用 --provider json_file 時必須提供 --input-file 路徑。",
                            },
                            ensure_ascii=False,
                            indent=2,
                        ),
                        file=sys.stderr,
                    )
                    return 2
                provider = JsonFileResearchProvider(Path(args.input_file))
            else:
                provider = MockResearchProvider()

            cases = provider.collect_cases(max_cases=args.max_cases)
            existing_topics, existing_urls = repo.get_recent_topics_and_urls(days=90)

            for c in cases:
                repo.upsert_research_case(c)

            opportunities = build_topic_opportunities_from_cases(
                cases,
                existing_topics_within_90d=existing_topics,
                existing_case_urls_within_90d=existing_urls,
            )
            for opp in opportunities:
                if opp.dedup_90d_passed:
                    repo.upsert_topic_opportunity(opp)

            organic_count = sum(1 for c in cases if c.source_type == SourceType.ORGANIC)
            ad_count = sum(1 for c in cases if c.source_type == SourceType.AD)
            metrics_samples = [
                {
                    "case_id": c.case_id,
                    "source_type": c.source_type.value,
                    "metrics": compute_engagement_metrics(c).model_dump(),
                }
                for c in cases[:5]
            ]

            target_met = 30 <= len(cases) <= 50
            batch_summary = {
                "action": "research-batch",
                "provider": args.provider,
                "is_mock_data": any(c.is_mock for c in cases),
                "target_range": "30-50",
                "actual_case_count": len(cases),
                "target_range_met": target_met,
                "shortfall_notice": (
                    None
                    if target_met
                    else f"注意：本次真實可驗證案例數為 {len(cases)} 篇（未達 30–50 篇目標，依規範如實回報，不以假資料湊數）。"
                ),
                "organic_cases_count": organic_count,
                "ad_samples_count_separated": ad_count,
                "engagement_metrics_preview": metrics_samples,
                "topic_opportunities": [opp.model_dump() for opp in opportunities],
            }
            print(redact_sensitive(json.dumps(batch_summary, ensure_ascii=False, indent=2)))
            return 0

        if args.command == "inspect-notion":
            inspector = NotionInspector(settings=settings)
            schema_report = inspector.fetch_database_schema()
            print(redact_sensitive(schema_report.model_dump_json(indent=2)))
            return 0

        if args.command == "produce-daily":
            slot_map = {
                "07:00": [ContentSlot.MORNING_0700],
                "11:30": [ContentSlot.NOON_1130],
                "18:00": [ContentSlot.EVENING_1800],
                "all": [
                    ContentSlot.MORNING_0700,
                    ContentSlot.NOON_1130,
                    ContentSlot.EVENING_1800,
                ],
            }
            target_slots = slot_map[args.slot]
            out_base = Path(args.output_dir) / args.date
            repo = PostStateRepository(settings.sqlite_db_path)
            selected_model = args.codex_model or settings.codex_model
            codex_gen = ChatGPTCodexCliCarouselGenerator(model=selected_model)
            use_codex = args.engine == "codex" or (args.engine == "auto" and codex_gen.is_available())

            produced_posts: list[dict[str, object]] = []
            for s in target_slots:
                slot_tag = s.value.split("_")[0].replace(":", "")
                post_id = f"post-{args.date}-{slot_tag}"
                pkg, qa_report, zh_dir = produce_carousel_with_qa_retry(
                    slot=s,
                    post_id=post_id,
                    scheduled_date_str=args.date,
                    output_base_dir=out_base,
                    use_codex_cli=use_codex,
                    codex_generator=codex_gen,
                )
                repo.upsert_post(pkg)
                produced_posts.append(
                    {
                        "post_id": pkg.post_id,
                        "slot": pkg.slot.value,
                        "scheduled_at_taipei": pkg.scheduled_at_taipei,
                        "vi_title": pkg.vi_title,
                        "zh_tw_title": pkg.zh_tw_title,
                        "hashtags": pkg.hashtags,
                        "vi_media_dir": str(pkg.media_dir),
                        "zh_reference_media_dir": str(zh_dir),
                        "qa_passed": qa_report.passed,
                        "slide_count": qa_report.actual_count,
                        "engine_used": "chatgpt_codex_cli" if use_codex else "procedural_mock",
                        "status": pkg.status.value,
                    }
                )

            summary = {
                "action": "produce-daily",
                "target_date": args.date,
                "engine_used": "chatgpt_codex_cli" if use_codex else "procedural_mock",
                "posts_produced": len(produced_posts),
                "posts": produced_posts,
            }
            print(redact_sensitive(json.dumps(summary, ensure_ascii=False, indent=2)))
            return 0

        if args.command == "sync-notion":
            slot_map = {
                "07:00": [ContentSlot.MORNING_0700],
                "11:30": [ContentSlot.NOON_1130],
                "18:00": [ContentSlot.EVENING_1800],
                "all": [
                    ContentSlot.MORNING_0700,
                    ContentSlot.NOON_1130,
                    ContentSlot.EVENING_1800,
                ],
            }
            target_slots = slot_map[args.slot]
            out_base = Path(args.output_dir) / args.date
            repo = PostStateRepository(settings.sqlite_db_path)
            sync_service = NotionSyncService(settings=settings)
            selected_model = args.codex_model or settings.codex_model
            codex_gen = ChatGPTCodexCliCarouselGenerator(model=selected_model)
            use_codex = args.engine == "codex" or (args.engine == "auto" and codex_gen.is_available())

            sync_results: list[dict[str, object]] = []
            for s in target_slots:
                slot_tag = s.value.split("_")[0].replace(":", "")
                post_id = f"post-{args.date}-{slot_tag}"
                pkg, _, zh_dir = produce_carousel_with_qa_retry(
                    slot=s,
                    post_id=post_id,
                    scheduled_date_str=args.date,
                    output_base_dir=out_base,
                    use_codex_cli=use_codex,
                    codex_generator=codex_gen,
                )
                res = sync_service.sync_post_to_notion(pkg, zh_media_dir=zh_dir)
                repo.upsert_post(pkg)
                sync_results.append(res.model_dump())

            output = {
                "action": "sync-notion",
                "target_date": args.date,
                "engine_used": "chatgpt_codex_cli" if use_codex else "procedural_mock",
                "synced_count": len(sync_results),
                "results": sync_results,
            }
            print(redact_sensitive(json.dumps(output, ensure_ascii=False, indent=2)))
            return 0

        if args.command == "scheduler":
            from datetime import UTC, datetime

            from app.scheduler import discard_overdue, format_plan, reschedule_overdue, tick

            now = datetime.now(UTC)
            if args.action == "reschedule-overdue":
                repo = PostStateRepository(settings.sqlite_db_path)
                ids = [args.account] if args.account else [a.account_id for a in repo.list_accounts()]
                lines = [line for aid in ids for line in reschedule_overdue(repo, aid, now)]
                print("\n".join(lines) or "沒有過期的貼文需要重新排程")
                return 0
            if args.action == "copy-research":
                from app.copywriting import run_copy_research

                repo = PostStateRepository(settings.sqlite_db_path)
                for acc in repo.list_accounts():
                    if args.account and acc.account_id != args.account:
                        continue
                    print(f"{acc.handle}：{run_copy_research(repo, settings, acc.account_id, repo.get_market_profile(acc.account_id))}")
                return 0
            if args.action == "suggest-times":
                from app.timing import apply_suggestion, suggest_slot_times

                repo = PostStateRepository(settings.sqlite_db_path)
                obs = repo.list_post_observations(include_mock=False)
                for acc in repo.list_accounts():
                    if args.account and acc.account_id != args.account:
                        continue
                    market = repo.get_market_profile(acc.account_id)
                    advice = suggest_slot_times(market, repo.list_posts(account_id=acc.account_id), obs)
                    print(f"{acc.handle}")
                    for a in advice:
                        print(f"  {a.track}：{a.current} → {a.suggested}（{a.reason}，分數 {a.score}）")
                    if args.apply:
                        repo.save_market_profile(acc.account_id, apply_suggestion(market, advice))
                        print("  已套用")
                return 0
            if args.action == "discard-overdue":
                repo = PostStateRepository(settings.sqlite_db_path)
                ids = [args.account] if args.account else [a.account_id for a in repo.list_accounts()]
                gone = [pid for aid in ids for pid in discard_overdue(repo, aid, now)]
                print(f"已作廢 {len(gone)} 篇：" + "、".join(gone) if gone else "沒有過期的貼文")
                return 0
            res = tick(
                PostStateRepository(settings.sqlite_db_path), settings, Path.cwd(),
                now_utc=now, dry_run=args.dry_run, account_id=args.account,
            )  # fmt: skip
            if args.dry_run:
                lines = format_plan(res.planned, now) or ["沒有啟用自動排程的帳號"]
                print("\n".join(lines))
            elif res.skipped_reason:
                print(f"略過：{res.skipped_reason}")
            else:
                print(redact_sensitive(f"完成 {len(res.done)} 項，失敗 {len(res.failed)} 項"))
                for line in [*res.done, *res.failed]:
                    print(redact_sensitive(f"  {line}"))
            return 1 if res.failed and not args.dry_run else 0

        if args.command == "gui":
            run_server(host=args.host, port=args.port, settings=settings)
            return 0

        if args.command == "analytics-report":
            repo = PostStateRepository(settings.sqlite_db_path)
            if args.mode == "mock":
                obs_list = build_mock_observations_fixture()
                for o in obs_list:
                    repo.upsert_post_observation(o)
            elif args.mode == "json":
                if not args.input_json:
                    raise AutotokSystemError(
                        "使用 --mode json 時必須提供 --input-json 路徑",
                        code="MISSING_INPUT_JSON",
                    )
                obs_list = load_observations_from_json(Path(args.input_json))
                for o in obs_list:
                    repo.upsert_post_observation(o)
            else:
                obs_list = repo.list_post_observations(include_mock=True)

            agent = AnalyticsAgent()
            proposal = agent.generate_weekly_optimization_proposal(obs_list)
            md_report = agent.render_markdown_report(proposal)

            out_md_path = Path(args.output_md)
            out_md_path.parent.mkdir(parents=True, exist_ok=True)
            out_md_path.write_text(md_report, encoding="utf-8")

            summary = {
                "action": "analytics-report",
                "mode": args.mode,
                "observations_analyzed": len(obs_list),
                "output_markdown_path": str(out_md_path),
                "proposal": json.loads(proposal.model_dump_json()),
            }
            print(redact_sensitive(json.dumps(summary, ensure_ascii=False, indent=2)))
            return 0

    except AutotokSystemError as exc:
        err_payload = {
            "error_code": exc.code,
            "message": str(exc),
        }
        print(redact_sensitive(json.dumps(err_payload, ensure_ascii=False, indent=2)), file=sys.stderr)
        return 2

    return 0


def _package_from_existing_dir(media_dir: Path, post_id: str):
    """從既有目錄載入並包裝為 CarouselPostPackage（不覆寫既有圖片檔案）。"""
    from app.media import DEFAULT_MOCK_SLIDES
    from app.models import CarouselPostPackage, ContentSlot, PostStatus, SlideItem

    slides = [
        SlideItem(
            index=i,
            vi_text=DEFAULT_MOCK_SLIDES[i - 1][0],
            zh_tw_translation=DEFAULT_MOCK_SLIDES[i - 1][1],
            image_path=(media_dir / f"slide_{i:02d}.jpg").resolve(),
        )
        for i in range(1, 7)
    ]
    return CarouselPostPackage(
        post_id=post_id,
        slot=ContentSlot.NOON_1130,
        scheduled_at_taipei="2026-10-21T11:30:00+08:00",
        vi_title="[MOCK] 6 điều người Việt mới sang Đài Loan cần biết",
        zh_tw_title="【測試樣本】剛到台灣的越南朋友必知的 6 件事",
        vi_caption=(
            "[TEST/MOCK] Tổng hợp 6 kinh nghiệm sống tại Đài Loan dành cho người Việt mới sang. "
            "Lưu lại để dùng ngay khi cần nhé!"
        ),
        zh_tw_caption="【測試樣本】為剛到台灣的越南朋友整理 6 個台灣生活實用經驗，先收藏起來隨時查看！",
        hashtags=[
            "#nguoiVietODaiLoan",
            "#cuocSongDaiLoan",
            "#amThucDaiLoan",
            "#congDongNguoiViet",
            "#carryvietnamtw",
        ],
        slides=slides,
        media_dir=media_dir.resolve(),
        is_mock=True,
        status=PostStatus.READY,
    )


if __name__ == "__main__":
    raise SystemExit(main())
