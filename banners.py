"""Баннеры kelv.

Статичные PNG приходят из избранного (экспорт Figma). Динамические TODAY/STATUS
собираются локально из тех же цветов и шрифта, чтобы бот не зависел от внешнего
рендер-сервиса. Pillow необязателен: если его нет, динамические баннеры просто
не отправляются, остальная работа бота продолжается.
"""

import base64
import io
import os
import pickle
import struct
import sys
import zlib

_HERE = os.path.dirname(os.path.abspath(__file__))
# На телефоне PIL может быть только у другого пользователя — возим свою копию
_VENDOR = os.path.join(_HERE, "vendor")
if os.path.isdir(_VENDOR) and _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)
# Локально бот лежит в <project>/kelv/, а ассеты в <project>/assets/.
# На телефоне бот лежит в ~/kelv/, а ассеты в ~/kelv/assets/. Поддерживаем оба.
_CANDIDATES = [
    os.environ.get("KELV_ASSETS"),
    os.path.join(_HERE, "assets"),
    os.path.normpath(os.path.join(_HERE, "..", "assets")),
]
ASSETS = next((p for p in _CANDIDATES if p and os.path.isdir(os.path.join(p, "banners"))),
              _CANDIDATES[1])
BANNER_DIR = os.path.join(ASSETS, "banners")
FONT_DIR = os.path.join(ASSETS, "fonts")

# статичные баннеры 1600x1000 из избранного
STATIC = {
    "start": "kelv.png",      # KELV / from now until forever
    "review": "review.png",   # REVIEW / difference only
    "commit": "commit.png",   # COMMIT
    "files": "files.png",     # FILES
}

BG = (23, 23, 23)  # #171717 — как в Figma


def _font(name, size):
    from PIL import ImageFont
    path = os.path.join(FONT_DIR, name)
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default(size=size)


def _center(draw, text, font, cy, width=1600):
    """Текст по горизонтали, центр строки на cy."""
    box = draw.textbbox((0, 0), text, font=font)
    tw = box[2] - box[0]
    th = box[3] - box[1]
    draw.text(((width - tw) / 2 - box[0], cy - th / 2 - box[1]), text,
              font=font, fill=(255, 255, 255))


def _subtitle(key, values):
    v = values or {}
    if key == "today":
        return f"day {v.get('day', 'x')} | streak {v.get('streak', 'y')}"
    return (f"streak {v.get('streak', 'x')} | frosts {v.get('frosts', 'x')} "
            f"| budget {v.get('budget', 'x')}")


def render_dynamic(key, values=None):
    """TODAY / STATUS: подставляем живые значения в шаблон из Figma."""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return _render_no_pil(key, values)
    v = values or {}
    title = "TODAY" if key == "today" else "STATUS"
    sub = _subtitle(key, v)
    if key == "today":
        title_size, sub_size, title_y, sub_y = 370, 100, 350, 615
    else:
        title_size, sub_size, title_y, sub_y = 330, 80, 355, 620

    im = Image.new("RGB", (1600, 1000), BG)
    d = ImageDraw.Draw(im)
    f_title = _font("Goldman-Bold.ttf", title_size)
    # заголовок не должен вылезать за край, если строка длиннее шаблона
    while d.textbbox((0, 0), title, font=f_title)[2] > 1500 and title_size > 100:
        title_size -= 10
        f_title = _font("Goldman-Bold.ttf", title_size)
    _center(d, title, f_title, title_y)
    f_sub = _font("Goldman-Regular.ttf", sub_size)
    while d.textbbox((0, 0), sub, font=f_sub)[2] > 1500 and sub_size > 36:
        sub_size -= 4
        f_sub = _font("Goldman-Regular.ttf", sub_size)
    _center(d, sub, f_sub, sub_y)

    logo = os.path.join(BANNER_DIR, "k-logo.png")
    if os.path.isfile(logo):
        mark = Image.open(logo).convert("RGB")
        im.paste(mark, (15, 925))

    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


# --- рендер без Pillow: растровые глифы + PNG через zlib (только stdlib) ---
try:
    from font_data import FONT_BLOB
    _FONT = pickle.loads(zlib.decompress(base64.b64decode(FONT_BLOB)))
except Exception:
    _FONT = None

_BLEND = bytes(BG[0] + (255 - BG[0]) * a // 255 for a in range(256))

def _paste_bitmap(buf, width, height, glyph, x0, y0):
    """Альфа-смешивание серых глифов: края остаются сглаженными."""
    w, h, rows = glyph[0], glyph[1], glyph[2]
    x0, y0 = int(x0), int(y0)
    for y, row in enumerate(rows):
        yy = y0 + y
        if yy < 0 or yy >= height:
            continue
        base = yy * width * 3
        for x in range(w):
            a = row[x]
            if not a:
                continue
            xx = x0 + x
            if 0 <= xx < width:
                i = base + xx * 3
                c = _BLEND[a]
                buf[i] = buf[i + 1] = buf[i + 2] = c

def _text_width(glyphs, text):
    return sum(glyphs[ch][5] for ch in text if ch in glyphs)

def _scale_bitmap(glyph, factor):
    w, h, rows, left, top, advance = glyph
    nw, nh = max(1, round(w * factor)), max(1, round(h * factor))
    out = []
    for ny in range(nh):
        sy = min(h - 1, int(ny / factor))
        out.append(bytes(rows[sy][min(w - 1, int(nx / factor))] for nx in range(nw)))
    return nw, nh, out, round(left * factor), round(top * factor), advance * factor

def _png_bytes(width, height, buf):
    raw = b"".join(b"\x00" + bytes(buf[y * width * 3:(y + 1) * width * 3])
                   for y in range(height))
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))

def _render_no_pil(key, values):
    if not _FONT:
        return None
    width, height = 1600, 1000
    buf = bytearray(bytes(BG) * (width * height))
    title = _FONT["titles"]["TODAY" if key == "today" else "STATUS"]
    _paste_bitmap(buf, width, height, title,
                  (width - title[0]) // 2, (350 if key == "today" else 355) - title[1] // 2)
    sub = _subtitle(key, values)
    glyphs = _FONT["sub"]
    # В Figma STATUS мельче: 80px против 100px у TODAY
    base = 0.8 if key == "status" else 1.0
    factor = min(base, 1500.0 / max(1, _text_width(glyphs, sub) * base))
    if factor < 0.999:
        glyphs = {ch: _scale_bitmap(g, factor) for ch, g in glyphs.items()}
    x = (width - _text_width(glyphs, sub)) // 2
    baseline = 638
    for ch in sub:
        glyph = glyphs.get(ch)
        if glyph:
            _paste_bitmap(buf, width, height, glyph, x + glyph[3], baseline + glyph[4])
            x += glyph[5]
    _paste_bitmap(buf, width, height, _FONT["logo"], 15, 925)
    return _png_bytes(width, height, buf)

def banner_bytes(key, values=None):
    """PNG-байты баннера по ключу; None — баннер недоступен."""
    if key in STATIC:
        path = os.path.join(BANNER_DIR, STATIC[key])
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError:
            return None
    if key in ("today", "status"):
        try:
            data = render_dynamic(key, values)
            if data:
                return data
        except Exception:
            pass
        # На телефоне PIL может отсутствовать — используем заранее
        # сгенерированный баннер с теми же плейсхолдерами из Figma.
        return _read(os.path.join(BANNER_DIR, key + ".png"))
    return None

def _read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None
