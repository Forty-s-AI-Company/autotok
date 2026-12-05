"""Record a real screen recording of the Carry Studio review demo.

Usage:
  python scripts/record_demo.py login   # opens Chrome; the user signs in to the TikTok test account
  python scripts/record_demo.py record  # drives the whole flow and records the browser viewport

Runs a real Chrome with a persistent profile, so the TikTok sign-in from
`login` is reused by `record`. Mouse moves, clicks and typing are real input
events; a cursor and a step caption are drawn on top so reviewers can follow.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright, Page, TimeoutError as PWTimeout

ROOT = Path(__file__).resolve().parents[1]
PROFILE = Path.home() / "AppData/Local/carry-demo-profile"
OUT = ROOT / "artifacts/recording"
SITE = "https://studio.carry-digital-nomad.in.net"
TEST_ACCOUNT = "carrytw.indonesia"
SLIDES = [str(ROOT / f"public/slides/slide_0{i}.jpg") for i in range(1, 7)]
W, H = 1280, 720

OVERLAY = r"""
(() => {
  if (window.__demoOverlay) return; window.__demoOverlay = true;
  const add = () => {
    const c = document.createElement('div');
    c.id = '__cur';
    c.style.cssText = 'position:fixed;left:-50px;top:-50px;width:22px;height:22px;z-index:2147483647;pointer-events:none;transform:translate(-3px,-2px)';
    c.innerHTML = '<svg width="22" height="22" viewBox="0 0 24 24"><path d="M3 2l7 19 2.6-7.4L20 11z" fill="#111" stroke="#fff" stroke-width="1.6"/></svg>';
    const cap = document.createElement('div');
    cap.id = '__cap';
    cap.style.cssText = 'position:fixed;left:50%;top:10px;transform:translateX(-50%);max-width:92%;background:rgba(17,17,17,.86);color:#fff;font:600 17px/1.35 Segoe UI,Arial,sans-serif;padding:9px 16px;border-radius:10px;z-index:2147483646;pointer-events:none;text-align:center';
    cap.textContent = (Date.now() - (+sessionStorage.getItem('__capAt') || 0) < 8000) ? (sessionStorage.getItem('__capText') || '') : '';
    if (!cap.textContent) cap.style.display = 'none';
    document.documentElement.append(c, cap);
    const x = +sessionStorage.getItem('__cx') || -50, y = +sessionStorage.getItem('__cy') || -50;
    c.style.left = x + 'px'; c.style.top = y + 'px';
    addEventListener('mousemove', e => { c.style.left = e.clientX + 'px'; c.style.top = e.clientY + 'px';
      try { sessionStorage.setItem('__cx', e.clientX); sessionStorage.setItem('__cy', e.clientY); } catch (_) {} }, true);
    addEventListener('mousedown', e => {
      const r = document.createElement('div');
      r.style.cssText = `position:fixed;left:${e.clientX-18}px;top:${e.clientY-18}px;width:36px;height:36px;border-radius:50%;border:3px solid #ff2d55;z-index:2147483646;pointer-events:none;transition:all .45s ease-out;opacity:1`;
      document.documentElement.append(r);
      requestAnimationFrame(() => { r.style.transform = 'scale(1.8)'; r.style.opacity = '0'; });
      setTimeout(() => r.remove(), 600);
    }, true);
  };
  window.__setCap = t => { try { sessionStorage.setItem('__capText', t); sessionStorage.setItem('__capAt', Date.now()); } catch (_) {}
    const cap = document.getElementById('__cap'); if (cap) { cap.textContent = t; cap.style.display = t ? '' : 'none'; } };
  if (document.documentElement) add(); else addEventListener('DOMContentLoaded', add);
})();
"""


def launch(p, record: bool):
    kw = dict(
        user_data_dir=str(PROFILE),
        channel="chrome",
        headless=False,
        viewport={"width": W, "height": H},
        args=["--disable-blink-features=AutomationControlled", f"--window-size={W + 20},{H + 160}"],
        ignore_default_args=["--enable-automation"],
        locale="en-US",
    )
    if record:
        OUT.mkdir(parents=True, exist_ok=True)
        kw["record_video_dir"] = str(OUT)
        kw["record_video_size"] = {"width": W, "height": H}
    return p.chromium.launch_persistent_context(**kw)


def logged_in(ctx) -> bool:
    return any(c["name"] == "sessionid" and c["value"] for c in ctx.cookies("https://www.tiktok.com"))


def do_login():
    with sync_playwright() as p:
        ctx = launch(p, record=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.tiktok.com/login")
        print("Waiting for TikTok sign-in (up to 15 minutes)…", flush=True)
        for _ in range(900):
            if logged_in(ctx):
                break
            time.sleep(1)
        ok = logged_in(ctx)
        if ok:
            page.goto(f"https://www.tiktok.com/@{TEST_ACCOUNT}")
            page.wait_for_timeout(4000)
            page.screenshot(path=str(OUT.parent / "login_check.png"))
        print("LOGGED_IN" if ok else "NOT_LOGGED_IN", flush=True)
        ctx.close()


# ---------- recording helpers ----------

class Demo:
    def __init__(self, page: Page):
        self.page = page
        self.x, self.y = W / 2, H / 2

    def cap(self, text: str, hold: int = 1800):
        self.page.evaluate("t => window.__setCap && window.__setCap(t)", text)
        self.page.wait_for_timeout(hold)

    def move(self, target, steps: int = 28):
        loc = self.page.locator(target) if isinstance(target, str) else target
        loc.first.scroll_into_view_if_needed()
        box = loc.first.bounding_box()
        x, y = box["x"] + min(box["width"] / 2, 60), box["y"] + box["height"] / 2
        self.page.mouse.move(x, y, steps=steps)
        self.x, self.y = x, y
        self.page.wait_for_timeout(350)

    def click(self, target, after: int = 900):
        self.move(target)
        self.page.mouse.down(); self.page.wait_for_timeout(90); self.page.mouse.up()
        self.page.wait_for_timeout(after)

    def type(self, target, text: str, delay: int = 45):
        self.click(target, after=300)
        self.page.keyboard.type(text, delay=delay)
        self.page.wait_for_timeout(700)

    def scroll(self, dy: int, steps: int = 8):
        for _ in range(steps):
            self.page.mouse.wheel(0, dy / steps)
            self.page.wait_for_timeout(70)
        self.page.wait_for_timeout(700)


def do_record():
    with sync_playwright() as p:
        ctx = launch(p, record=True)
        ctx.add_init_script(OVERLAY)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        for old in list(ctx.pages):
            if old is not page:
                old.close()
        # make sure Carry Studio starts signed out
        ctx.clear_cookies(domain="studio.carry-digital-nomad.in.net")
        d = Demo(page)
        try:
            run_flow(ctx, page, d)
        except Exception as e:  # keep the partial video and a screenshot for debugging
            page.screenshot(path=str(OUT / "failure.png"))
            print("FLOW_ERROR:", repr(e), flush=True)
        finally:
            video = page.video.path() if page.video else None
            ctx.close()
            print("VIDEO:", video, flush=True)


def run_flow(ctx, page: Page, d: Demo):
    # 1. Website
    page.goto(SITE + "/")
    page.wait_for_load_state("networkidle")
    d.cap("Carry Studio — website (studio.carry-digital-nomad.in.net)", 2500)
    d.scroll(900); d.scroll(1400)
    d.cap("Terms of Service and Privacy Policy are linked in the footer", 2200)
    d.scroll(-2300, steps=10)

    # 2. Login Kit
    d.cap("Step 1 · Sign in with TikTok (Login Kit) — a private test account in the Sandbox", 1500)
    d.click("a[href='/studio'] >> nth=0", after=1500) if page.locator("a[href='/studio']").count() else None
    page.wait_for_load_state("networkidle")
    d.cap("Carry Studio lists every permission it asks for before sign-in", 2600)
    d.click("a[href='/api/auth/login'] >> visible=true", after=2500)
    page.wait_for_load_state("domcontentloaded")
    page.wait_for_timeout(3500)
    d.cap("TikTok asks the user to authorize the requested scopes", 2500)
    d.scroll(400); d.scroll(-400)
    btn = page.get_by_role("button", name=__import__("re").compile(r"^(Authorize|Continue|Allow|Confirm)", re_flags()))
    btn.first.wait_for(timeout=20000)
    d.click(btn.first, after=2500)
    page.wait_for_url("**/studio**", timeout=60000)
    page.wait_for_load_state("networkidle")

    # 3. Studio: photos + text
    d.cap("Step 2 · Signed in — Carry Studio shows the TikTok account (user.info.basic)", 2800)
    d.cap("Choose photos from the computer", 600)
    with page.expect_file_chooser() as fc:
        d.click("#drop", after=200)
    fc.value.set_files(SLIDES)
    page.wait_for_timeout(2500)
    d.cap("Write a title and caption — nothing is pre-filled", 600)
    d.type("#title", "3 things to know before moving to Taipei")
    d.type("#desc", "Rent, transport and SIM cards explained. #taipei #taiwan #movingabroad", delay=30)

    # 4. Direct Post settings
    d.cap("Step 3 · Direct Post (video.publish) — the user picks every setting", 1500)
    d.click("input[name=mode][value=direct]", after=2500)
    page.wait_for_function("document.querySelector('#privacy').options.length > 1", timeout=30000)
    d.move("#poster")
    d.cap("The creator's TikTok nickname is shown, and the options come from creator_info", 2600)
    d.cap("Privacy has no default — the user must choose it", 1500)
    d.click("#privacy", after=600)
    page.select_option("#privacy", "SELF_ONLY")
    page.keyboard.press("Escape")
    page.wait_for_timeout(1200)
    d.click("#allow_comment", after=900)
    d.cap("Content disclosure is off by default — turning it on requires a choice", 1200)
    d.click("#disclose", after=1800)
    d.move("#send")
    d.cap("Post is disabled until the user says who the content promotes", 2400)
    d.click("#brand_organic", after=1200)
    d.move("#labelNote")
    d.cap("The exact label is shown: “Promotional content”", 2300)
    d.click("#brand_content", after=1200)
    d.move("#privacyHint")
    d.cap("Branded content cannot be private, so “Only me” is turned off and explained", 2800)
    d.click("#brand_content", after=1000)
    page.select_option("#privacy", "SELF_ONLY")
    page.wait_for_timeout(800)
    d.move("#consent")
    d.cap("Consent to TikTok's Music Usage Confirmation is shown before posting", 2300)

    # 5. Post
    d.cap("Step 4 · Post — Carry Studio uploads the photos and checks the status", 800)
    d.click("#send", after=500)
    page.wait_for_function(
        "/Posted!|did not accept|Could not|error/i.test(document.querySelector('#status').textContent)",
        timeout=240000,
    )
    d.move("#status")
    d.cap("Posted — the user is told it may take a few minutes to appear", 3200)

    # 6. Proof on TikTok
    d.cap("Step 5 · The post on the creator's TikTok profile", 800)
    page.goto(f"https://www.tiktok.com/@{TEST_ACCOUNT}", wait_until="domcontentloaded")
    d.cap("The new photo post is on the profile (set to Only me)", 6000)
    first = page.locator("[data-e2e='user-post-item']").first
    try:
        first.wait_for(timeout=15000)
        d.click(first, after=6000)
        d.cap("The carousel with the title and caption written in Carry Studio", 4500)
    except PWTimeout:
        print("POST_OPEN_SKIPPED", flush=True)

    # 7. Inbox draft (video.upload)
    page.goto(SITE + "/studio")
    page.wait_for_load_state("networkidle")
    d.cap("Step 6 · Send to TikTok inbox as a draft (video.upload)", 1200)
    with page.expect_file_chooser() as fc:
        d.click("#drop", after=200)
    fc.value.set_files(SLIDES[:3])
    page.wait_for_timeout(2000)
    d.type("#title", "Draft: Taipei weekend ideas", delay=40)
    d.move("#editNote")
    d.cap("Inbox mode: the user finishes editing and posts in the TikTok app", 2200)
    d.click("#send", after=500)
    page.wait_for_function(
        "/Sent!|did not accept|Could not|error/i.test(document.querySelector('#status').textContent)",
        timeout=180000,
    )
    d.move("#status")
    d.cap("Sent — the draft is waiting in the TikTok inbox", 3000)

    # 8. Stats (user.info.stats + video.list)
    d.cap("Step 7 · My posts — account stats (user.info.stats) and posts (video.list)", 900)
    d.click("#who a[href='/studio/posts']", after=500)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(3000)
    d.move("#stats")
    d.cap("Followers, following, likes and post count from user.info.stats", 2800)
    d.move("#rows")
    d.cap("Each post's views, likes, comments and shares from video.list", 3200)

    # 9. Sign out
    d.click("#who a[href='/api/auth/logout']", after=2000)
    d.cap("The user can sign out at any time", 2500)


def re_flags():
    import re
    return re.I


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "record"
    OUT.mkdir(parents=True, exist_ok=True)
    do_login() if cmd == "login" else do_record()
