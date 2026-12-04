"""Draws one Serbian line for the local check site (dev/local.sh) and writes build_tasks.py's input for it.

Reading a is the line as drawn; reading b misreads two letters (к as н, н as п), so the builder makes two word
tasks. Needs Pillow and a font with Cyrillic (DejaVu Sans by default, or --font).
"""
import argparse
import json
import os

from PIL import Image, ImageDraw, ImageFont

WORDS_A = ["Американски", "Србобран", "1906"]
WORDS_B = ["Американсни", "Србобрап", "1906"]
FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/dejavu/DejaVuSans.ttf"]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True)
    ap.add_argument("--font", help="a TrueType font with Cyrillic")
    a = ap.parse_args()
    path = a.font or next((p for p in FONTS if os.path.exists(p)), None)
    if not path:
        raise SystemExit("no Cyrillic font found; pass --font")
    font = ImageFont.truetype(path, 40)
    os.makedirs(a.out, exist_ok=True)
    img = Image.new("RGB", (900, 70), "white")
    draw = ImageDraw.Draw(img)
    x, words = 20, []
    for w in WORDS_A:
        x0, y0, x1, y1 = draw.textbbox((x, 10), w, font=font)
        draw.text((x, 10), w, font=font, fill="black")
        words.append({"text": w, "box": [x0, y0, x1 - x0, y1 - y0]})
        x = x1 + 24
    img.save(os.path.join(a.out, "line.png"))
    row = {"id": "local_1906-01-01_ed-1_seq-1_l0", "image": "line.png", "page": "local/1906-01-01/ed-1/seq-1",
           "source": "https://example.org/local", "label": "Local fixture, 1 January 1906",
           "a": " ".join(WORDS_A), "a_words": words, "b": " ".join(WORDS_B)}
    with open(os.path.join(a.out, "lines.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(os.path.join(a.out, "lines.jsonl"))


if __name__ == "__main__":
    main()
