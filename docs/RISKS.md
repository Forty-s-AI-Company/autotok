# 風險管理與限制登錄表（RISKS.md）

> 依據 [`MASTER_SPEC.md`](MASTER_SPEC.md) 第 8、9、13、14 節整理。

---

| 風險編號 | 風險類別 | 風險描述與實證依據 | 嚴重度 | 緩解策略與系統設計對策 |
|---|---|---|---|---|
| **R-01** | **非官方工具限制與風控** | `makiisthenes/TiktokAutoUploader` (`autotok`) **不支援照片輪播**（僅支援 MP4 影片，見 Issue #70 與 `autotok/uploader.py`），且透過非官方網頁端 `X-Bogus` 簽章與 Session Cookie 操作，曾有社群回報畫質降低或帳號受限（Issue #78, #109）。 | 高 | 在 [`app/adapters.py`](../app/adapters.py) 將 `autotok_candidate` 明確封鎖並拋出 `UnsupportedFeatureError`；不採用非官方 Cookie 破解或偽裝上傳照片。 |
| **R-02** | **官方 API 未審核僅限私密發布 (`SELF_ONLY`)** | TikTok Content Posting API (`POST /v2/post/publish/content/init/`) 雖原生支援 6 張 JPEG 輪播（`media_type="PHOTO"`），但未通過官方 App Audit 前，`DIRECT_POST` 僅能發布為 `SELF_ONLY`（私人可見），無法直接設為 `PUBLIC_TO_EVERYONE`。 | 高 | 1. 採 `post_mode="MEDIA_UPLOAD"`（收件匣草稿，使用者在 App 內按發布），目前用 Sandbox client key 即可運作。<br>2. 正式版審核已退件兩次（2026-10-26、2026-11-27），而且 [App Review Guidelines](https://developers.tiktok.com/doc/app-review-guidelines) 寫明「Apps must not be for private or personal use」；只發自己帳號的工具很難通過，見 ADR-010。 |
| **R-03** | **官方 API 圖片 URL 網域驗證要求** | 官方 API 的照片上傳僅支援 `source="PULL_FROM_URL"`，且所有圖片 URL 必須位於已在 TikTok Developer Portal 完成 Domain Verification（DNS TXT 或路徑前綴驗證）之 HTTPS 網域。 | 中 | 根網域 `carry-digital-nomad.in.net` 已在 Production 驗證。圖片託管有兩種：git push 到本 repo 的 `public/media`（目前使用），或 Vercel Blob 經網站 `/blob` 代理（建議改用），見 ADR-009 與 R-10。 |
| **R-04** | **GitHub Actions Cron 延遲與無狀態特性**（已由 ADR-006 改為本機排程，保留作紀錄） | GitHub Actions `schedule` 不保證準點（尖峰時段可能延遲 5–30 分鐘），且每次 Runner 皆為全新臨時環境（ephemeral），本地 SQLite 無法跨次或跨 Windows 備援機保存狀態。 | 中 | 1. 內容生成提前於前一日 `20:00` (`Asia/Taipei`) 完成並寫入持久化儲存。<br>2. Phase 4 將 [`PostStateRepository`](../app/state.py) 背後的儲存替換為雲端共享資料庫（或 Notion 原子狀態欄位），搭配 `acquire_publish_lock` 防止雲端與 Windows 重複發文。 |
| **R-05** | **開源授權感染風險 (`AGPL-3.0`)** | `makiisthenes/TiktokAutoUploader` 採用 `AGPL-3.0` 授權，若直接複製修改其程式碼並透過網路提供服務，將觸發 AGPL 強制開源義務。 | 中 | 本專案完全獨立撰寫，未複製或依賴 `autotok` 套件，保持私有專案授權純淨。 |
| **R-06** | **憑證與個資外洩風險** | 若將 TikTok OAuth Token、Notion Token 或 Session Cookie 寫入 Git、CI Logs 或 GitHub Actions Artifacts，將導致帳號被盜用。 | 高 | 已建立 [`.gitignore`](../.gitignore) 與 [`app/config.py`](../app/config.py) 的 `redact_sensitive` 日誌遮罩；CI 工作流禁止將任何含憑證檔案上傳為公開 Artifact。注意 GitHub repo 是公開的。 |
| **R-07** | **本機操作台被其他網頁呼叫** | 任何網頁都能對 `127.0.0.1` 發請求，若沒有防護可能消耗生圖額度或寫入 Notion。 | 高 | 只接受本機 Host、寫入請求要帶每次啟動隨機 token 並檢查 Origin（`app/web/security.py`）。 |
| **R-08** | **研究資料不完整或不可信** | 網路搜尋與手動匯入不一定有完整的觀看、互動、粉絲數；付費第三方資料源可能違反 TikTok 服務條款。 | 中 | 缺值一律保留為空（不當 0）、標示證據等級；第三方資料源預設關閉，由使用者自行評估風險。 |
| **R-09** | **文案引擎產出不實或違規內容** | 涉及簽證、居留、薪資、匯款的題材可能產出無依據或承諾性的說法。 | 高 | 產出後做合規檢查（共用規則＋帳號的合規提醒），敏感題材標示「需合規審核」，嚴重者拒絕。 |
| **R-10** | **發過的圖片永久留在公開 repo** | git 圖片託管把每篇圖片 commit 進公開的 GitHub repo，清理只刪檔案，git 歷史永久保留，任何人都能下載；到 2026-12 已有 43 筆 `chore(media)` commit。 | 高 | 2026-12-05 起改用 Vercel Blob 託管（`IMAGE_HOST_BLOB=true`，不進 git），並經使用者同意改寫 git 歷史移除 `public/media`。GitHub 上舊 commit 的快取或別人先前的 fork 仍可能留有副本。 |
| **R-11** | **git 託管把未完成的程式一起部署** | 發布時 `git push origin main` 會連同本機所有未推送的 commit 一起推上線。 | 中 | 推送圖片前先 `git fetch`，本機有未推送的 commit 就停下來、不通知 TikTok（`IMAGE_HOST_UNPUSHED`）。 |
| **R-12** | **收件匣草稿卡住整個排程** | 收件匣模式一次只送一篇；使用者沒按「標記為已發布」時後面全部錯過時段（2026-11 累積 40 篇過期）。 | 中 | 錯過的貼文自動順延到同內容線的下一個空檔，被佔用的時段不再製作新貼文；內容庫有「重新排程過期貼文」與「作廢過期貼文」。 |
| **R-13** | **題目供給追不上消耗** | 每天 3 篇時研究案例很快用完（2026-10-28 至 11-26 有 200 次「挑不到題目」）。 | 中 | 可在排程設定減少每天篇數；研究頁可加手動題目點子（優先使用）；新題目用完時，30 天前用過的舊題目換新切角重做。 |
| **R-14** | **生圖模型把文字畫錯** | 舊做法由生圖模型直接畫越南文與中文，聲調或錯字無法自動檢查。 | 中 | `TEXT_RENDER_MODE=overlay`（預設）：AI 只生無字照片，文字由 `app/layout.py` 以系統字型排版，文字一定正確。 |
| **R-15** | **依賴 ChatGPT／Codex 訂閱額度** | 文案、研究、生圖都走 Codex CLI，沒有用量統計；額度或條款變動會讓整條流程停擺。 | 中 | 文案有 Anthropic API 備援；overlay 模式每頁只生一張照片（舊做法每頁兩張），用量減半。用量統計尚未實作。 |
| **R-16** | **公開網頁版被濫用** | 網頁版開放任何 TikTok 帳號登入上傳照片，可能被當成免費圖床或上傳違規內容。 | 中 | 上傳必須先用 TikTok 登入且只接受本站 Origin；只收 JPEG、每張 ≤4 MB、每批 ≤35 張；隨機資料夾名稱；TikTok 收到即刪、每日清掉 24 小時前的；服務條款禁止違規內容。 |
