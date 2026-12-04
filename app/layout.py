"""照片＋程式排字的固定版型（TEXT_RENDER_MODE=overlay）。

AI 只負責生「沒有任何文字」的背景照片，標題、內文、頁碼、品牌全部由這裡用系統字型疊上去：
- 文字一定正確（不會有生圖模型畫錯的越南文聲調或中文錯字），不需要 OCR；
- 字型、字級、配色、位置每篇一致，像有品牌套件；
- 換封面標題或修字只要重新排字，不必重畫照片。

版面依 TikTok 照片模式的介面留白：右側 130px 是頭像／愛心／收藏按鈕，底部 160px 是標題與說明文字。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from app.media import EXPECTED_HEIGHT, EXPECTED_WIDTH

W, H = EXPECTED_WIDTH, EXPECTED_HEIGHT
LEFT, RIGHT = 84, W - 130  # 與 production.SAFE_ZONE 一致
TOP, BOTTOM = 110, H - 160
ACCENT = (250, 196, 112)  # 品牌暖金
TEXT = (255, 255, 255)
MUTED = (225, 228, 235)

# 粗體優先（標題要有份量）；每個文字系統都退回一般字重
BOLD_FONTS: dict[str, list[str]] = {
    "latin": [
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ],
    "cjk": [
        "C:/Windows/Fonts/msjhbd.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    ],
    "thai": [
        "C:/Windows/Fonts/leelawbd.ttf",
        "C:/Windows/Fonts/LeelaUIb.ttf",
    ],
}
REGULAR_FONTS: dict[str, list[str]] = {
    "latin": ["C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/arial.ttf"],
    "cjk": ["C:/Windows/Fonts/msjh.ttc"],
    "thai": ["C:/Windows/Fonts/leelawui.ttf", "C:/Windows/Fonts/LeelawUI.ttf"],
}


def _font(size: int, script: str, *, bold: bool) -> ImageFont.FreeTypeFont:
    from app.production import load_script_font

    for candidate in (BOLD_FONTS if bold else REGULAR_FONTS).get(script, []):
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return load_script_font(size, script)  # 找不到會丟 FONT_NOT_FOUND，不退回會破字的點陣字型


# 拉丁字母（含越南文）與數字連在一起當一個字詞；中文、日文、泰文等每個字都可以斷行
_TOKEN_RE = re.compile(r"\s+|[^\s฀-๿⺀-鿿가-힯豈-﫿＀-￯]+|.")
_NO_LINE_START = set("，。、；：！？）」』》,.;:!?)")


def _script_of(text: str) -> str:
    """判斷一段短文字該用哪種字型：有中日韓字用 cjk、有泰文用 thai，其他用 latin（含越南文）。"""
    if re.search(r"[⺀-鿿가-힯豈-﫿]", text):
        return "cjk"
    if re.search(r"[฀-๿]", text):
        return "thai"
    return "latin"


def wrap_text(text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    """依實際像素寬度換行：英文、越南文按字詞斷，中文、泰文可逐字斷，中英混排也不會提早斷行。"""
    lines: list[str] = []
    for para in str(text).split("\n"):
        line = ""
        for tok in _TOKEN_RE.findall(para.strip()):
            trial = line + tok
            if font.getlength(trial.rstrip()) <= max_width or not line.strip():
                line = trial
            elif tok in _NO_LINE_START:
                line = trial  # 標點不放在行首，允許稍微超出
            elif tok.isspace():
                lines.append(line.rstrip())
                line = ""
            else:
                lines.append(line.rstrip())
                line = tok
            # 單一字詞比整行還寬：硬切
            while font.getlength(line.rstrip()) > max_width * 1.04 and len(line.strip()) > 1:
                cut = len(line)
                while cut > 1 and font.getlength(line[:cut]) > max_width:
                    cut -= 1
                lines.append(line[:cut].rstrip())
                line = line[cut:].lstrip()
        if line.strip():
            lines.append(line.rstrip())
    return lines


@dataclass
class _Block:
    lines: list[str]
    font: ImageFont.FreeTypeFont
    line_h: int

    @property
    def height(self) -> int:
        return len(self.lines) * self.line_h


def _fit_block(text: str, script: str, *, start: int, minimum: int, max_lines: int, bold: bool, max_height: int) -> _Block:
    """從 start 字級往下縮，直到行數與高度都放得下。"""
    size = start
    while True:
        font = _font(size, script, bold=bold)
        lines = wrap_text(text, font, RIGHT - LEFT)
        block = _Block(lines, font, int(size * 1.28))
        if (len(lines) <= max_lines and block.height <= max_height) or size <= minimum:
            if len(lines) > max_lines:
                block.lines = [*lines[: max_lines - 1], lines[max_lines - 1].rstrip(" ,.;:，。") + "…"]
            return block
        size -= 2


def fit_background(src: Path | Image.Image) -> Image.Image:
    """任何尺寸的照片置中裁成 1080×1350。"""
    im = Image.open(src) if isinstance(src, Path) else src
    try:
        return ImageOps.fit(im.convert("RGB"), (W, H), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    finally:
        if isinstance(src, Path):
            im.close()


def _scrim(height_ratio: float, strength: int) -> Image.Image:
    """底部由透明漸深的黑色遮罩，讓白字在任何照片上都看得清楚。"""
    mask = Image.new("L", (1, H), 0)
    start = int(H * (1 - height_ratio))
    for y in range(start, H):
        t = (y - start) / max(H - start, 1)
        mask.putpixel((0, y), int(strength * min(1.0, t * 1.15) ** 1.3))
    layer = Image.new("RGBA", (W, H), (8, 10, 18, 0))
    layer.putalpha(mask.resize((W, H)))
    return layer


def _top_shade() -> Image.Image:
    mask = Image.new("L", (1, H), 0)
    for y in range(0, 240):
        mask.putpixel((0, y), int(120 * (1 - y / 240) ** 1.6))
    layer = Image.new("RGBA", (W, H), (8, 10, 18, 0))
    layer.putalpha(mask.resize((W, H)))
    return layer


def render_overlay_slide(
    background: Image.Image,
    *,
    index: int,
    total: int,
    headline: str,
    body: str,
    script: str,
    brand: str = "",
    handle: str = "",
) -> Image.Image:
    """在照片上排出一頁。第 1 頁是封面：只放大標題（加副標）；其他頁是標題＋內文；最後一頁加上帳號提示。"""
    is_cover = index == 1
    canvas = fit_background(background).convert("RGBA")
    canvas = Image.alpha_composite(canvas, _top_shade())
    canvas = Image.alpha_composite(canvas, _scrim(0.72 if is_cover else 0.66, 236 if is_cover else 226))
    draw = ImageDraw.Draw(canvas)

    # 頂部：品牌（左）與頁碼（右，避開右側按鈕列）
    # 品牌字樣依它自己的文字挑字型（中文頁上的越南文品牌名不能用中文字型，會缺聲調字）
    small = _font(28, _script_of(brand), bold=True)
    if brand:
        draw.text((LEFT, TOP - 40), brand, font=small, fill=MUTED, stroke_width=2, stroke_fill=(0, 0, 0))
    page = f"{index}/{total}"
    draw.text((RIGHT - small.getlength(page), TOP - 40), page, font=small, fill=MUTED, stroke_width=2, stroke_fill=(0, 0, 0))

    avail = BOTTOM - 60 - int(H * 0.36)  # 文字區：畫面下方約 45%
    if is_cover:
        head = _fit_block(headline, script, start=84, minimum=52, max_lines=4, bold=True, max_height=int(avail * 0.72))
        sub = _fit_block(body, script, start=38, minimum=30, max_lines=3, bold=False, max_height=avail - head.height - 24) if body else None
    else:
        head = _fit_block(headline, script, start=58, minimum=40, max_lines=3, bold=True, max_height=int(avail * 0.42))
        sub = _fit_block(body, script, start=40, minimum=28, max_lines=7, bold=False, max_height=avail - head.height - 30) if body else None

    blocks_h = head.height + ((sub.height + (24 if is_cover else 30)) if sub else 0)
    footer_room = 56 if handle else 0
    y = BOTTOM - footer_room - blocks_h

    # 標題上方的短色條，固定品牌記號
    draw.rounded_rectangle([LEFT, y - 30, LEFT + 72, y - 20], radius=5, fill=ACCENT)
    for line in head.lines:
        draw.text((LEFT, y), line, font=head.font, fill=ACCENT if is_cover else TEXT, stroke_width=2, stroke_fill=(0, 0, 0, 160))
        y += head.line_h
    if sub:
        y += 24 if is_cover else 30
        for line in sub.lines:
            draw.text((LEFT, y), line, font=sub.font, fill=TEXT if is_cover else MUTED, stroke_width=1, stroke_fill=(0, 0, 0, 140))
            y += sub.line_h

    if handle:
        foot = _font(28, "latin", bold=False)
        draw.text((LEFT, BOTTOM - 40), handle, font=foot, fill=MUTED, stroke_width=1, stroke_fill=(0, 0, 0))
    return canvas.convert("RGB")
