"""Vercel Serverless Function 入口點：Carry Studio 公開網頁版。

任何 TikTok 創作者都可以：用 TikTok 登入（Login Kit，user.info.basic）→ 在 /studio 上傳自己的照片、
寫標題與說明 → 送到自己的 TikTok 收件匣當照片草稿（Content Posting API，video.upload，MEDIA_UPLOAD）。
不直接發布：隱私、音樂、標示都由創作者在 TikTok App 內自己決定。

資料原則（隱私權政策照這裡寫）：
- access token 只放在使用者瀏覽器的 HttpOnly Cookie（1 小時），伺服器不保存任何帳號資料；
- 上傳的照片暫存在 Vercel Blob（`media/w-<隨機批次>/`），TikTok 抓完就刪；沒送出的最多 24 小時由每日排程清掉；
- 照片網址經本網站 /blob/ 代理，因為 TikTok 只接受已驗證網域的網址。
"""

import hmac
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from html import escape as esc
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler

# Client Key 會出現在每個授權網址裡，不是機密；Client Secret 只從 Vercel 環境變數讀取，不寫進程式碼。
CLIENT_KEY = os.environ.get("TIKTOK_CLIENT_KEY", "sbaw5hpgnruu6rk1zy")
CLIENT_SECRET = os.environ.get("TIKTOK_CLIENT_SECRET", "")
BASE_DOMAIN = "https://studio.carry-digital-nomad.in.net"
REDIRECT_URI = f"{BASE_DOMAIN}/api/auth/callback"
# 與 TikTok 後台申請的權限一致：登入顯示帳號、帳號統計、讀取自己的貼文成效、送草稿、直接發布
SCOPES = "user.info.basic,user.info.stats,video.list,video.upload,video.publish"
PRIVACY_LABELS = {
    "PUBLIC_TO_EVERYONE": "Everyone",
    "MUTUAL_FOLLOW_FRIENDS": "Friends",
    "FOLLOWER_OF_CREATOR": "Followers",
    "SELF_ONLY": "Only me",
}
# 本機操作台（run.py）的授權回呼。TikTok 後台不收 localhost / 127.0.0.1，
# 所以登記公開的 /api/tiktok/callback，再由這裡把 code、state 轉回本機；目標固定，不接受外部指定。
LOCAL_TIKTOK_CALLBACK = "http://127.0.0.1:31026/tiktok/oauth/callback"

# 圖片放在 Vercel Blob，/blob/<資料夾>/slide_NN.jpg 由這裡代理到 Blob 的公開網址（TikTok 只接受已驗證網域）
BLOB_PUBLIC_BASE_URL = os.environ.get("BLOB_PUBLIC_BASE_URL", "").rstrip("/")
BLOB_TOKEN = os.environ.get("BLOB_READ_WRITE_TOKEN", "")
BLOB_API = "https://vercel.com/api/blob"
BLOB_PATH_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}/slide_\d{2}\.jpg$")
CRON_SECRET = os.environ.get("CRON_SECRET", "")

TIKTOK_API = "https://open.tiktokapis.com"
STATE_COOKIE = "cs_oauth_state"
TOKEN_COOKIE = "cs_tt"
BATCH_COOKIE = "cs_batch"
SESSION_SECONDS = 3600
MAX_PHOTOS = 35  # TikTok 照片貼文上限
MAX_PHOTO_BYTES = 4 * 1024 * 1024  # Vercel 函式請求上限 4.5 MB；瀏覽器端會先縮到 1080 寬
TITLE_LIMIT, DESCRIPTION_LIMIT = 90, 4000
BATCH_RE = re.compile(r"^[A-Za-z0-9_-]{16,40}$")
WEB_PREFIX = "media/w-"  # 網頁版使用者的暫存照片；本機自動排程用 media/post-…，互不干擾
STALE_AFTER = timedelta(hours=24)
DONE_STATUSES = {"SEND_TO_USER_INBOX", "PUBLISH_COMPLETE", "FAILED"}


# ---------------------------------------------------------------------------
# Vercel Blob（直接呼叫 REST API；Vercel 函式環境只用標準函式庫）
# ---------------------------------------------------------------------------


def _blob_request(method: str, path: str = "", *, params: dict | None = None, body: bytes | None = None, headers: dict | None = None) -> dict:
    url = BLOB_API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    h = {"authorization": f"Bearer {BLOB_TOKEN}", "x-api-version": "12", **(headers or {})}
    req = urllib.request.Request(url, data=body, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else {}


def blob_put(pathname: str, data: bytes) -> None:
    _blob_request(
        "PUT", "/", params={"pathname": pathname}, body=data,
        headers={"x-vercel-blob-access": "public", "x-allow-overwrite": "1", "x-add-random-suffix": "0", "x-content-type": "image/jpeg"},
    )  # fmt: skip


def blob_list(prefix: str) -> list[dict]:
    out: list[dict] = []
    cursor = ""
    for _ in range(20):
        params = {"prefix": prefix, "limit": "1000", **({"cursor": cursor} if cursor else {})}
        page = _blob_request("GET", "", params=params)
        out.extend(page.get("blobs", []))
        cursor = page.get("cursor") or ""
        if not page.get("hasMore") or not cursor:
            break
    return out


def blob_delete(urls: list[str]) -> None:
    for i in range(0, len(urls), 100):
        _blob_request("POST", "/delete", body=json.dumps({"urls": urls[i : i + 100]}).encode(), headers={"content-type": "application/json"})


def batch_prefix(batch: str) -> str:
    return f"{WEB_PREFIX}{batch}/"


def delete_batch(batch: str) -> int:
    urls = [b["url"] for b in blob_list(batch_prefix(batch)) if b.get("url")]
    if urls:
        blob_delete(urls)
    return len(urls)


def cleanup_stale(now: datetime) -> int:
    """刪掉網頁版使用者 24 小時前上傳、但還留著的照片（沒送出或沒查詢狀態的批次）。"""
    old = []
    for b in blob_list(WEB_PREFIX):
        try:
            uploaded = datetime.fromisoformat(str(b.get("uploadedAt", "")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if now - uploaded > STALE_AFTER and b.get("url"):
            old.append(b["url"])
    if old:
        blob_delete(old)
    return len(old)


# ---------------------------------------------------------------------------
# TikTok API
# ---------------------------------------------------------------------------


def revoke_token(token: str) -> bool:
    """Sign-out disconnects Carry Studio from the TikTok account (best effort)."""
    if not token or not CLIENT_SECRET:
        return False
    req = urllib.request.Request(
        f"{TIKTOK_API}/v2/oauth/revoke/",
        data=urllib.parse.urlencode({"client_key": CLIENT_KEY, "client_secret": CLIENT_SECRET, "token": token}).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def tiktok_json(method: str, path: str, token: str, payload: dict | None = None) -> dict:
    req = urllib.request.Request(
        TIKTOK_API + path,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8", errors="ignore"))
        except ValueError:
            return {"error": {"code": f"http_{e.code}", "message": "TikTok API error"}}


def photo_urls(blobs: list[dict]) -> list[str]:
    """Blob 清單 → 經本站代理的網址，依 slide 編號排序。"""
    names = sorted(b["pathname"] for b in blobs if re.search(r"/slide_\d{2}\.jpg$", b.get("pathname", "")))
    return [f"{BASE_DOMAIN}/blob/{n[len('media/'):]}" for n in names]


def build_payload(urls: list[str], title: str, description: str) -> dict:
    return {
        "media_type": "PHOTO",
        "post_mode": "MEDIA_UPLOAD",  # 只送到收件匣草稿，由創作者在 App 內完成發布
        "post_info": {"title": title[:TITLE_LIMIT], "description": description[:DESCRIPTION_LIMIT]},
        "source_info": {"source": "PULL_FROM_URL", "photo_cover_index": 0, "photo_images": urls},
    }


class DirectPostError(ValueError):
    """使用者的直接發布選項不符合 TikTok 規範。"""


def build_direct_payload(urls: list[str], title: str, description: str, opts: dict, privacy_options: list[str]) -> dict:
    """直接發布（DIRECT_POST）：隱私一定要使用者自己選（不給預設）、而且必須是 creator_info 允許的選項；
    品牌內容不能設成只有自己可見（TikTok 規範）。"""
    privacy = str(opts.get("privacy_level", ""))
    if not privacy:
        raise DirectPostError("Please choose who can see this post")
    if privacy not in privacy_options:
        raise DirectPostError("This privacy option is not available for your account")
    branded = bool(opts.get("brand_content_toggle"))
    if branded and privacy == "SELF_ONLY":
        raise DirectPostError("Branded content can't be private. Please choose another privacy option")
    return {
        "media_type": "PHOTO",
        "post_mode": "DIRECT_POST",
        "post_info": {
            "title": title[:TITLE_LIMIT],
            "description": description[:DESCRIPTION_LIMIT],
            "privacy_level": privacy,
            "disable_comment": not bool(opts.get("allow_comment")),
            "auto_add_music": bool(opts.get("auto_add_music")),
            "brand_content_toggle": branded,
            "brand_organic_toggle": bool(opts.get("brand_organic_toggle")),
        },
        "source_info": {"source": "PULL_FROM_URL", "photo_cover_index": 0, "photo_images": urls},
    }


def creator_info(token: str) -> dict:
    return (tiktok_json("POST", "/v2/post/publish/creator_info/query/", token, {}).get("data") or {})


# TikTok 錯誤碼 → 給使用者看的說明（Content Sharing Guidelines：不能發文時要停下並請使用者稍後再試）
CANNOT_POST_CODES = {"spam_risk_too_many_posts", "spam_risk_user_banned_from_posting", "reached_active_user_cap", "spam_risk_too_many_pending_share"}
TIKTOK_ERROR_TEXT = {
    "spam_risk_too_many_posts": "You have reached TikTok's posting limit for today. Please try again later.",
    "spam_risk_too_many_pending_share": "You already have several drafts waiting in your TikTok inbox. Post or delete them, then try again later.",
    "spam_risk_user_banned_from_posting": "TikTok is not allowing this account to post right now. Please try again later.",
    "reached_active_user_cap": "Carry Studio has reached TikTok's daily limit of creators. Please try again later.",
    "unaudited_client_can_only_post_to_private_accounts": "Until Carry Studio is approved by TikTok, direct posts only work for private TikTok accounts.",
    "privacy_level_option_mismatch": "This privacy option is not available for your account. Please choose another one.",
    "url_ownership_unverified": "TikTok could not verify where the photos are stored. Please try again.",
    "access_token_invalid": "Your session has expired. Please sign in again.",
    "scope_not_authorized": "Please sign in again and allow all permissions Carry Studio asks for.",
    "rate_limit_exceeded": "Too many requests. Please wait a minute and try again.",
}


def tiktok_error_text(err: dict, fallback: str) -> str:
    code = str(err.get("code") or "")
    return TIKTOK_ERROR_TEXT.get(code) or f"{fallback}: {err.get('message') or code or 'unknown error'}"


VIDEO_FIELDS = "id,title,video_description,create_time,cover_image_url,share_url,view_count,like_count,comment_count,share_count"


def account_stats(token: str) -> dict:
    """帳號統計（user.info.stats）與最近的貼文成效（video.list）。"""
    info = tiktok_json("GET", "/v2/user/info/?fields=display_name,avatar_url,follower_count,following_count,likes_count,video_count", token)
    user = (info.get("data") or {}).get("user") or {}
    vids = tiktok_json("POST", f"/v2/video/list/?fields={VIDEO_FIELDS}", token, {"max_count": 20})
    videos = (vids.get("data") or {}).get("videos") or []
    return {"user": user, "videos": videos}


# ---------------------------------------------------------------------------
# 頁面
# ---------------------------------------------------------------------------

PAGE_HEAD = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<link rel="icon" href="/favicon.ico" sizes="any"><link rel="icon" type="image/png" sizes="32x32" href="/favicon-32x32.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
:root{{--bg:#12141f;--bg2:#181b2b;--card:#1e2236;--line:#2d3250;--text:#f2f0ec;--muted:#a9adc2;--accent:#f6a24c;--accent2:#e8784a;--gold:#fac470;--err:#ff7b72;--ok:#56d364}}
*{{box-sizing:border-box}}body{{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);line-height:1.6}}
a{{color:var(--accent);text-decoration:none}}.wrap{{max-width:960px;margin:0 auto;padding:0 20px}}
header{{border-bottom:1px solid var(--line);background:rgba(18,20,31,.92)}}.nav{{display:flex;align-items:center;justify-content:space-between;height:64px;gap:12px}}
.brand{{display:flex;align-items:center;gap:10px;color:var(--text);font-weight:700;font-size:18px}}.brand img{{width:36px;height:36px;border-radius:9px}}
.who{{display:flex;align-items:center;gap:10px;font-size:14px;color:var(--muted)}}.who img{{width:32px;height:32px;border-radius:50%}}
main{{padding:36px 0 60px}}h1{{font-size:30px;margin:0 0 6px}}.lead{{color:var(--muted);margin:0 0 26px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px;margin-bottom:18px}}
.btn{{display:inline-block;border:0;cursor:pointer;padding:12px 22px;border-radius:10px;font-weight:600;font-size:15px;font-family:inherit}}
.btn-primary{{background:linear-gradient(135deg,var(--gold),var(--accent2));color:#1b1620}}.btn-ghost{{background:transparent;border:1px solid var(--line);color:var(--text)}}
.btn:disabled{{opacity:.5;cursor:not-allowed}}label{{display:block;font-weight:600;margin:0 0 6px}}
input[type=text],textarea{{width:100%;background:var(--bg2);border:1px solid var(--line);border-radius:10px;color:var(--text);padding:10px 12px;font:inherit}}
textarea{{min-height:110px;resize:vertical}}.hint{{color:var(--muted);font-size:13px;margin:6px 0 0}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(120px,1fr));gap:12px;margin-top:14px}}
.tile{{position:relative;background:var(--bg2);border:1px solid var(--line);border-radius:10px;overflow:hidden}}
.tile img{{width:100%;aspect-ratio:4/5;object-fit:cover;display:block}}.tile .n{{position:absolute;left:6px;top:6px;background:rgba(0,0,0,.65);border-radius:6px;padding:0 7px;font-size:12px}}
.tile .ctl{{display:flex;justify-content:space-between;padding:4px}}.tile button{{background:transparent;border:0;color:var(--muted);cursor:pointer;font-size:15px;padding:2px 8px}}
.drop{{border:2px dashed var(--line);border-radius:12px;padding:26px;text-align:center;color:var(--muted);cursor:pointer}}
.status{{margin-top:14px;font-size:15px}}.status.err{{color:var(--err)}}.status.ok{{color:var(--ok)}}
.bar{{height:6px;background:var(--bg2);border-radius:4px;overflow:hidden;margin-top:10px}}.bar i{{display:block;height:100%;width:0;background:var(--accent)}}
footer{{border-top:1px solid var(--line);padding:26px 0;color:var(--muted);font-size:14px}}footer a{{color:var(--muted);margin-right:18px}}
.modes{{display:grid;gap:10px}}.opt{{display:block;font-weight:400;background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:12px 14px;cursor:pointer}}
.chk{{display:block;font-weight:400;margin:10px 0 0}}select{{width:100%;background:var(--bg2);border:1px solid var(--line);border-radius:10px;color:var(--text);padding:10px 12px;font:inherit}}
.poster{{display:flex;align-items:center;gap:10px;margin-top:14px;color:var(--muted)}}.poster img{{width:36px;height:36px;border-radius:50%}}
.stats{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}}.stats div{{background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:12px}}.stats b{{display:block;font-size:22px}}
table{{width:100%;border-collapse:collapse;font-size:14px}}th,td{{text-align:left;padding:10px 8px;border-bottom:1px solid var(--line);vertical-align:middle}}td img,.ph{{width:48px;height:60px;object-fit:cover;border-radius:6px}}.ph{{display:flex;align-items:center;justify-content:center;background:var(--bg2);border:1px solid var(--line);color:var(--muted);font-size:11px}}
@media (max-width:640px){{.stats{{grid-template-columns:repeat(2,1fr)}}}}
</style></head><body>
<header><div class="wrap nav"><a class="brand" href="/"><img src="/logo.png" alt="Carry Studio logo" width="36" height="36">Carry Studio</a>{who}</div></header>
"""

PAGE_FOOT = """<footer><div class="wrap"><a href="/">Home</a><a href="/terms/">Terms of Service</a><a href="/privacy/">Privacy Policy</a><a href="/#contact">Contact</a></div></footer>
</body></html>"""

SIGNED_OUT = """<main><div class="wrap">
<h1>Sign in to Carry Studio</h1>
<p class="lead">Connect your TikTok account to send your own photos to TikTok as a photo carousel — as a draft in your inbox or posted directly — and see how your posts are doing.</p>
<div class="card">
<p>Carry Studio asks TikTok for these permissions:</p>
<ul><li><strong>user.info.basic</strong> — shows which TikTok account you are signed in with (name and profile photo).</li>
<li><strong>video.upload</strong> — sends your photos to your TikTok inbox as a draft when you choose “Send to my TikTok inbox”.</li>
<li><strong>video.publish</strong> — posts your photos to your profile only when you choose “Post directly to TikTok”, with the privacy and other settings you pick.</li>
<li><strong>user.info.stats</strong> and <strong>video.list</strong> — show your follower and like counts and the views, likes, comments and shares of your public posts on “My posts”.</li></ul>
<p><a class="btn btn-primary" href="/api/auth/login">Continue with TikTok</a></p>
<p class="hint">By continuing you agree to our <a href="/terms/">Terms of Service</a> and <a href="/privacy/">Privacy Policy</a>.</p>
</div></div></main>"""

STUDIO = """<main><div class="wrap">
<h1>Create a photo carousel</h1>
<p class="lead">Add 1–35 photos, write a title and caption, then send them to your TikTok inbox as a draft or post them directly with the settings you choose.</p>
<div class="card">
<label for="files">1. Photos</label>
<div class="drop" id="drop">Click to choose photos (JPEG, PNG or WebP). The first photo is the cover.</div>
<input type="file" id="files" accept="image/jpeg,image/png,image/webp" multiple hidden>
<div class="grid" id="grid"></div>
<p class="hint">Photos are resized in your browser to fit TikTok (up to 1080×1920) before upload.</p>
</div>
<div class="card">
<label for="title">2. Title</label>
<input type="text" id="title" maxlength="90" placeholder="e.g. 5 cafés to try in Taipei">
<p class="hint"><span id="tcount">0</span>/90</p>
<label for="desc" style="margin-top:14px">Caption</label>
<textarea id="desc" maxlength="4000" placeholder="Caption and hashtags"></textarea>
<p class="hint"><span id="dcount">0</span>/4000 · <span id="editNote">You can still edit the title and caption in TikTok before posting.</span></p>
</div>
<div class="card">
<label>3. How do you want to share it?</label>
<div class="modes">
<label class="opt"><input type="radio" name="mode" value="inbox" checked> <b>Send to my TikTok inbox as a draft</b><br><span class="hint">You finish editing and post it in the TikTok app.</span></label>
<label class="opt"><input type="radio" name="mode" value="direct"> <b>Post directly to TikTok</b><br><span class="hint">Carry Studio posts it to your profile with the settings below.</span></label>
</div>
<div id="direct" hidden>
<div class="poster" id="poster">Loading your TikTok account…</div>
<label for="privacy" style="margin-top:12px">Who can see this post</label>
<select id="privacy"><option value="">Select who can see this post</option></select>
<label class="chk"><input type="checkbox" id="allow_comment"> Allow comments</label>
<label class="chk"><input type="checkbox" id="auto_music"> Add recommended music</label>
<label class="chk"><input type="checkbox" id="disclose"> Disclose post content <span class="hint">— turn on to disclose that this post promotes goods or services in exchange for something of value. Your post could promote yourself, a third party, or both.</span></label>
<div id="discloseOpts" hidden style="padding-left:24px">
<label class="chk"><input type="checkbox" id="brand_organic"> Your brand <span class="hint">— you are promoting yourself or your own business.</span></label>
<label class="chk"><input type="checkbox" id="brand_content"> Branded content <span class="hint">— you are promoting another brand or a third party.</span></label>
<p class="hint" id="labelNote"></p>
<p class="hint" id="discloseHint" style="color:var(--gold)"></p>
</div>
<p class="hint" id="privacyHint" style="color:var(--gold)"></p>
<p class="hint" id="consent">By posting, you agree to TikTok's <a href="https://www.tiktok.com/legal/page/global/music-usage-confirmation/en" target="_blank" rel="noopener">Music Usage Confirmation</a>.</p>
</div>
<button class="btn btn-primary" id="send" disabled style="margin-top:12px">Send to my TikTok inbox</button>
<div class="bar" id="bar" hidden><i></i></div>
<div class="status" id="status"></div>
</div>
</div></main>
<script>
const $=s=>document.querySelector(s);let photos=[];
fetch('/api/me',{credentials:'same-origin'}).then(r=>r.ok?r.json():null).then(u=>{if(!u||!u.display_name)return;const w=$('#who');w.querySelector('span').textContent=u.display_name;if(u.avatar_url){const i=w.querySelector('img');i.src=u.avatar_url;i.hidden=false;}});
$('#drop').onclick=()=>$('#files').click();
$('#files').onchange=e=>{for(const f of e.target.files){if(photos.length>=35)break;photos.push({file:f,url:URL.createObjectURL(f)});}e.target.value='';draw();};
function draw(){const g=$('#grid');g.innerHTML='';photos.forEach((p,i)=>{const d=document.createElement('div');d.className='tile';d.innerHTML='<img alt=""><span class="n"></span><div class="ctl"><button title="Move left">◀</button><button title="Remove">✕</button><button title="Move right">▶</button></div>';d.querySelector('img').src=p.url;d.querySelector('.n').textContent=i===0?'1 · cover':String(i+1);const b=d.querySelectorAll('button');b[0].onclick=()=>move(i,-1);b[1].onclick=()=>{photos.splice(i,1);draw();};b[2].onclick=()=>move(i,1);g.appendChild(d);});$('#send').disabled=!photos.length;}
function move(i,d){const j=i+d;if(j<0||j>=photos.length)return;[photos[i],photos[j]]=[photos[j],photos[i]];draw();}
$('#title').oninput=e=>$('#tcount').textContent=e.target.value.length;$('#desc').oninput=e=>$('#dcount').textContent=e.target.value.length;
async function toJpeg(file){const bmp=await createImageBitmap(file);const s=Math.min(1,1080/bmp.width,1920/bmp.height);const c=document.createElement('canvas');c.width=Math.round(bmp.width*s);c.height=Math.round(bmp.height*s);c.getContext('2d').drawImage(bmp,0,0,c.width,c.height);return new Promise(r=>c.toBlob(r,'image/jpeg',0.9));}
function say(t,k){const s=$('#status');s.textContent=t;s.className='status '+(k||'');}
function prog(x){$('#bar').hidden=false;$('#bar i').style.width=Math.round(x*100)+'%';}
async function post(url,body,type){const r=await fetch(url,{method:'POST',credentials:'same-origin',headers:{'Content-Type':type||'application/json'},body});let j={};try{j=await r.json();}catch(e){}if(!r.ok)throw new Error(j.error||('Request failed ('+r.status+')'));return j;}
let creator=null;const PL={PUBLIC_TO_EVERYONE:'Everyone',MUTUAL_FOLLOW_FRIENDS:'Friends',FOLLOWER_OF_CREATOR:'Followers',SELF_ONLY:'Only me'};
const mode=()=>document.querySelector('input[name=mode]:checked').value;
function refresh(){const d=mode()==='direct';$('#direct').hidden=!d;$('#editNote').textContent=d?'Your post will be published with exactly this title and caption.':'You can still edit the title and caption in TikTok before posting.';$('#send').textContent=d?'Post to TikTok':'Send to my TikTok inbox';
 const disc=$('#disclose').checked;$('#discloseOpts').hidden=!disc;const bc=disc&&$('#brand_content').checked,bo=disc&&$('#brand_organic').checked;
 const so=[...$('#privacy').options].find(o=>o.value==='SELF_ONLY');let ph='';
 if(so){so.disabled=bc;so.title=bc?'Branded content visibility cannot be set to private.':'';so.textContent=bc?'Only me (not available for branded content)':'Only me';
  if(bc&&$('#privacy').value==='SELF_ONLY'){$('#privacy').value='';ph='Branded content visibility cannot be set to private. Please choose who can see this post again.';}else if(bc)ph='Branded content visibility cannot be set to private.';}
 $('#privacy').title=bc?'Branded content visibility cannot be set to private.':'';$('#privacyHint').textContent=d?ph:'';
 $('#labelNote').textContent=bc?'Your photo/video will be labeled as \\u201cPaid partnership\\u201d.':bo?'Your photo/video will be labeled as \\u201cPromotional content\\u201d.':'';
 const need='You need to indicate if your content promotes yourself, a third party, or both.';
 $('#discloseHint').textContent=disc&&!bc&&!bo?need:'';$('#send').title=d&&disc&&!bc&&!bo?need:'';
 $('#consent').innerHTML='By posting, you agree to TikTok\\'s '+(bc?'<a href="https://www.tiktok.com/legal/page/global/bc-policy/en" target="_blank" rel="noopener">Branded Content Policy</a> and ':'')+'<a href="https://www.tiktok.com/legal/page/global/music-usage-confirmation/en" target="_blank" rel="noopener">Music Usage Confirmation</a>.';
 let ok=photos.length>0;if(d)ok=ok&&!!creator&&!!$('#privacy').value&&!(disc&&!bc&&!bo);$('#send').disabled=!ok;}
document.querySelectorAll('input[name=mode]').forEach(e=>e.addEventListener('change',()=>{if(mode()==='direct')loadCreator();refresh();}));
document.querySelectorAll('#disclose,#brand_content,#brand_organic,#privacy').forEach(e=>e.addEventListener('change',refresh));
let loading=false;
async function loadCreator(){if(loading)return;loading=true;creator=null;$('#poster').textContent='Loading your TikTok account…';
 let r,j={};try{r=await fetch('/api/creator',{credentials:'same-origin'});j=await r.json();}catch(e){}loading=false;
 if(!r||!r.ok){$('#poster').textContent=j.error||'Could not load your TikTok account. Please try again later.';refresh();return;}
 creator=j;const p=$('#poster');p.innerHTML='';if(j.avatar_url){const i=document.createElement('img');i.src=j.avatar_url;p.appendChild(i);}const s=document.createElement('span');s.textContent='Posting to '+(j.nickname||'')+(j.username?' (@'+j.username+')':'');p.appendChild(s);
 const sel=$('#privacy');sel.length=1;(j.privacy_level_options||[]).forEach(v=>{const o=document.createElement('option');o.value=v;o.textContent=PL[v]||v;sel.appendChild(o);});
 const c=$('#allow_comment');c.disabled=!!j.comment_disabled;if(j.comment_disabled){c.checked=false;c.parentElement.title='Comments are turned off in your TikTok settings';}refresh();}
const _draw=draw;draw=function(){_draw();refresh();};
$('#send').onclick=async()=>{const btn=$('#send');btn.disabled=true;const direct=mode()==='direct';try{
 await post('/api/batch','{}');
 for(let i=0;i<photos.length;i++){say('Uploading photo '+(i+1)+' of '+photos.length+'…');const jpg=await toJpeg(photos[i].file);await post('/api/upload?i='+(i+1),jpg,'image/jpeg');prog((i+1)/(photos.length+2));}
 say(direct?'Posting to TikTok…':'Sending to TikTok…');
 const body={title:$('#title').value,description:$('#desc').value,mode:mode()};
 if(direct){Object.assign(body,{privacy_level:$('#privacy').value,allow_comment:$('#allow_comment').checked,auto_add_music:$('#auto_music').checked,brand_content_toggle:$('#disclose').checked&&$('#brand_content').checked,brand_organic_toggle:$('#disclose').checked&&$('#brand_organic').checked});}
 const res=await post('/api/publish',JSON.stringify(body));prog((photos.length+1)/(photos.length+2));
 for(let t=0;t<40;t++){await new Promise(r=>setTimeout(r,3000));const r=await fetch('/api/status?publish_id='+encodeURIComponent(res.publish_id),{credentials:'same-origin'});const j=await r.json();
  if(j.status==='PUBLISH_COMPLETE'){prog(1);say('Posted! It may take a few minutes for your post to process and be visible on your TikTok profile.','ok');photos=[];draw();return;}
  if(j.status==='SEND_TO_USER_INBOX'){prog(1);say('Sent! Open the TikTok app and check your inbox notifications to finish and post your carousel.','ok');photos=[];draw();return;}
  if(j.status==='FAILED'){say('TikTok could not process the photos: '+(j.fail_reason||'unknown reason')+'. Please try again.','err');btn.disabled=false;return;}
  say('TikTok is processing your photos…');}
 say(direct?'TikTok is still processing. Your post will appear on your profile in a few minutes.':'TikTok is still processing. Check your TikTok inbox in a few minutes.','ok');
}catch(e){say(e.message,'err');btn.disabled=false;}};
</script>"""


def page(title: str, body: str, *, who: str = "") -> str:
    return PAGE_HEAD.format(title=esc(title), who=who) + body + PAGE_FOOT


WHO_SIGNED_IN = '<div class="who" id="who"><a href="/studio">Create</a><a href="/studio/posts">My posts</a><img alt="" hidden><span>Signed in with TikTok</span><a href="/api/auth/logout">Sign out</a></div>'

POSTS = """<main><div class="wrap">
<h1>My posts</h1>
<p class="lead">Your TikTok account at a glance and how your recent posts are doing. Numbers come from TikTok and update every time you open this page.</p>
<div class="card"><div class="stats" id="stats"><div><span class="hint">Followers</span><b id="s_f">–</b></div><div><span class="hint">Following</span><b id="s_g">–</b></div><div><span class="hint">Likes</span><b id="s_l">–</b></div><div><span class="hint">Posts</span><b id="s_v">–</b></div></div></div>
<div class="card"><table><thead><tr><th></th><th>Post</th><th>Date</th><th>Views</th><th>Likes</th><th>Comments</th><th>Shares</th></tr></thead><tbody id="rows"><tr><td colspan="7" class="hint">Loading…</td></tr></tbody></table>
<p class="hint">Posts set to “Only me” are not listed. Carry Studio reads these numbers from TikTok when you open this page and does not store them.</p></div>
</div></main>
<script>
const $=s=>document.querySelector(s);const n=v=>v==null?'–':Number(v).toLocaleString();
fetch('/api/me',{credentials:'same-origin'}).then(r=>r.ok?r.json():null).then(u=>{if(!u||!u.display_name)return;const w=$('#who');w.querySelector('span').textContent=u.display_name;if(u.avatar_url){const i=w.querySelector('img');i.src=u.avatar_url;i.hidden=false;}});
fetch('/api/stats',{credentials:'same-origin'}).then(r=>r.json().then(j=>[r.ok,j])).then(([ok,j])=>{const tb=$('#rows');tb.innerHTML='';
 if(!ok){tb.innerHTML='<tr><td colspan="7"></td></tr>';tb.querySelector('td').textContent=j.error||'Could not load your posts.';return;}
 const u=j.user||{};$('#s_f').textContent=n(u.follower_count);$('#s_g').textContent=n(u.following_count);$('#s_l').textContent=n(u.likes_count);$('#s_v').textContent=n(u.video_count);
 if(!(j.videos||[]).length){tb.innerHTML='<tr><td colspan="7" class="hint">No public posts yet.</td></tr>';return;}
 for(const v of j.videos){const tr=document.createElement('tr');const c=[document.createElement('td'),document.createElement('td')];
  const ph=()=>{const p=document.createElement('div');p.className='ph';p.textContent='Photo';return p;};if(v.cover_image_url){const i=document.createElement('img');i.alt='';i.referrerPolicy='no-referrer';i.onerror=()=>i.replaceWith(ph());i.src=v.cover_image_url;c[0].appendChild(i);}else c[0].appendChild(ph());
  const a=document.createElement('a');a.href=v.share_url||'#';a.target='_blank';a.rel='noopener';a.textContent=(v.title||v.video_description||'(no title)').slice(0,80);c[1].appendChild(a);
  tr.append(...c);for(const x of [v.create_time?new Date(v.create_time*1000).toLocaleDateString():'–',n(v.view_count),n(v.like_count),n(v.comment_count),n(v.share_count)]){const td=document.createElement('td');td.textContent=x;tr.appendChild(td);}
  tb.appendChild(tr);}});
</script>"""


class handler(BaseHTTPRequestHandler):
    """Carry Studio 網頁版：TikTok 登入、照片上傳、送到收件匣草稿。"""

    # ---- 工具 ----
    def _send(self, status: int, body: bytes, ctype: str, extra: list[tuple[str, str]] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in extra or []:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, html: str, extra: list[tuple[str, str]] | None = None) -> None:
        self._send(status, html.encode("utf-8"), "text/html; charset=utf-8", extra)

    def _send_json(self, status: int, data: dict, extra: list[tuple[str, str]] | None = None) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", extra)

    def _redirect(self, location: str, extra: list[tuple[str, str]] | None = None) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        for k, v in extra or []:
            self.send_header(k, v)
        self.end_headers()

    def _cookie(self, name: str) -> str:
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except Exception:  # noqa: BLE001 壞掉的 Cookie 當作沒有
            return ""
        return jar[name].value if name in jar else ""

    def _route(self) -> tuple[str, dict[str, list[str]]]:
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        return query.get("__path", [""])[0].strip("/"), query

    def _same_origin(self) -> bool:
        """寫入類請求一定要從本站頁面發出（瀏覽器 fetch POST 會帶 Origin）。"""
        return self.headers.get("Origin", "") == BASE_DOMAIN

    def _proxy_blob(self, rel: str) -> None:
        """只代理 <資料夾>/slide_NN.jpg，不能當成任意網址的公開中轉站。"""
        if not BLOB_PUBLIC_BASE_URL or not BLOB_PATH_RE.match(rel) or ".." in rel:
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

    # ---- GET ----
    def do_GET(self) -> None:  # noqa: C901, PLR0911, PLR0912
        route, query = self._route()

        if route.startswith("blob/"):
            self._proxy_blob(route[len("blob/") :])
            return

        if route == "tiktok/callback":
            # 本機操作台的授權回呼轉址（不經過伺服器換 token）
            forward = urllib.parse.urlencode([(k, v) for k, v in urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query) if k != "__path"])
            self._redirect(LOCAL_TIKTOK_CALLBACK + (f"?{forward}" if forward else ""))
            return

        if route == "auth/login":
            state = secrets.token_urlsafe(24)  # 每次隨機，回呼時比對 Cookie，防止被誘導完成別人的授權（CSRF）
            auth_url = "https://www.tiktok.com/v2/auth/authorize/?" + urllib.parse.urlencode(
                {"client_key": CLIENT_KEY, "scope": SCOPES, "response_type": "code", "redirect_uri": REDIRECT_URI, "state": state}
            )
            self._redirect(auth_url, [("Set-Cookie", f"{STATE_COOKIE}={state}; Path=/api; Max-Age=600; HttpOnly; Secure; SameSite=Lax")])
            return

        if route == "auth/callback":
            self._callback(query)
            return

        if route == "auth/logout":
            revoke_token(self._cookie(TOKEN_COOKIE))
            self._redirect(
                "/",
                [
                    ("Set-Cookie", f"{TOKEN_COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax"),
                    ("Set-Cookie", f"{BATCH_COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax"),
                ],
            )
            return

        if route in ("studio", "studio/posts"):
            signed_in = bool(self._cookie(TOKEN_COOKIE))
            body = SIGNED_OUT if not signed_in else (POSTS if route == "studio/posts" else STUDIO)
            title = "My posts | Carry Studio" if route == "studio/posts" and signed_in else "Studio | Carry Studio"
            self._send_html(200, page(title, body, who=WHO_SIGNED_IN if signed_in else ""))
            return

        if route in ("creator", "stats"):
            token = self._cookie(TOKEN_COOKIE)
            if not token:
                self._send_json(401, {"error": "Your session has expired. Please sign in again."})
                return
            if route == "creator":
                # 每次打開發文畫面都重新查一次（規範：顯示最新的帳號與可用選項）
                res = tiktok_json("POST", "/v2/post/publish/creator_info/query/", token, {})
                err = res.get("error") or {}
                if err.get("code") in CANNOT_POST_CODES:
                    self._send_json(403, {"error": tiktok_error_text(err, "You can't post right now"), "can_post": False})
                    return
                info = res.get("data") or {}
                if not info.get("privacy_level_options"):
                    msg = tiktok_error_text(err, "TikTok did not return your posting options") if err.get("code") not in (None, "", "ok") else "TikTok did not return your posting options. Please sign in again."
                    self._send_json(502, {"error": msg})
                    return
                self._send_json(
                    200,
                    {
                        "nickname": info.get("creator_nickname", ""),
                        "username": info.get("creator_username", ""),
                        "avatar_url": info.get("creator_avatar_url", ""),
                        "privacy_level_options": [o for o in info.get("privacy_level_options", []) if o in PRIVACY_LABELS],
                        "comment_disabled": bool(info.get("comment_disabled")),
                    },
                )
                return
            self._send_json(200, account_stats(token))
            return

        if route == "me":
            token = self._cookie(TOKEN_COOKIE)
            if not token:
                self._send_json(401, {"error": "Not signed in"})
                return
            info = tiktok_json("GET", "/v2/user/info/?fields=open_id,display_name,avatar_url", token)
            user = (info.get("data") or {}).get("user") or {}
            if not user:
                self._send_json(401, {"error": "Session expired, please sign in again"})
                return
            self._send_json(200, {"display_name": user.get("display_name", ""), "avatar_url": user.get("avatar_url", "")})
            return

        if route == "status":
            self._status(query)
            return

        if route == "cron/cleanup":
            # Vercel Cron 會帶 Authorization: Bearer <CRON_SECRET>
            if not CRON_SECRET or not hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {CRON_SECRET}"):
                self._send_json(404, {"error": "Not Found"})
                return
            self._send_json(200, {"deleted": cleanup_stale(datetime.now(UTC))})
            return

        self._send_json(200, {"status": "ok", "app": "Carry Studio", "studio_url": f"{BASE_DOMAIN}/studio"})

    def _callback(self, query: dict[str, list[str]]) -> None:
        code = query.get("code", [""])[0]
        error = query.get("error", [""])[0]
        if error:
            msg = f"<main><div class='wrap'><h1>Sign-in was not completed</h1><p class='lead'>TikTok returned: {esc(error)} {esc(query.get('error_description', [''])[0])}</p><p><a class='btn btn-primary' href='/api/auth/login'>Try again</a></p></div></main>"
            self._send_html(400, page("Sign-in failed | Carry Studio", msg))
            return
        expected = self._cookie(STATE_COOKIE)
        got = query.get("state", [""])[0]
        if not code or not expected or not hmac.compare_digest(expected, got):
            msg = "<main><div class='wrap'><h1>Sign-in expired</h1><p class='lead'>This sign-in was not started from Carry Studio or took too long.</p><p><a class='btn btn-primary' href='/api/auth/login'>Sign in again</a></p></div></main>"
            self._send_html(400, page("Sign-in expired | Carry Studio", msg))
            return
        if not CLIENT_SECRET:
            self._send_html(500, page("Error | Carry Studio", "<main><div class='wrap'><h1>Server is not configured</h1></div></main>"))
            return
        req = urllib.request.Request(
            f"{TIKTOK_API}/v2/oauth/token/",
            data=urllib.parse.urlencode(
                {"client_key": CLIENT_KEY, "client_secret": CLIENT_SECRET, "code": code, "grant_type": "authorization_code", "redirect_uri": REDIRECT_URI}
            ).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                token_json = json.loads(resp.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            token_json = {}
        access_token = str(token_json.get("access_token", ""))
        if not access_token:
            msg = "<main><div class='wrap'><h1>Sign-in failed</h1><p class='lead'>TikTok did not return an access token. Please try again.</p><p><a class='btn btn-primary' href='/api/auth/login'>Sign in again</a></p></div></main>"
            self._send_html(400, page("Sign-in failed | Carry Studio", msg))
            return
        # 完整 token 只放在 HttpOnly Cookie，不出現在網頁或網址；SameSite=Lax 讓從 TikTok 轉回來的第一個頁面能帶到，
        # 但別的網站送來的 POST 不會帶（另外寫入類請求還檢查 Origin）。伺服器不保存 token。
        self._redirect(
            "/studio",
            [
                ("Set-Cookie", f"{STATE_COOKIE}=; Path=/api; Max-Age=0; HttpOnly; Secure; SameSite=Lax"),
                ("Set-Cookie", f"{TOKEN_COOKIE}={access_token}; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; Secure; SameSite=Lax"),
            ],
        )

    def _status(self, query: dict[str, list[str]]) -> None:
        token = self._cookie(TOKEN_COOKIE)
        publish_id = query.get("publish_id", [""])[0]
        if not token or not publish_id:
            self._send_json(400, {"error": "Missing sign-in or publish_id"})
            return
        res = tiktok_json("POST", "/v2/post/publish/status/fetch/", token, {"publish_id": publish_id})
        data = res.get("data") or {}
        status = str(data.get("status", ""))
        batch = self._cookie(BATCH_COOKIE)
        if status in DONE_STATUSES and BATCH_RE.match(batch or ""):
            try:
                delete_batch(batch)  # TikTok 已經抓完照片，暫存檔立刻刪除
            except Exception:  # noqa: BLE001 刪除失敗交給每日清理
                pass
        self._send_json(200, {"status": status, "fail_reason": data.get("fail_reason", "")})

    # ---- POST ----
    def do_POST(self) -> None:
        route, query = self._route()
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length > MAX_PHOTO_BYTES:
            self._send_json(413, {"error": "Photo is too large (max 4 MB after resizing)"})
            return
        body = self.rfile.read(length) if length else b""
        if route not in ("batch", "upload", "publish"):
            self._send_json(404, {"error": "Not Found"})
            return
        if not self._same_origin():
            self._send_json(403, {"error": "Requests from other websites are not accepted"})
            return
        token = self._cookie(TOKEN_COOKIE)
        if not token:
            self._send_json(401, {"error": "Your session has expired. Please sign in again."})
            return

        if route == "batch":
            # 每次送出用一個新的隨機資料夾；舊資料夾若還在就順手刪掉
            old = self._cookie(BATCH_COOKIE)
            if BATCH_RE.match(old or ""):
                try:
                    delete_batch(old)
                except Exception:  # noqa: BLE001
                    pass
            batch = secrets.token_urlsafe(18)
            self._send_json(200, {"ok": True}, [("Set-Cookie", f"{BATCH_COOKIE}={batch}; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; Secure; SameSite=Lax")])
            return

        batch = self._cookie(BATCH_COOKIE)
        if not BATCH_RE.match(batch or ""):
            self._send_json(400, {"error": "Upload session missing. Please try again."})
            return

        if route == "upload":
            try:
                index = int(query.get("i", ["0"])[0])
            except ValueError:
                index = 0
            if not 1 <= index <= MAX_PHOTOS:
                self._send_json(400, {"error": f"You can send up to {MAX_PHOTOS} photos"})
                return
            if not body.startswith(b"\xff\xd8\xff"):
                self._send_json(400, {"error": "Only JPEG photos can be uploaded"})
                return
            try:
                blob_put(f"{batch_prefix(batch)}slide_{index:02d}.jpg", body)
            except Exception:  # noqa: BLE001
                self._send_json(502, {"error": "Could not store the photo. Please try again."})
                return
            self._send_json(200, {"ok": True})
            return

        # publish
        try:
            data = json.loads(body.decode("utf-8") or "{}")
        except ValueError:
            data = {}
        title = str(data.get("title", "")).strip()
        description = str(data.get("description", "")).strip()
        try:
            urls = photo_urls(blob_list(batch_prefix(batch)))
        except Exception:  # noqa: BLE001
            urls = []
        if not urls:
            self._send_json(400, {"error": "No photos found. Please add photos and try again."})
            return
        if data.get("mode") == "direct":
            # 隱私選項以 TikTok 當下回傳的為準（審核通過前只有「只有自己」）
            options = [o for o in creator_info(token).get("privacy_level_options", []) if o in PRIVACY_LABELS]
            try:
                payload = build_direct_payload(urls, title, description, data, options)
            except DirectPostError as exc:
                self._send_json(400, {"error": str(exc)})
                return
        else:
            payload = build_payload(urls, title, description)
        res = tiktok_json("POST", "/v2/post/publish/content/init/", token, payload)
        publish_id = (res.get("data") or {}).get("publish_id")
        if not publish_id:
            try:
                delete_batch(batch)  # TikTok 沒收下，照片不會被抓，立刻刪掉
            except Exception:  # noqa: BLE001 刪除失敗交給每日清理
                pass
            err = res.get("error") or {}
            what = "TikTok did not accept the post" if data.get("mode") == "direct" else "TikTok did not accept the draft"
            self._send_json(502, {"error": tiktok_error_text(err, what), "code": err.get("code", "")})
            return
        self._send_json(200, {"publish_id": publish_id, "photos": len(urls)})
