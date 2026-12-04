"""用「真實截圖」組成 TikTok App Review 的端到端示範影片（1920x1080 MP4 / H.264）。

每個畫面都是實際執行中的公開網站（studio.carry-digital-nomad.in.net）截圖，沒有任何畫出來的假畫面。
只有標題卡、結尾卡是版面設計。

用法：uv run python scripts/build_demo_video.py --shots <截圖資料夾> --out artifacts/carry_studio_demo.mp4
截圖檔名：
- 本機 Chrome 無介面模式 1920 寬：site_home / site_home_full / site_privacy / site_terms / studio_signed_out / tiktok_authorize（.png）
- 登入後在瀏覽器擷取：studio_signed_in / studio_photos / studio_caption / studio_sent（.jpg）
"""

from __future__ import annotations

import argparse
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H, FPS, XFADE = 1920, 1080, 30, 0.6
BG, PANEL, INK, MUTED, ACCENT = (13, 17, 23), (28, 34, 44), (240, 244, 250), (150, 160, 175), (232, 120, 72)


def font(size: int, bold: bool = False, mono: bool = False) -> ImageFont.FreeTypeFont:
    names = ("consolab.ttf" if bold else "consola.ttf",) if mono else (("segoeuib.ttf", "arialbd.ttf") if bold else ("segoeui.ttf", "arial.ttf"))
    for n in (*names, "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(n, size)
        except OSError:
            continue
    return ImageFont.load_default()


def wrap(d: ImageDraw.ImageDraw, text: str, f: ImageFont.FreeTypeFont, width: int) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if d.textlength(trial, font=f) <= width:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    return [*lines, cur] if cur else lines


def caption_bar(d: ImageDraw.ImageDraw, step: str, text: str) -> None:
    d.rectangle((0, 980, W, H), fill=(10, 13, 18))
    chip = font(26, bold=True)
    cw = d.textlength(step, font=chip) + 36
    d.rounded_rectangle((60, 1006, 60 + cw, 1050), radius=10, fill=ACCENT)
    d.text((78, 1010), step, font=chip, fill=(20, 14, 10))
    f = font(30)
    lines = wrap(d, text, f, W - 60 - cw - 60 - 30)[:2]
    y = 1000 if len(lines) == 2 else 1013
    for ln in lines:
        d.text((60 + cw + 30, y), ln, font=f, fill=INK)
        y += 38


def shot_scene(path: Path, url: str, step: str, text: str, crop: tuple[int, int, int, int] | None = None) -> Image.Image:
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((120, 14, W - 120, 66), radius=14, fill=PANEL)
    d.text((152, 21), url, font=font(28), fill=INK)
    raw = Image.open(path).convert("RGB")
    if crop:  # 網站頁面內容很窄，放大裁切到內容區（16:9）才看得清楚
        raw = raw.crop(crop)
    shot = raw.resize((1584, 891), Image.Resampling.LANCZOS)
    im.paste(shot, ((W - 1584) // 2, 84))
    d.rectangle(((W - 1584) // 2 - 1, 83, (W + 1584) // 2, 975), outline=(60, 70, 85))
    caption_bar(d, step, text)
    return im


def card(title: str, lines: list[str], footer: str = "") -> Image.Image:
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    d.text((160, 150), title, font=font(96, bold=True), fill=INK)
    d.rectangle((160, 280, 460, 286), fill=ACCENT)
    y = 340
    for ln in lines:
        for part in wrap(d, ln, font(42), W - 320):
            d.text((160, y), part, font=font(42), fill=(205, 212, 224))
            y += 62
        y += 14
    if footer:
        d.text((160, H - 120), footer, font=font(30), fill=MUTED)
    return im


def log_scene(step: str, text: str, header: str, rows: list[str]) -> Image.Image:
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    d.text((120, 60), header, font=font(36, bold=True), fill=INK)
    d.rounded_rectangle((120, 140, W - 120, 900), radius=18, fill=(8, 10, 14), outline=(50, 60, 75))
    y = 180
    for ln in rows:
        d.text((170, y), ln, font=font(34, mono=True), fill=(170, 230, 190) if ln.startswith("->") else (210, 215, 225))
        y += 58
    caption_bar(d, step, text)
    return im


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args()
    S, site = a.shots, "https://studio.carry-digital-nomad.in.net"

    pane = (7, 0, 793, 442)  # 瀏覽器窗格截圖 800x442 → 裁成 16:9
    scenes: list[tuple[Image.Image, float]] = [
        (
            card(
                "Carry Studio",
                [
                    "A free web tool for TikTok creators: sign in with TikTok, add photos, write a title and caption, and send them to your own TikTok inbox as a photo carousel draft.",
                    f"Website: {site}",
                    "TikTok products: Login Kit, Content Posting API (Upload to TikTok). Scopes: user.info.basic, video.upload.",
                    "Recorded from the live website in the TikTok Sandbox.",
                ],
            ),
            7,
        ),
        (shot_scene(S / "site_home.png", f"{site}/", "STEP 1", "The public website (the Web URL in our app settings). Anyone can open Carry Studio from here."), 5),
        (shot_scene(S / "site_home_full.png", f"{site}/#features", "STEP 1", "Features: sign in with TikTok, up to 35 photos, order and cover, title and caption, send to TikTok drafts.", (400, 770, 1520, 1400)), 6),
        (shot_scene(S / "site_home_full.png", f"{site}/#how-it-works", "STEP 1", "How it works: sign in, add photos, write a title and caption, then review and post in the TikTok app.", (400, 1470, 1520, 2100)), 6),
        (shot_scene(S / "site_home_full.png", f"{site}/#tiktok", "STEP 1", "TikTok integration: what each scope is used for, and what we never do (no public posting on the user's behalf).", (400, 2440, 1520, 3070)), 7),
        (shot_scene(S / "site_privacy.png", f"{site}/privacy/", "STEP 1", "Privacy Policy: the token stays in the user's browser for one hour; photos are deleted once TikTok has received them.", (500, 100, 1420, 618)), 6),
        (shot_scene(S / "site_terms.png", f"{site}/terms/", "STEP 1", "Terms of Service: users must own their content; Carry Studio only sends drafts and never posts publicly.", (500, 100, 1420, 618)), 6),
        (shot_scene(S / "studio_signed_out.png", f"{site}/studio", "STEP 2", "Login Kit. The user clicks 'Continue with TikTok'. We request only user.info.basic and video.upload.", (440, 0, 1480, 585)), 6),
        (shot_scene(S / "tiktok_authorize.png", "https://www.tiktok.com/v2/auth/authorize/?client_key=sbaw...&scope=user.info.basic,video.upload", "STEP 2", "TikTok's own sign-in and authorization page opens. The user signs in and authorizes Carry Studio."), 6),
        (shot_scene(S / "studio_signed_in.jpg", f"{site}/studio", "STEP 3", "Signed in. user.info.basic shows the connected account's display name and profile photo (top right).", pane), 7),
        (shot_scene(S / "studio_photos.jpg", f"{site}/studio", "STEP 4", "The user adds photos (here 6 photos), can reorder or remove them, and the first photo is the cover.", pane), 7),
        (shot_scene(S / "studio_caption.jpg", f"{site}/studio", "STEP 4", "The user writes a title and caption, then clicks 'Send to my TikTok inbox'.", pane), 6),
        (shot_scene(S / "studio_sent.jpg", f"{site}/studio", "STEP 5", "Content Posting API (video.upload, MEDIA_UPLOAD): TikTok reports SEND_TO_USER_INBOX. The draft is now in the user's TikTok inbox.", pane), 8),
        (
            card(
                "In the TikTok app",
                [
                    "The carousel arrives in the user's TikTok inbox as a draft.",
                    "The user edits it, chooses who can see it, and taps Post. Carry Studio never posts on its own.",
                    "Uploaded photos are deleted as soon as TikTok has received them.",
                ],
                "All screens in this video are captured from the live website.",
            ),
            7,
        ),
    ]

    a.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        inputs: list[str] = []
        for i, (im, secs) in enumerate(scenes):
            p = Path(tmp) / f"s{i:02d}.png"
            im.save(p)
            inputs += ["-loop", "1", "-t", f"{secs + XFADE}", "-i", str(p)]
        chain, label, offset = [], "[0:v]", 0.0
        for i in range(1, len(scenes)):
            offset += scenes[i - 1][1]
            out = f"[v{i}]"
            chain.append(f"{label}[{i}:v]xfade=transition=fade:duration={XFADE}:offset={offset:.2f}{out}")
            label = out
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *inputs,
            "-filter_complex", ";".join(chain), "-map", label,
            "-r", str(FPS), "-c:v", "libx264", "-preset", "slow", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(a.out),
        ]  # fmt: skip
        subprocess.run(cmd, check=True)
    total = sum(s for _, s in scenes)
    print(f"完成：{a.out}（約 {total} 秒，{a.out.stat().st_size / 1024 / 1024:.1f} MB）")


if __name__ == "__main__":
    main()
