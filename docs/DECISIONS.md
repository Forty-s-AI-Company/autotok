# 架構決策紀錄（DECISIONS.md）

> 記錄本專案關鍵技術與架構決策（Architecture Decision Records, ADR）。

---

## ADR-001：不採用 `makiisthenes/TiktokAutoUploader` 作為六張照片輪播上傳引擎

- **日期**：2026-10-20
- **狀態**：已採納（Accepted）
- **背景**：[`MASTER_SPEC.md`](MASTER_SPEC.md) 要求於第一階段驗證 `makiisthenes/TiktokAutoUploader`（`autotok`）是否支援六張獨立 JPEG 照片輪播發布。
- **決策依據（事實證據）**：
  1. 審閱該儲存庫最新 `main` 分支（v2.1.0, commit `0f7615589ca30677901ffdd8940c40697aac2e32`）之 [`autotok/cli.py`](https://github.com/makiisthenes/TiktokAutoUploader/blob/0f7615589ca30677901ffdd8940c40697aac2e32/autotok/cli.py) 與 [`autotok/uploader.py`](https://github.com/makiisthenes/TiktokAutoUploader/blob/0f7615589ca30677901ffdd8940c40697aac2e32/autotok/uploader.py)，其上傳參數僅接受 `-v / --video` 或 `-yt / --youtube`，且在 `_transfer` 與 `_payload` 硬編碼 `FileType=video`、`/api/v1/video/upload/auth/` 與 `video_id`。
  2. 在 [GitHub Issue #70 ("Can I use this tool to upload photos to TikTok?")](https://github.com/makiisthenes/TiktokAutoUploader/issues/70) 中，專案作者 `makiisthenes` 明確回覆：「*I have not supported photos in this repository, it only supports videos mp4*」。
  3. 該專案採用 `AGPL-3.0` 授權，且依賴網頁端 `sessionid` cookie 與 `X-Bogus` 簽章，違反本專案「不規避風控、保護 `@carry.vietnam.tw` 帳號安全」原則。
- **決策**：不將 `autotok` 納入依賴；在 [`app/adapters.py`](../app/adapters.py) 中將 `AutotokCandidateAdapter` 實作為明確拋出 `UnsupportedFeatureError`，防止誤用。

---

## ADR-002：採用 `UploaderAdapter` 策略模式，結合官方 Content Posting API 與半自動匯出備案

- **日期**：2026-10-20
- **狀態**：已採納（Accepted）
- **背景**：TikTok 官方 Content Posting API (`POST /v2/post/publish/content/init/`) 原生支援 `media_type="PHOTO"`（最多 35 張 JPEG），但要求：
  1. 圖片必須透過已通過網域驗證（Domain Verification）的 HTTPS URL（`PULL_FROM_URL`）提供。
  2. 未通過 TikTok App Audit 前，`DIRECT_POST` 僅能發布為 `SELF_ONLY`（私人可見），或使用 `MEDIA_UPLOAD` 將圖片傳送至創作者手機 TikTok App 草稿／收件匣。
- **決策**：
  - 定義統一抽象介面 [`UploaderAdapter`](../app/adapters.py)，內建四個可替換實作：
    1. `official_api`：支援官方 `PHOTO` 結構之 `DIRECT_POST` 與 `MEDIA_UPLOAD`，並具備嚴格的 `ALLOW_LIVE_PUBLISH` 與 Audit 狀態檢查。
    2. `manual_export`：將通過品質驗證的 6 張 1080×1350 JPEG、越南文標題/內文、5 個 Hashtag 與繁體中文對照匯出為標準內容包，確保在官方 Audit 審核期間仍可每日穩定產出與半自動發布。
    3. `mock`：供本機測試與 CI 驗證。
    4. `autotok_candidate`：明確回報 `UNSUPPORTED_FEATURE`。

---

## ADR-003：Python 開發環境強制使用 `uv` + `.venv`（Python 3.12）

- **日期**：2026-10-20
- **狀態**：已採納（Accepted）
- **背景**：macOS 系統內建 `/usr/bin/python3` 為舊版 Python 3.8.2，且使用者全域規則嚴格要求使用 `uv` 與 `.venv` 建立環境，禁止污染 base 環境或單獨使用 `pip`。
- **決策**：統一使用 `uv python install 3.12` 與 `uv sync` 建立專案專屬 `.venv`（CPython 3.12.15），所有指令皆透過 `uv run ...` 執行。

---

## ADR-004：操作台改為 FastAPI + Jinja + htmx

- **日期**：2026-10-20
- **狀態**：已採納
- **背景**：舊版 `app/gui.py` 是 1858 行 Python f-string 拼出的 HTML／CSS／JS，無法維護，也沒有安全防護。
- **決策**：後端 FastAPI，頁面用 Jinja 模板，局部更新用 htmx（內建於 `app/web/static`，不走 CDN），樣式為單一 CSS token 檔。不採 React／Vite，避免 Windows 備援機多一道 Node 建置。
- **後果**：新增頁面是新增一個 route 與一個模板；互動靠伺服器回傳片段與 `HX-Trigger` 事件。

## ADR-005：每個帳號各自的市場設定與外部綁定

- **日期**：2026-10-20
- **狀態**：已採納
- **決策**：`MarketProfile` 存於 `account_settings`；Notion 與 TikTok 綁定各有自己的表；Token 存金鑰圈，SQLite 只存參照。沒有帳號專屬 Token 時，預設帳號可退回 `.env` 的全域 Notion Token，畫面會標示。
- **後果**：移除早期植入的兩個示範帳號（沒有貼文時才刪）。

## ADR-006：本機為主，雲端只跑測試與 dry-run

- **日期**：2026-10-20
- **狀態**：已採納
- **背景**：GitHub Actions runner 是臨時環境，無法共用本機 SQLite，原先「雲端優先、本機備援」的設計互相矛盾。
- **決策**：操作台與狀態在本機。要啟用雲端排程，需先把狀態搬到共享資料庫並用 `acquire_publish_lock` 防重發。

## ADR-007：內容由文案引擎產生，不再使用寫死文案

- **日期**：2026-10-20
- **狀態**：已採納
- **決策**：逐頁文案由 `EditorialProvider` 依選題與帳號 MarketProfile 產生，經 pydantic 與合規檢查後才進生圖。引擎不可用時回報錯誤，不退回固定文案。舊的固定文案只留給「模擬」流程與測試。
- **同類原則**：研究與成效沒有真實資料時顯示空狀態；模擬資料必須標示。

## ADR-008：收件匣草稿模式＋錯過時段自動順延

- **日期**：2026-12-05
- **狀態**：已採納
- **背景**：未通過審核的 App 直接發布只能 `SELF_ONLY`。收件匣模式（`MEDIA_UPLOAD`）可用，但 TikTok 不回報使用者是否已發布，而且通知只打開最舊的草稿，所以一次只送一篇。這讓一篇沒標記就卡住後面所有貼文。
- **決策**：維持一次一篇；錯過發文時間 2 小時的貼文不再標「已錯過」，改排到同內容線下一個沒有貼文的時段（sync_log 寫 `rescheduled` 標記），該時段不再製作新貼文。每天篇數改成可設定（`MarketProfile.active_slots`）。自動製作有風險提醒時先停在「待審稿」（`review_mode`）。

## ADR-009：圖片託管改用 Vercel Blob（可選），git 託管加防呆

- **日期**：2026-12-05
- **狀態**：已採納（2026-12-05 建立 Blob store `autotok-media`（hkg1、public）並切換）
- **背景**：git 託管把圖片永久留在公開 repo 的歷史，每篇部署兩次，而且會把本機未推送的 commit 一起推上線。
- **決策**：新增 `VercelBlobImageHost`（`IMAGE_HOST_BLOB=true`）。TikTok 只接受已驗證網域，所以網址是 `https://autotok.carry-digital-nomad.in.net/blob/<post_id>/slide_NN.jpg`（沿用已實測過的子網域），由 `api/index.py` 代理到 Blob（只允許這個檔名格式）。git 託管保留，但推送前檢查本機沒有其他未推送的 commit。

## ADR-010：暫停 TikTok 正式版審核

- **日期**：2026-12-05
- **狀態**：已採納
- **背景**：審核規範禁止「private or personal use」的 App，並把「幫自己團隊帳號上傳內容的工具」列為不合格例子；本專案正是這個用途。日常發文已用 Sandbox client key 的收件匣模式運作。
- **決策**：不再為了審核修改網站或說法。只有要做成給其他創作者使用的產品時才重新申請，屆時要重新定位產品。
- **後續**：2026-12-05 依使用者要求重新送審。第三次退件（11-27）的兩個原因已修正：App 圖示與網站 logo、favicon 逐像素一致；網站網址是完整產品網站（不是登入頁），頁尾有隱私權政策與服務條款。送審說明照實寫明是自家帳號使用的內部工具，所以仍可能因「private or personal use」被退。日常發文不受影響（用 Sandbox 收件匣模式）。

## ADR-011：圖片文字改由程式排版（推翻 ADR-007 後「生圖模型直接畫字」的做法）

- **日期**：2026-12-05
- **狀態**：已採納
- **背景**：規格 §6 原本要求「生圖與排版分離」，後來改由 Codex `image_gen` 直接畫字，文字正確性無法檢查，版型每篇不同，文案問題也會白白重畫圖片。
- **決策**：`TEXT_RENDER_MODE=overlay`（預設）：Codex 只生無字照片（每頁一張，兩種語言共用），`app/layout.py` 用固定版型排字。品質檢查分開：照片單調或構圖重複只重畫那一頁；文案問題直接判定未通過，不重畫。封面另有 2 個標題候選，在製作頁一鍵換上（只重排字）。`model` 模式保留給舊做法。

## ADR-012：主機改為 Windows；網站改名 Carry Studio

- **日期**：2026-12-05（補記）
- **狀態**：已採納
- **決策**：排程由 Windows 工作排程器每 10 分鐘執行 `scripts/windows/run_tick.ps1`。網站與 TikTok App 名稱為 Carry Studio，網域 `studio.carry-digital-nomad.in.net`。授權回呼由 Vercel（`api/index.py`）轉回本機 `127.0.0.1:31026`。

## ADR-013：發文時段由演算法決定；過期貼文作廢

- **日期**：2026-12-05
- **狀態**：已採納
- **背景**：原本固定 07:00／11:30／18:00，沒有依據；收件匣卡住期間累積 40 篇過期貼文，內容可能已經過時。
- **決策**：
  1. `app/timing.py`：受眾活躍曲線（在台越南受眾的作息推估）× 主題加權（家庭與情緒偏睡前、生活實用偏午休、成長偏下班後）× 實際觀看數換算的倍數（經驗貝氏收縮，每時段先假設 3 篇普通表現），看發文後 3 小時的加權活躍度，三篇至少間隔 2.5 小時。排程設定頁有「套用建議時段」，CLI `scheduler suggest-times --apply`。首次套用：生活與文化 12:00、創作與成長 18:30、家庭與情緒 21:00。
  2. 新增 `PostStatus.DISCARDED`（已作廢）：不發布、不佔時段。內容庫有單篇「作廢」與「作廢過期貼文」，CLI `scheduler discard-overdue`。2026-12-05 作廢 3 篇收件匣草稿與 40 篇過期貼文。
- **限制**：活躍曲線是經驗推估，不是量測資料；要在內容庫持續記錄觀看數，演算法才會越來越準。收件匣模式的實際公開時間是使用者在 App 按發布的時間。

## ADR-014：網站改為公開的網頁版工具（推翻 ADR-010 的「暫停審核」）

- **日期**：2026-12-05
- **狀態**：已採納
- **背景**：TikTok 審核規範不接受「private or personal use」的 App。使用者決定讓 Carry Studio 給大眾註冊使用；只改說明而不改產品會是對 TikTok 不實陳述，所以先把網站做成真的能公開使用。
- **決策**：`studio.carry-digital-nomad.in.net/studio` 是公開網頁版：任何人用 TikTok 登入（user.info.basic 顯示名稱與頭像）→ 上傳 1–35 張照片（瀏覽器端縮到 1080×1920 內的 JPEG）→ 標題與說明 → 送到自己的收件匣草稿（video.upload、MEDIA_UPLOAD、PULL_FROM_URL 經本站 `/blob/` 代理）。
  - token 只放在瀏覽器 HttpOnly Cookie（1 小時），伺服器不存帳號資料；寫入類請求檢查 Origin。
  - 照片暫存在 Blob `media/w-<隨機批次>/`，查到 TikTok 已收到就刪；每日 Vercel Cron（`/api/cron/cleanup`，`CRON_SECRET`）刪掉超過 24 小時的。本機排程的 `media/post-…` 不受影響。
  - 首頁、隱私權政策、服務條款改寫為公開服務。本機自動排程（操作台）仍是團隊自用，不對外。
- **限制**：正式版通過前只有 Sandbox 目標使用者能登入。
- **送審**：2026-12-05 實測（登入、上傳 6 張、收件匣收到、暫存照片自動刪除）後，撤回前一次送審，描述改為公開網頁工具、換上新示範影片 `artifacts/carry_studio_demo_public.mp4`（`scripts/build_demo_video.py`，全部是實際操作截圖），重新送審。

## ADR-015：主題活動與文案手法庫

- **日期**：2026-12-05
- **狀態**：已採納
- **主題活動**（`app/campaigns.py`，研究頁「主題活動」）：指定主題、方向（可空白）、時段（可多選）與持續時間（7 天、30 天、永久直到刪除）、開始日期。期間這些時段的自動製作改用活動主題（優先於題目點子與研究案例）；每篇由文案引擎在主題下自選一個子題目，並避開這個活動已經做過的子題目（最多記 60 個）。同一時段多個活動重疊時用最新建立的。可停止或刪除。存在 `app_settings` 的 `campaigns:<account_id>`。
- **文案手法庫**（`app/copywriting.py`，研究頁「文案手法庫」，CLI `scheduler copy-research`）：每 7 天跟著每日研究跑一次網搜文案研究（鉤子、標題與貼文結構、CTA、hashtag、該避免的寫法），連同本帳號成效（內容庫記錄的觀看數 → 每個 hashtag 的平均觀看倍數、最好與最差的標題）交給 LLM 在目前手法庫上合併成新版本（保留有效、淘汰過時、加入新的）。每篇文案提示詞帶入手法庫，依日期＋時段輪流指定優先試的鉤子；hashtag 依「1–2 廣泛＋2 小眾或社群＋1 主題專屬」從建議池挑，成效好的優先、差的少用。存在 `copy_playbook:<account_id>`，上一版在 `copy_playbook_prev:<account_id>`。
- **著作權**：只保存手法與自己改寫的示範句，不保存他人原文。
- **限制**：TikTok 數據要靠網搜看到的公開頁面，數字可能不齊；本帳號成效要使用者在內容庫手動記錄觀看數才會有。

## ADR-016：一次申請直接發布與成效讀取（取代 Metricool）

- **日期**：2026-12-05
- **狀態**：已送審
- **背景**：使用者要用這套系統取代 Metricool：時間到自動公開發文、自動抓成效。前一版送審只申請 `video.upload`（送草稿），通過後仍不能自動公開發文。
- **決策**：撤回送審，一次申請 `user.info.basic`、`video.upload`、`video.publish`（Direct Post）、`user.info.stats`、`video.list`。
  - 網站 Studio 加「直接發布」：顯示 creator_info 的帳號、隱私從 TikTok 提供的選項選（不給預設，未選不能發）、留言、加音樂、商業內容揭露（品牌合作不能設私人）、同意條款文字。
  - 網站「My posts」：帳號統計與自己公開貼文的觀看、讚、留言、分享（不保存）。
  - 本機 `app/metrics.py`：每日研究時抓成效，依發文 24h／3 天／7 天寫入成效紀錄；收件匣草稿卡住時每 30 分鐘查一次，已在 TikTok 公開就自動標記已發布。設定頁加「重新授權」。
- **限制**：審核前 TikTok 只允許直接發布到「私人帳號」（`unaudited_client_can_only_post_to_private_accounts`）；使用者不願把主帳號改私人，所以示範影片只呈現直接發布畫面與草稿上傳成功，並在送審說明註明。退件風險較高；之後若有私人測試帳號可補拍。
- **補拍（同日）**：使用者另開私人測試帳號 `carrytw.indonesia` 加入 Sandbox 目標使用者。網站實際直接發布成功（PUBLISH_COMPLETE，只有自己可見），示範影片 v4 全程用這個帳號錄（直接發布、收件匣草稿、My posts）。另依 Content Sharing Guidelines 補齊：揭露標示文字（Promotional content／Paid partnership）、未選揭露類型時的提示、品牌合作時「Only me」停用與提示、creator_info 回報無法發文時停下、錯誤碼改成易懂說明；封面圖載入失敗（私人帳號的封面 TikTok 回 403）改顯示替代框。撤回後以 v4 重新送審。
- **通過後要做**：`.env` 設 `TIKTOK_POST_MODE=direct`、`TIKTOK_APP_AUDITED=true`，排程設定開「自動發布」，操作台重新授權一次（拿到 `video.publish`）。
