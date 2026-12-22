"""Generate packaging/pdm_viewer.ico: a simple isometric cube (three shaded faces).

Run once (output is tracked in git):

    .venv\\Scripts\\python.exe packaging\\make_icon.py

Needs Pillow (present in the dev venv as a matplotlib dependency); not needed at runtime.
"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

SIZE = 256
OUT = Path(__file__).resolve().parent / "pdm_viewer.ico"
ICO_SIZES = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]

TOP = (96, 165, 250, 255)  # light blue
LEFT = (37, 99, 235, 255)  # mid blue
RIGHT = (30, 64, 175, 255)  # dark blue
EDGE = (15, 23, 42, 255)  # near black


def draw_cube(size: int = SIZE) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cx, cy = size / 2, size / 2
    r = size * 0.44  # half-width of the hexagon outline
    dx = r * math.cos(math.radians(30))
    dy = r * math.sin(math.radians(30))
    top = (cx, cy - r)
    upper_left = (cx - dx, cy - dy)
    upper_right = (cx + dx, cy - dy)
    center = (cx, cy)
    lower_left = (cx - dx, cy + dy)
    lower_right = (cx + dx, cy + dy)
    bottom = (cx, cy + r)
    w = max(2, size // 40)
    d.polygon([top, upper_right, center, upper_left], fill=TOP, outline=EDGE, width=w)
    d.polygon([upper_left, center, bottom, lower_left], fill=LEFT, outline=EDGE, width=w)
    d.polygon([center, upper_right, lower_right, bottom], fill=RIGHT, outline=EDGE, width=w)
    return img


def main() -> None:
    img = draw_cube()
    img.save(OUT, format="ICO", sizes=ICO_SIZES)
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
