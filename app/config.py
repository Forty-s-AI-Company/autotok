"""設定管理與敏感資訊遮罩工具。

使用 Pydantic Settings 讀取環境變數，並提供日誌遮罩（Log Redaction）防止憑證外洩。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

AdapterName = Literal["mock", "official_api", "autotok_candidate", "manual_export"]

SENSITIVE_PATTERNS = [
    re.compile(r"(sessionid|access_token|client_secret|notion_token|secret_[a-z_]+)\s*[:=]\s*([^\s,;\"']+)", re.IGNORECASE),
    re.compile(r"(Bearer\s+)([A-Za-z0-9\-._~+/]+=*)", re.IGNORECASE),
    re.compile(r"(vercel_blob_rw)_[A-Za-z0-9_]+"),
]


def redact_sensitive(text: str) -> str:
    """將文字中的 Token、Session ID 與 Secret 遮罩為 [REDACTED]，防止寫入日誌或終端機。"""
    result = text
    for pattern in SENSITIVE_PATTERNS:
        result = pattern.sub(r"\1=[REDACTED]", result)
    return result


class AppSettings(BaseSettings):
    """應用程式全域設定（支援 .env 與環境變數覆寫）。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = Field(default="development", alias="APP_ENV")
    timezone: str = Field(default="Asia/Taipei", alias="TIMEZONE")
    sqlite_db_path: Path = Field(default=Path("data/autotok_state.db"), alias="SQLITE_DB_PATH")
    export_base_dir: Path = Field(default=Path("artifacts/manual_exports"), alias="EXPORT_BASE_DIR")

    allow_live_publish: bool = Field(default=False, alias="ALLOW_LIVE_PUBLISH")
    default_uploader_adapter: AdapterName = Field(default="mock", alias="DEFAULT_UPLOADER_ADAPTER")

    # TikTok Official API
    tiktok_client_key: str = Field(default="", alias="TIKTOK_CLIENT_KEY")
    tiktok_client_secret: str = Field(default="", alias="TIKTOK_CLIENT_SECRET")
    tiktok_access_token: str = Field(default="", alias="TIKTOK_ACCESS_TOKEN")
    tiktok_verified_image_url_prefix: str = Field(
        default="", alias="TIKTOK_VERIFIED_IMAGE_URL_PREFIX"
    )
    tiktok_app_audited: bool = Field(default=False, alias="TIKTOK_APP_AUDITED")
    # direct：直接發布（未審核只能僅自己可見）；inbox：傳到 TikTok 收件匣草稿，由使用者在 App 內按下發布與選隱私
    tiktok_post_mode: Literal["direct", "inbox"] = Field(default="direct", alias="TIKTOK_POST_MODE")
    # 圖片託管：發布時把圖片複製到這個資料夾，由使用者負責把它發佈到已驗證的網域（對應 TIKTOK_VERIFIED_IMAGE_URL_PREFIX）
    image_host_sync_dir: str = Field(default="", alias="IMAGE_HOST_SYNC_DIR")
    # 同步資料夾位在靜態站的 git repo 內時，發布前自動 commit、push 並等圖片網址上線（push 的分支需是部署用分支）
    image_host_git_push: bool = Field(default=False, alias="IMAGE_HOST_GIT_PUSH")
    image_host_git_branch: str = Field(default="main", alias="IMAGE_HOST_GIT_BRANCH")
    # 設為 true 改用 Vercel Blob 託管（不進 git）：TIKTOK_VERIFIED_IMAGE_URL_PREFIX 要指向網站的 /blob 代理
    image_host_blob: bool = Field(default=False, alias="IMAGE_HOST_BLOB")
    blob_read_write_token: str = Field(default="", alias="BLOB_READ_WRITE_TOKEN")
    # 需與 TikTok Developer Portal 登記的 Redirect URI 完全一致（localhost 是否被接受尚未實測）
    tiktok_redirect_uri: str = Field(
        default="http://127.0.0.1:31026/tiktok/oauth/callback", alias="TIKTOK_REDIRECT_URI"
    )

    # ChatGPT / Codex CLI 模型設定（預設使用高性價比主力模型 gpt-6-sol）
    codex_model: str = Field(default="gpt-6-sol", alias="CODEX_MODEL")
    codex_bin: str = Field(default="", alias="CODEX_BIN")
    # 生圖時 Codex 的沙盒：workspace-write 只能寫輸出資料夾；danger-full-access 擁有完整檔案與網路權限
    codex_image_sandbox: str = Field(default="workspace-write", alias="CODEX_IMAGE_SANDBOX")
    # overlay：AI 只生沒有文字的照片，文字由程式用固定版型疊上（文字一定正確、版型一致、生圖次數減半）
    # model：沿用舊做法，由生圖模型直接把文字畫進圖片
    text_render_mode: Literal["overlay", "model"] = Field(default="overlay", alias="TEXT_RENDER_MODE")

    # 研究 provider（皆為選配；沒有金鑰時對應來源在介面顯示停用）
    anthropic_api_key: str = Field(default="", alias="ANTHROPIC_API_KEY")
    anthropic_model: str = Field(default="claude-sonnet-5-5", alias="ANTHROPIC_MODEL")
    apify_token: str = Field(default="", alias="APIFY_TOKEN")

    # Notion (Phase 2/4 整合預留)
    notion_token: str = Field(default="", alias="NOTION_TOKEN")
    notion_database_id: str = Field(
        default="f1bc34396f154e62bca90c9deea19d7a", alias="NOTION_DATABASE_ID"
    )
    notion_client_id: str = Field(default="", alias="NOTION_CLIENT_ID")
    notion_client_secret: str = Field(default="", alias="NOTION_CLIENT_SECRET")
    notion_redirect_uri: str = Field(
        default="http://127.0.0.1:31026/notion/oauth/callback", alias="NOTION_REDIRECT_URI"
    )
    notion_data_source_id: str = Field(
        default="4d575a73-4f98-4ff6-b3f8-da68c40c7125", alias="NOTION_DATA_SOURCE_ID"
    )

    def safe_summary(self) -> dict[str, object]:
        """傳回已遮罩敏感欄位的設定摘要，供報表與除錯使用。"""
        return {
            "app_env": self.app_env,
            "timezone": self.timezone,
            "sqlite_db_path": str(self.sqlite_db_path),
            "export_base_dir": str(self.export_base_dir),
            "allow_live_publish": self.allow_live_publish,
            "default_uploader_adapter": self.default_uploader_adapter,
            "has_tiktok_client_key": bool(self.tiktok_client_key.strip()),
            "has_tiktok_access_token": bool(self.tiktok_access_token.strip()),
            "tiktok_verified_image_url_prefix": self.tiktok_verified_image_url_prefix,
            "tiktok_app_audited": self.tiktok_app_audited,
            "codex_model": self.codex_model,
            "codex_bin": self.codex_bin,
            "has_anthropic_api_key": bool(self.anthropic_api_key.strip()),
            "has_apify_token": bool(self.apify_token.strip()),
            "has_notion_token": bool(self.notion_token.strip()),
            "has_notion_oauth": bool(self.notion_client_id.strip() and self.notion_client_secret.strip()),
        }
