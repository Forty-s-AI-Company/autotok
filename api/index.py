"""Vercel Serverless Function 入口點。

處理 TikTok OAuth 授權回呼、Token 交換，以及把照片輪播傳到 TikTok 收件匣草稿的測試（MEDIA_UPLOAD，不直接發布）。
"""

import hmac
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from html import escape as esc
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler

# Client Key 會出現在每個授權網址裡，不是機密；Client Secret 只從 Vercel 環境變數讀取，不寫進程式碼。
CLIENT_KEY = os.environ.get("TIKTOK_CLIENT_KEY", "sbaw5hpgnruu6rk1zy")
CLIENT_SECRET = os.environ.get("TIKTOK_CLIENT_SECRET", "")
REDIRECT_URI = "https://studio.carry-digital-nomad.in.net/api/auth/callback"
BASE_DOMAIN = "https://studio.carry-digital-nomad.in.net"
# 本機操作台（run.py）的授權回呼。TikTok 後台不收 localhost / 127.0.0.1，
# 所以登記公開的 /api/tiktok/callback，再由這裡把 code、state 轉回本機；目標固定，不接受外部指定。
LOCAL_TIKTOK_CALLBACK = "http://127.0.0.1:31026/tiktok/oauth/callback"

# 圖片改用 Vercel Blob 託管時，/blob/<post_id>/slide_NN.jpg 由這裡代理到 Blob 的公開網址（TikTok 只接受已驗證網域）
BLOB_PUBLIC_BASE_URL = os.environ.get("BLOB_PUBLIC_BASE_URL", "").rstrip("/")
BLOB_PATH_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}/slide_\d{2}\.jpg$")
STATE_COOKIE = "cs_oauth_state"
TOKEN_COOKIE = "cs_tt"

SLIDES = [
    f"{BASE_DOMAIN}/slides/slide_01.jpg",
    f"{BASE_DOMAIN}/slides/slide_02.jpg",
    f"{BASE_DOMAIN}/slides/slide_03.jpg",
    f"{BASE_DOMAIN}/slides/slide_04.jpg",
    f"{BASE_DOMAIN}/slides/slide_05.jpg",
    f"{BASE_DOMAIN}/slides/slide_06.jpg",
]


class handler(BaseHTTPRequestHandler):
    """處理 TikTok OAuth 與發布測試請求。"""

    def _send_html(self, status_code: int, html_content: str) -> None:
        self.send_response(status_code)
        self.send_header("Content-type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html_content.encode("utf-8"))

    def _cookie(self, name: str) -> str:
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except Exception:  # noqa: BLE001 壞掉的 Cookie 當作沒有
            return ""
        return jar[name].value if name in jar else ""

    def _proxy_blob(self, rel: str) -> None:
        """只代理 <post_id>/slide_NN.jpg，不能當成任意網址的公開中轉站。"""
        if not BLOB_PUBLIC_BASE_URL or not BLOB_PATH_RE.match(rel):
            self._send_json(404, {"error": "Not Found"})
            return
        try:
            with urllib.request.urlopen(f"{BLOB_PUBLIC_BASE_URL}/media/{rel}", timeout=15) as resp:
                body = resp.read()
                ctype = resp.headers.get("Content-Type", "image/jpeg")
        except urllib.error.HTTPError as e:
            self._send_json(404 if e.code == 404 else 502, {"error": "blob unavailable"})
            return
        except Exception:  # noqa: BLE001
            self._send_json(502, {"error": "blob unavailable"})
            return
        if not ctype.startswith("image/"):
            self._send_json(502, {"error": "not an image"})
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=300")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status_code: int, data: dict) -> None:
        self.send_response(status_code)
        self.send_header("Content-type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))

    def do_GET(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        query_params = urllib.parse.parse_qs(parsed_url.query)
        
        # 考慮 Vercel rewrite 傳入的 __path
        custom_path = query_params.get("__path", [""])[0]
        req_path = f"{path}/{custom_path}"

        # 圖片代理（Vercel Blob）
        if custom_path.startswith("blob/"):
            self._proxy_blob(custom_path[len("blob/") :])
            return

        # 0. 本機操作台的授權回呼轉址（不經過伺服器換 token）
        if "tiktok/callback" in req_path:
            forward = urllib.parse.urlencode(
                [(k, v) for k, v in urllib.parse.parse_qsl(parsed_url.query) if k != "__path"]
            )
            self.send_response(302)
            self.send_header("Location", LOCAL_TIKTOK_CALLBACK + (f"?{forward}" if forward else ""))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return

        # 1. 登入轉址
        if "auth/login" in req_path:
            state = secrets.token_urlsafe(24)  # 每次隨機，回呼時比對 Cookie，防止被誘導完成別人的授權（CSRF）
            auth_url = (
                "https://www.tiktok.com/v2/auth/authorize/?"
                + urllib.parse.urlencode({
                    "client_key": CLIENT_KEY,
                    "scope": "user.info.basic,video.upload",  # 與 TikTok 後台 Production 申請的權限一致：不要求直接發布
                    "response_type": "code",
                    "redirect_uri": REDIRECT_URI,
                    "state": state,
                })
            )
            self.send_response(302)
            self.send_header("Location", auth_url)
            self.send_header("Set-Cookie", f"{STATE_COOKIE}={state}; Path=/api; Max-Age=600; HttpOnly; Secure; SameSite=Lax")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return

        # 2. OAuth 回呼處理
        if "auth/callback" in req_path:
            code = query_params.get("code", [None])[0]
            error = query_params.get("error", [None])[0]
            error_desc = query_params.get("error_description", [""])[0]

            if error:
                html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><link rel="icon" href="/favicon.ico"><title>授權失敗 - Carry Studio</title>
<style>body{{font-family:sans-serif;max-width:600px;margin:50px auto;padding:20px;line-height:1.6;}}</style>
</head><body>
<h2 style="color:#e53e3e;">❌ 授權失敗</h2>
<p>錯誤代碼: {esc(error)}</p>
<p>錯誤說明: {esc(error_desc)}</p>
<p><a href="/api/auth/login">重新授權</a></p>
</body></html>"""
                self._send_html(400, html)
                return

            if not code:
                self._send_html(400, "<h2>未收到授權碼 (Code)</h2>")
                return

            expected = self._cookie(STATE_COOKIE)
            got = query_params.get("state", [""])[0]
            if not expected or not hmac.compare_digest(expected, got):
                self._send_html(400, "<h2>授權狀態不符</h2><p>這個授權不是從本網站發起的，或已經逾時。請<a href=\"/api/auth/login\">重新授權</a>。</p>")
                return

            if not CLIENT_SECRET:
                self._send_html(500, "<h2>伺服器尚未設定 TIKTOK_CLIENT_SECRET 環境變數</h2>")
                return

            # 向 TikTok 交換 Token
            token_url = "https://open.tiktokapis.com/v2/oauth/token/"
            token_data = urllib.parse.urlencode({
                "client_key": CLIENT_KEY,
                "client_secret": CLIENT_SECRET,
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": REDIRECT_URI,
            }).encode("utf-8")

            req = urllib.request.Request(
                token_url,
                data=token_data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )

            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    resp_body = resp.read().decode("utf-8")
                    token_json = json.loads(resp_body)
            except urllib.error.HTTPError as e:
                err_text = e.read().decode("utf-8", errors="ignore")
                self._send_html(500, f"<h2>Token 交換失敗</h2><pre>{esc(err_text)}</pre>")
                return
            except Exception as e:
                self._send_html(500, f"<h2>連線錯誤</h2><p>{esc(str(e))}</p>")
                return

            access_token = token_json.get("access_token", "")
            if not access_token:
                # TikTok 以 200 回傳錯誤 JSON（例如授權碼無效）時，不能當作成功
                detail = esc(json.dumps(token_json, ensure_ascii=False, indent=2))
                self._send_html(400, f"<h2>授權失敗：TikTok 沒有回傳 access token</h2><pre>{detail}</pre><p><a href=\"/api/auth/login\">重新授權</a></p>")
                return
            open_id = token_json.get("open_id", "")
            expires_in = token_json.get("expires_in", 0)
            # 畫面上只顯示前幾碼，避免錄影或截圖時外洩；完整 token 只放在 HttpOnly Cookie，不出現在網頁裡
            masked_token = f"{access_token[:6]}…（已隱藏，共 {len(access_token)} 個字元）"

            # 授權成功頁面，附帶發布按鈕
            html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <link rel="icon" href="/favicon.ico"><title>Carry Studio - TikTok 授權成功</title>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; max-width: 680px; margin: 40px auto; padding: 24px; background: #0f172a; color: #f8fafc; line-height: 1.6; border-radius: 12px; }}
        h1 {{ color: #22c55e; display: flex; align-items: center; gap: 10px; font-size: 24px; }}
        .card {{ background: #1e293b; border-radius: 8px; padding: 20px; margin-bottom: 24px; border: 1px solid #334155; }}
        .token-box {{ word-break: break-all; background: #090d16; padding: 12px; border-radius: 6px; font-family: monospace; font-size: 13px; color: #38bdf8; }}
        button {{ background: #ef4444; color: white; border: none; padding: 14px 28px; border-radius: 8px; font-size: 16px; font-weight: 600; cursor: pointer; transition: background 0.2s; }}
        button:hover {{ background: #dc2626; }}
        .preview {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-top: 15px; }}
        .preview img {{ width: 100%; border-radius: 6px; }}
    </style>
</head>
<body>
    <h1>🎉 TikTok 授權成功！</h1>
    <div class="card">
        <h3>授權資訊</h3>
        <p><strong>Open ID:</strong> {esc(str(open_id))}</p>
        <p><strong>有效期限:</strong> {esc(str(expires_in))} 秒</p>
        <p><strong>Access Token:</strong></p>
        <div class="token-box">{esc(masked_token)}</div>
    </div>

    <div class="card">
        <h3>即將傳到你的 TikTok 收件匣草稿的測試照片輪播 (Photo Carousel)</h3>
        <p>標題：<code>Carry Studio test carousel (draft)</code></p>
        <p>圖片張數：6 張輪播圖。傳送後不會公開，要由你在 TikTok App 內自己決定是否發布。</p>
        <div class="preview">
            <img src="{SLIDES[0]}">
            <img src="{SLIDES[1]}">
            <img src="{SLIDES[2]}">
        </div>
        <br>
        <form action="/api/publish" method="POST">
            <button type="submit">傳到 TikTok 收件匣草稿（由你在 App 內決定是否發布）</button>
        </form>
    </div>
</body>
</html>"""
            self.send_response(200)
            self.send_header("Content-type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Set-Cookie", f"{STATE_COOKIE}=; Path=/api; Max-Age=0; HttpOnly; Secure; SameSite=Lax")
            # SameSite=Strict：別的網站送來的 POST 不會帶這個 Cookie，所以不能拿它從外部觸發發布
            self.send_header("Set-Cookie", f"{TOKEN_COOKIE}={access_token}; Path=/api; Max-Age=900; HttpOnly; Secure; SameSite=Strict")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))
            return

        # 3. 預設健康檢查
        self._send_json(200, {
            "status": "ok",
            "app": "Carry Studio",
            "auth_login_url": f"{BASE_DOMAIN}/api/auth/login",
            "callback_url": REDIRECT_URI,
        })

    def do_POST(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        query_params = urllib.parse.parse_qs(parsed_url.query)
        custom_path = query_params.get("__path", [""])[0]
        req_path = f"{path}/{custom_path}"

        if "publish" in req_path:
            content_length = int(self.headers.get("Content-Length", 0))
            self.rfile.read(content_length)  # 表單沒有內容，token 只從 Cookie 讀
            origin = self.headers.get("Origin", "")
            if origin and origin != BASE_DOMAIN:
                self._send_html(403, "<h2>不接受來自其他網站的請求</h2>")
                return
            token = self._cookie(TOKEN_COOKIE)

            if not token:
                self._send_html(400, "<h2>授權已過期或尚未授權</h2><p>請<a href=\"/api/auth/login\">重新授權</a>。</p>")
                return

            # 呼叫 TikTok Content Posting API，把相片輪播傳到使用者的 TikTok 收件匣草稿（MEDIA_UPLOAD）。
            # 不直接發布：隱私、留言、音樂與 AI 生成標示都由使用者在 TikTok App 內自己決定。
            publish_url = "https://open.tiktokapis.com/v2/post/publish/content/init/"
            payload = {
                "media_type": "PHOTO",
                "post_mode": "MEDIA_UPLOAD",
                "post_info": {
                    "title": "Carry Studio test carousel (draft)",
                },
                "source_info": {
                    "source": "PULL_FROM_URL",
                    "photo_cover_index": 0,
                    "photo_images": SLIDES,
                },
            }

            req = urllib.request.Request(
                publish_url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json; charset=UTF-8",
                },
            )

            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    resp_data = resp.read().decode("utf-8")
                    result_json = json.loads(resp_data)
            except urllib.error.HTTPError as e:
                err_text = e.read().decode("utf-8", errors="ignore")
                self._send_html(500, f"""<!DOCTYPE html><html><body style="font-family:sans-serif;background:#0f172a;color:#fff;padding:40px;">
                    <h2 style="color:#ef4444;">傳送到收件匣失敗</h2><pre style="background:#1e293b;padding:16px;border-radius:8px;">{esc(err_text)}</pre>
                </body></html>""")
                return
            except Exception as e:
                self._send_html(500, f"<h2>傳送連線錯誤</h2><p>{esc(str(e))}</p>")
                return

            publish_id = result_json.get("data", {}).get("publish_id", "未知")
            html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <link rel="icon" href="/favicon.ico"><title>Carry Studio - 已傳到收件匣</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; max-width: 680px; margin: 40px auto; padding: 24px; background: #0f172a; color: #f8fafc; line-height: 1.6; border-radius: 12px; }}
        h1 {{ color: #22c55e; }}
        .card {{ background: #1e293b; border-radius: 8px; padding: 20px; border: 1px solid #334155; }}
        pre {{ background: #090d16; padding: 14px; border-radius: 6px; color: #38bdf8; overflow-x: auto; }}
        a {{ color: #38bdf8; text-decoration: none; font-weight: bold; }}
    </style>
</head>
<body>
    <h1>已傳送到 TikTok 收件匣草稿</h1>
    <div class="card">
        <h3>TikTok 伺服器已成功接收上傳任務</h3>
        <p><strong>Publish ID:</strong> <code>{esc(str(publish_id))}</code></p>
        <p>狀態回傳：</p>
        <pre>{esc(json.dumps(result_json, ensure_ascii=False, indent=2))}</pre>
        <br>
        <p>請打開手機 TikTok App 的通知或收件匣，完成編輯、自己選擇隱私並開啟「AI 生成內容」標示後再發布。</p>
    </div>
</body>
</html>"""
            self._send_html(200, html)
            return

        self._send_json(404, {"error": "Not Found"})
