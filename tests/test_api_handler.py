"""Vercel 授權頁面程式（api/index.py）：只要求申請過的權限、只傳到收件匣草稿、轉址與錯誤頁。不碰真實 TikTok。"""

from __future__ import annotations

import http.client
import io
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import HTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlparse

import pytest

import api.index as handler_mod


@contextmanager
def server() -> Iterator[int]:
    srv = HTTPServer(("127.0.0.1", 0), handler_mod.handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()


def request(port: int, method: str, path: str, body: str = "", headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port)
    h = {"Content-Type": "application/x-www-form-urlencoded"} if body else {}
    h.update(headers or {})
    conn.request(method, path, body=body or None, headers=h)
    r = conn.getresponse()
    return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read().decode("utf-8", errors="replace")


def request_raw(port: int, path: str) -> tuple[int, list[tuple[str, str]], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port)
    conn.request("GET", path)
    r = conn.getresponse()
    return r.status, r.getheaders(), r.read()


class FakeResponse(io.BytesIO):
    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_login_requests_only_the_scopes_declared_in_production() -> None:
    """網站自己的授權入口只能要 user.info.basic 與 video.upload，不能多要直接發布的 video.publish。"""
    with server() as port:
        status, headers, _ = request(port, "GET", "/api/index.py?__path=auth/login")
    assert status == 302
    q = parse_qs(urlparse(headers["location"]).query)
    assert q["scope"] == ["user.info.basic,video.upload"]
    assert "studio.carry-digital-nomad.in.net" in q["redirect_uri"][0] and "autotok" not in q["redirect_uri"][0]


def test_publish_button_only_sends_a_draft_to_the_inbox() -> None:
    """發布測試按鈕只能走 MEDIA_UPLOAD（傳到收件匣草稿），不得帶直接發布與公開隱私的欄位。"""
    sent: dict[str, object] = {}

    def fake_urlopen(req, timeout=0):  # noqa: ANN001, ANN202
        sent["url"] = req.full_url
        sent["body"] = json.loads(req.data.decode("utf-8"))
        return FakeResponse(json.dumps({"data": {"publish_id": "p_inbox_x"}, "error": {"code": "ok"}}).encode())

    with server() as port, mock.patch.object(handler_mod.urllib.request, "urlopen", fake_urlopen):
        status, _, html = request(port, "POST", "/api/index.py?__path=publish", "x=1", {"Cookie": "cs_tt=act.abc"})
    body = sent["body"]
    assert status == 200 and sent["url"].endswith("/v2/post/publish/content/init/")  # type: ignore[union-attr]
    assert body["post_mode"] == "MEDIA_UPLOAD" and body["media_type"] == "PHOTO"  # type: ignore[index]
    assert "privacy_level" not in body["post_info"] and "PUBLIC_TO_EVERYONE" not in json.dumps(body)  # type: ignore[index,operator]
    assert "收件匣" in html and "p_inbox_x" in html and "發布成功" not in html


def test_publish_requires_a_token() -> None:
    with server() as port:
        status, _, _ = request(port, "POST", "/api/index.py?__path=publish", "")
        forged, _, _ = request(port, "POST", "/api/index.py?__path=publish", "token=act.abc")  # 表單帶 token 不再被接受
    assert status == 400 and forged == 400


def test_publish_rejects_other_origins() -> None:
    with server() as port:
        status, _, _ = request(port, "POST", "/api/index.py?__path=publish", "x=1", {"Cookie": "cs_tt=act.abc", "Origin": "https://evil.example"})
    assert status == 403


def test_login_sets_random_state_cookie_and_callback_checks_it() -> None:
    with server() as port:
        _, h1, _ = request(port, "GET", "/api/index.py?__path=auth/login")
        _, h2, _ = request(port, "GET", "/api/index.py?__path=auth/login")
        s1 = parse_qs(urlparse(h1["location"]).query)["state"][0]
        s2 = parse_qs(urlparse(h2["location"]).query)["state"][0]
        assert s1 != s2 and len(s1) >= 24 and f"cs_oauth_state={s1}" in h1["set-cookie"] and "HttpOnly" in h1["set-cookie"]
        with mock.patch.object(handler_mod, "CLIENT_SECRET", "s"):
            no_cookie, _, _ = request(port, "GET", f"/api/index.py?__path=auth/callback&code=c&state={s1}")
            mismatch, _, _ = request(port, "GET", f"/api/index.py?__path=auth/callback&code=c&state={s2}", headers={"Cookie": f"cs_oauth_state={s1}"})
    assert no_cookie == 400 and mismatch == 400


def test_health_check_does_not_echo_request_path() -> None:
    with server() as port:
        _, _, body = request(port, "GET", "/api/index.py?__path=whatever<script>")
    assert "received_path" not in body and "<script>" not in body


def test_blob_proxy_serves_only_slide_images(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handler_mod, "BLOB_PUBLIC_BASE_URL", "https://store.public.blob.vercel-storage.com")
    fetched: list[str] = []

    class Img(FakeResponse):
        headers = {"Content-Type": "image/jpeg"}  # type: ignore[assignment]

    def fake_urlopen(url, timeout=0):  # noqa: ANN001, ANN202
        fetched.append(url)
        return Img(b"JPEGDATA")

    with server() as port, mock.patch.object(handler_mod.urllib.request, "urlopen", fake_urlopen):
        ok, headers, body = request_raw(port, "/api/index.py?__path=blob/post-2026-12-05-0700/slide_01.jpg")
        bad1, _, _ = request_raw(port, "/api/index.py?__path=blob/../secrets.json")
        bad2, _, _ = request_raw(port, "/api/index.py?__path=blob/post-1/notes.txt")
    assert ok == 200 and body == b"JPEGDATA" and dict(headers)["Content-Type"] == "image/jpeg"
    assert fetched == ["https://store.public.blob.vercel-storage.com/media/post-2026-12-05-0700/slide_01.jpg"]
    assert bad1 == 404 and bad2 == 404


@pytest.mark.parametrize("path", ["/api/index.py?__path=tiktok/callback&code=a&state=b"])
def test_callback_relay_goes_to_the_local_console(path: str) -> None:
    with server() as port:
        status, headers, _ = request(port, "GET", path)
    assert status == 302 and headers["location"] == "http://127.0.0.1:31026/tiktok/oauth/callback?code=a&state=b"


def test_authorised_page_never_shows_the_full_access_token() -> None:
    """授權成功頁只顯示 token 前幾碼；完整 token 只放在 HttpOnly、SameSite=Strict 的 Cookie，不出現在網頁裡。"""
    token = "act.ABCDEFGHIJKLMNOP1234567890"

    def fake_urlopen(req, timeout=0):  # noqa: ANN001, ANN202
        return FakeResponse(json.dumps({"access_token": token, "open_id": "oid", "expires_in": 86400}).encode())

    with mock.patch.dict("os.environ", {"TIKTOK_CLIENT_SECRET": "s"}), mock.patch.object(handler_mod, "CLIENT_SECRET", "s"):
        with server() as port, mock.patch.object(handler_mod.urllib.request, "urlopen", fake_urlopen):
            status, headers, html = request(
                port, "GET", "/api/index.py?__path=auth/callback&code=good&state=st8", headers={"Cookie": "cs_oauth_state=st8"}
            )
    assert status == 200 and "授權成功" in html
    box = html.split('class="token-box">', 1)[1].split("</div>", 1)[0]
    assert box.startswith("act.AB") and "已隱藏" in box
    assert token not in html  # 完整 token 不在網頁裡
    assert f"cs_tt={token}" in headers["set-cookie"] and "SameSite=Strict" in headers["set-cookie"]
