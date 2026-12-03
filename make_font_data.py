#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Генерирует font_data.py: растровые глифы Goldman для рендера без PIL.

Запускать на машине, где есть Pillow. На телефоне нужен только stdlib.
"""

import base64
import os
import pickle
import zlib

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
FONTS = os.path.normpath(os.path.join(HERE, "..", "assets", "fonts"))
ASSETS = os.path.normpath(os.path.join(HERE, "..", "assets", "banners"))
BG = 23  # #171717 — фон баннера


def bitmap(image):
    """8-битные строки яркости/альфы: сглаживание сохраняется, без 'лестницы'."""
    img = image.convert("L")
    w, h = img.size
    return w, h, [img.crop((0, y, w, y + 1)).tobytes() for y in range(h)]


def logo_alpha(path):
    """Логотип на фоне #171717 -> альфа 0..255 (без серого прямоугольника)."""
    img = Image.open(path).convert("L")
    w, h = img.size
    px = img.load()
    rows = []
    for y in range(h):
        rows.append(bytes(max(0, min(255, (px[x, y] - BG) * 255 // (255 - BG)))
                          for x in range(w)))
    return w, h, rows


def text_bitmap(text, font):
    probe = Image.new("L", (4000, 1000), 0)
    d = ImageDraw.Draw(probe)
    box = d.textbbox((0, 0), text, font=font)
    d.text((0, 0), text, font=font, fill=255)
    img = probe.crop((max(0, box[0]), max(0, box[1]), box[2], box[3]))
    return bitmap(img)


def glyphs(font_path, size, chars):
    """Глифы с привязкой к общей базовой линии (anchor='ls')."""
    font = ImageFont.truetype(font_path, size)
    out = {}
    probe = Image.new("L", (600, 600), 0)
    d = ImageDraw.Draw(probe)
    for ch in chars:
        left, top, right, bottom = d.textbbox((0, 0), ch, font=font, anchor="ls")
        w, h = max(1, right - left), max(1, bottom - top)
        img = Image.new("L", (w, h), 0)
        ImageDraw.Draw(img).text((-left, -top), ch, font=font, anchor="ls", fill=255)
        bw, bh, rows = bitmap(img)
        out[ch] = (bw, bh, rows, left, top, font.getlength(ch))
    return out


def main():
    bold = os.path.join(FONTS, "Goldman-Bold.ttf")
    regular = os.path.join(FONTS, "Goldman-Regular.ttf")
    titles = {
        "TODAY": text_bitmap("TODAY", ImageFont.truetype(bold, 370)),
        "STATUS": text_bitmap("STATUS", ImageFont.truetype(bold, 330)),
    }
    chars = "0123456789abcdefghijklmnopqrstuvwxyz| "
    sub = glyphs(regular, 100, chars)
    logo = logo_alpha(os.path.join(ASSETS, "k-logo.png"))
    blob = zlib.compress(pickle.dumps({"titles": titles, "sub": sub, "logo": logo},
                                      protocol=4), 9)
    data = base64.b64encode(blob).decode()
    out = os.path.join(HERE, "font_data.py")
    with open(out, "w", encoding="utf-8") as f:
        f.write('"""Растровые глифы Goldman (сгенерировано make_font_data.py)."""\n')
        f.write("FONT_BLOB = (\n")
        for i in range(0, len(data), 100):
            f.write(f'    "{data[i:i+100]}"\n')
        f.write(")\n")
    print(out, len(data), "base64 chars")


if __name__ == "__main__":
    main()
