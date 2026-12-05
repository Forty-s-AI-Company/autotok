"""Carry Studio 網頁版（api/index.py）：只要求申請過的權限、只傳到收件匣草稿、照片暫存與清除、Cookie 安全。不碰真實 TikTok 與 Blob。"""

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
    """網站的授權入口要的權限必須和 TikTok 後台申請的完全一致（登入、帳號統計、貼文成效、送草稿、直接發布）。"""
    with server() as port:
        status, headers, _ = request(port, "GET", "/api/index.py?__path=auth/login")
    assert status == 302
    q = parse_qs(urlparse(headers["location"]).query)
    assert q["scope"] == ["user.info.basic,user.info.stats,video.list,video.upload,video.publish"]
    assert "studio.carry-digital-nomad.in.net" in q["redirect_uri"][0] and "autotok" not in q["redirect_uri"][0]


ORIGIN = {"Origin": "https://studio.carry-digital-nomad.in.net"}
BATCH = "abcdefghijklmnopqrstuvwx"
SIGNED = {"Cookie": f"cs_tt=act.abc; cs_batch={BATCH}", **ORIGIN}


@pytest.fixture
def fake_blob(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    store: dict[str, bytes] = {}
    monkeypatch.setattr(handler_mod, "blob_put", lambda path, data: store.__setitem__(path, data))
    monkeypatch.setattr(
        handler_mod, "blob_list",
        lambda prefix: [{"pathname": k, "url": f"https://x.public.blob.vercel-storage.com/{k}", "uploadedAt": "2026-12-05T00:00:00Z"} for k in sorted(store) if k.startswith(prefix)],
    )  # fmt: skip
    monkeypatch.setattr(handler_mod, "blob_delete", lambda urls: [store.pop(u.split(".com/", 1)[1], None) for u in urls])
    return store


def test_publish_only_sends_the_users_photos_as_an_inbox_draft(fake_blob: dict[str, bytes], monkeypatch: pytest.MonkeyPatch) -> None:
    """送出只能走 MEDIA_UPLOAD（收件匣草稿），照片網址一律經本站已驗證網域，不帶公開隱私欄位。"""
    sent: list[tuple[str, dict]] = []

    def fake_tiktok(method, path, token, payload=None):  # noqa: ANN001, ANN202
        sent.append((path, payload or {}))
        return {"data": {"publish_id": "p_inbox_x"}, "error": {"code": "ok"}}

    monkeypatch.setattr(handler_mod, "tiktok_json", fake_tiktok)
    with server() as port:
        for i in (2, 1):
            status, _, _ = request(port, "POST", f"/api/index.py?__path=upload&i={i}", "", {**SIGNED})  # 空內容不是 JPEG
            assert status == 400
            conn = http.client.HTTPConnection("127.0.0.1", port)
            conn.request("POST", f"/api/index.py?__path=upload&i={i}", body=b"\xff\xd8\xff\xe0JPEG" + bytes([i]), headers={**SIGNED, "Content-Type": "image/jpeg"})
            assert conn.getresponse().status == 200
        status, _, body = request(port, "POST", "/api/index.py?__path=publish", json.dumps({"title": "My trip", "description": "#taipei"}), {**SIGNED, "Content-Type": "application/json"})
    assert status == 200 and json.loads(body)["publish_id"] == "p_inbox_x"
    path, payload = sent[0]
    assert path == "/v2/post/publish/content/init/"
    assert payload["post_mode"] == "MEDIA_UPLOAD" and payload["media_type"] == "PHOTO"
    assert "privacy_level" not in payload["post_info"] and "PUBLIC_TO_EVERYONE" not in json.dumps(payload)
    assert payload["post_info"]["title"] == "My trip" and payload["post_info"]["description"] == "#taipei"
    assert payload["source_info"]["photo_images"] == [
        f"https://studio.carry-digital-nomad.in.net/blob/w-{BATCH}/slide_01.jpg",
        f"https://studio.carry-digital-nomad.in.net/blob/w-{BATCH}/slide_02.jpg",
    ]


def test_writes_require_sign_in_and_same_origin(fake_blob: dict[str, bytes]) -> None:
    with server() as port:
        no_origin, _, _ = request(port, "POST", "/api/index.py?__path=publish", "{}", {"Cookie": f"cs_tt=act.abc; cs_batch={BATCH}"})
        evil, _, _ = request(port, "POST", "/api/index.py?__path=upload&i=1", "x", {"Cookie": f"cs_tt=act.abc; cs_batch={BATCH}", "Origin": "https://evil.example"})
        no_token, _, _ = request(port, "POST", "/api/index.py?__path=batch", "{}", ORIGIN)
        forged, _, _ = request(port, "POST", "/api/index.py?__path=publish", "token=act.abc", ORIGIN)  # 表單帶 token 不被接受
        too_many, _, _ = request(port, "POST", "/api/index.py?__path=upload&i=36", "x", SIGNED)
    assert (no_origin, evil, no_token, forged, too_many) == (403, 403, 401, 401, 400)
    assert fake_blob == {}


def test_new_batch_gets_a_random_folder_and_removes_the_old_one(fake_blob: dict[str, bytes]) -> None:
    fake_blob[f"media/w-{BATCH}/slide_01.jpg"] = b"old"
    with server() as port:
        status, headers, _ = request(port, "POST", "/api/index.py?__path=batch", "{}", SIGNED)
    cookie = headers["set-cookie"]
    assert status == 200 and "cs_batch=" in cookie and BATCH not in cookie and "HttpOnly" in cookie
    assert fake_blob == {}


def test_status_deletes_photos_once_tiktok_has_them(fake_blob: dict[str, bytes], monkeypatch: pytest.MonkeyPatch) -> None:
    fake_blob[f"media/w-{BATCH}/slide_01.jpg"] = b"x"
    fake_blob["media/post-2026-12-05-1800/slide_01.jpg"] = b"internal"  # 本機排程的圖片不能被刪
    replies = iter([{"data": {"status": "PROCESSING_DOWNLOAD"}}, {"data": {"status": "SEND_TO_USER_INBOX"}}])
    monkeypatch.setattr(handler_mod, "tiktok_json", lambda *a, **k: next(replies))
    with server() as port:
        _, _, first = request(port, "GET", "/api/index.py?__path=status&publish_id=p1", headers=SIGNED)
        kept = dict(fake_blob)
        _, _, second = request(port, "GET", "/api/index.py?__path=status&publish_id=p1", headers=SIGNED)
    assert json.loads(first)["status"] == "PROCESSING_DOWNLOAD" and len(kept) == 2
    assert json.loads(second)["status"] == "SEND_TO_USER_INBOX"
    assert list(fake_blob) == ["media/post-2026-12-05-1800/slide_01.jpg"]


def test_cron_cleanup_needs_the_secret_and_only_removes_old_web_photos(fake_blob: dict[str, bytes], monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    monkeypatch.setattr(handler_mod, "CRON_SECRET", "cron-s")
    monkeypatch.setattr(
        handler_mod, "blob_list",
        lambda prefix: [
            {"pathname": "media/w-old/slide_01.jpg", "url": "u-old", "uploadedAt": "2026-12-03T00:00:00Z"},
            {"pathname": "media/w-new/slide_01.jpg", "url": "u-new", "uploadedAt": "2026-12-05T00:00:00Z"},
        ] if prefix == "media/w-" else [],
    )  # fmt: skip
    deleted: list[str] = []
    monkeypatch.setattr(handler_mod, "blob_delete", lambda urls: deleted.extend(urls))
    assert handler_mod.cleanup_stale(datetime(2026, 12, 5, 6, tzinfo=UTC)) == 1 and deleted == ["u-old"]
    with server() as port:
        denied, _, _ = request(port, "GET", "/api/index.py?__path=cron/cleanup")
        ok, _, _ = request(port, "GET", "/api/index.py?__path=cron/cleanup", headers={"Authorization": "Bearer cron-s"})
    assert denied == 404 and ok == 200


def test_studio_page_shows_sign_in_or_the_uploader() -> None:
    with server() as port:
        _, _, signed_out = request(port, "GET", "/api/index.py?__path=studio")
        _, _, signed_in = request(port, "GET", "/api/index.py?__path=studio", headers={"Cookie": "cs_tt=act.abc"})
    assert "/api/auth/login" in signed_out and 'id="files"' not in signed_out
    assert 'id="files"' in signed_in and "Sign out" in signed_in and "act.abc" not in signed_in
    for page_html in (signed_out, signed_in):
        assert "/privacy/" in page_html and "/terms/" in page_html and "/favicon.ico" in page_html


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


def test_callback_keeps_the_token_out_of_the_page_and_opens_the_studio() -> None:
    """完整 token 只放在 HttpOnly Cookie，不出現在網頁或網址；授權完成後轉到 /studio。"""
    token = "act.ABCDEFGHIJKLMNOP1234567890"

    def fake_urlopen(req, timeout=0):  # noqa: ANN001, ANN202
        return FakeResponse(json.dumps({"access_token": token, "open_id": "oid", "expires_in": 86400}).encode())

    with mock.patch.object(handler_mod, "CLIENT_SECRET", "s"):
        with server() as port, mock.patch.object(handler_mod.urllib.request, "urlopen", fake_urlopen):
            status, headers, html = request(
                port, "GET", "/api/index.py?__path=auth/callback&code=good&state=st8", headers={"Cookie": "cs_oauth_state=st8"}
            )
    assert status == 302 and headers["location"] == "/studio"
    assert token not in html and token not in headers["location"]
    cookie = headers["set-cookie"]
    assert f"cs_tt={token}" in cookie and "HttpOnly" in cookie and "Secure" in cookie and "Max-Age=3600" in cookie


def test_logout_clears_cookies() -> None:
    with server() as port:
        status, headers, _ = request_raw(port, "/api/index.py?__path=auth/logout")
    cookies = [v for k, v in headers if k.lower() == "set-cookie"]
    assert status == 302 and any(c.startswith("cs_tt=;") and "Max-Age=0" in c for c in cookies)


def test_logout_revokes_the_tiktok_token(monkeypatch) -> None:
    assert handler_mod.revoke_token("") is False
    seen = []
    monkeypatch.setattr(handler_mod, "revoke_token", lambda tok: seen.append(tok) or True)
    with server() as port:
        status, _, _ = request(port, "GET", "/api/index.py?__path=auth/logout", headers={"Cookie": "cs_tt=tok123"})
    assert status == 302 and seen == ["tok123"]


def test_direct_post_requires_an_explicit_allowed_privacy_choice() -> None:
    urls = ["https://studio.carry-digital-nomad.in.net/blob/w-x/slide_01.jpg"]
    opts = ["SELF_ONLY", "PUBLIC_TO_EVERYONE"]
    with pytest.raises(handler_mod.DirectPostError):
        handler_mod.build_direct_payload(urls, "t", "d", {}, opts)  # 不給預設隱私
    with pytest.raises(handler_mod.DirectPostError):
        handler_mod.build_direct_payload(urls, "t", "d", {"privacy_level": "FOLLOWER_OF_CREATOR"}, opts)  # 不在帳號可用選項內
    with pytest.raises(handler_mod.DirectPostError):
        handler_mod.build_direct_payload(urls, "t", "d", {"privacy_level": "SELF_ONLY", "brand_content_toggle": True}, opts)
    p = handler_mod.build_direct_payload(urls, "t", "d", {"privacy_level": "PUBLIC_TO_EVERYONE", "allow_comment": False, "brand_organic_toggle": True}, opts)
    info = p["post_info"]
    assert p["post_mode"] == "DIRECT_POST" and info["privacy_level"] == "PUBLIC_TO_EVERYONE"
    assert info["disable_comment"] is True and info["brand_organic_toggle"] is True and info["brand_content_toggle"] is False
    assert info["auto_add_music"] is False  # 使用者沒勾就不加音樂


def test_direct_publish_checks_options_from_tiktok(fake_blob: dict[str, bytes], monkeypatch: pytest.MonkeyPatch) -> None:
    fake_blob[f"media/w-{BATCH}/slide_01.jpg"] = b"x"
    sent: list[dict] = []

    def fake_tiktok(method, path, token, payload=None):  # noqa: ANN001, ANN202
        if path.endswith("creator_info/query/"):
            return {"data": {"privacy_level_options": ["SELF_ONLY"], "creator_nickname": "Carry"}}
        sent.append(payload or {})
        return {"data": {"publish_id": "p_direct"}}

    monkeypatch.setattr(handler_mod, "tiktok_json", fake_tiktok)
    hdr = {**SIGNED, "Content-Type": "application/json"}
    with server() as port:
        bad, _, body = request(port, "POST", "/api/index.py?__path=publish", json.dumps({"mode": "direct", "privacy_level": "PUBLIC_TO_EVERYONE"}), hdr)
        ok, _, _ = request(port, "POST", "/api/index.py?__path=publish", json.dumps({"mode": "direct", "privacy_level": "SELF_ONLY"}), hdr)
    assert bad == 400 and "not available" in body and ok == 200
    assert sent[0]["post_mode"] == "DIRECT_POST" and sent[0]["post_info"]["privacy_level"] == "SELF_ONLY"


def test_creator_and_stats_need_sign_in_and_return_tiktok_data(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_tiktok(method, path, token, payload=None):  # noqa: ANN001, ANN202
        if "creator_info" in path:
            return {"data": {"privacy_level_options": ["SELF_ONLY", "WEIRD"], "creator_nickname": "Carry", "creator_username": "carry.vietnam.tw", "comment_disabled": True}}
        if "/user/info/" in path:
            return {"data": {"user": {"follower_count": 120, "likes_count": 900}}}
        return {"data": {"videos": [{"id": "1", "title": "Tết", "view_count": 1500}]}}

    monkeypatch.setattr(handler_mod, "tiktok_json", fake_tiktok)
    with server() as port:
        anon, _, _ = request(port, "GET", "/api/index.py?__path=stats")
        _, _, c = request(port, "GET", "/api/index.py?__path=creator", headers={"Cookie": "cs_tt=act.abc"})
        _, _, s = request(port, "GET", "/api/index.py?__path=stats", headers={"Cookie": "cs_tt=act.abc"})
        _, _, posts_page = request(port, "GET", "/api/index.py?__path=studio/posts", headers={"Cookie": "cs_tt=act.abc"})
    assert anon == 401
    creator = json.loads(c)
    assert creator["privacy_level_options"] == ["SELF_ONLY"] and creator["comment_disabled"] is True and creator["username"] == "carry.vietnam.tw"
    stats = json.loads(s)
    assert stats["user"]["follower_count"] == 120 and stats["videos"][0]["view_count"] == 1500
    assert "My posts" in posts_page and "/api/stats" in posts_page


def test_studio_page_has_the_direct_post_disclosures() -> None:
    with server() as port:
        _, _, html = request(port, "GET", "/api/index.py?__path=studio", headers={"Cookie": "cs_tt=act.abc"})
    for text in ("Post directly to TikTok", "Who can see this post", "Select who can see this post", "Allow comments",
                 "Disclose post content", "Your brand", "Branded content", "Music Usage Confirmation", "Paid partnership",
                 "Promotional content", "Branded content visibility cannot be set to private.",
                 "You need to indicate if your content promotes yourself, a third party, or both.", "Branded Content Policy"):
        assert text in html, text


def test_creator_stops_when_tiktok_says_cannot_post(monkeypatch) -> None:
    monkeypatch.setattr(handler_mod, "tiktok_json", lambda *a, **k: {"data": {}, "error": {"code": "spam_risk_too_many_posts", "message": "x"}})
    with server() as port:
        status, _, body = request(port, "GET", "/api/index.py?__path=creator", headers={"Cookie": "cs_tt=act.abc"})
    assert status == 403
    data = json.loads(body)
    assert data["can_post"] is False and "try again later" in data["error"]


def test_tiktok_error_text_is_friendly() -> None:
    assert "private TikTok accounts" in handler_mod.tiktok_error_text({"code": "unaudited_client_can_only_post_to_private_accounts"}, "x")
    assert handler_mod.tiktok_error_text({"code": "weird", "message": "boom"}, "TikTok did not accept the post") == "TikTok did not accept the post: boom"
