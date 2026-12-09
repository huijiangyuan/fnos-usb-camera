#!/usr/bin/env python3
"""Generate rounded-square app icons for the fnOS USB Camera package."""

from __future__ import annotations

import os
from pathlib import Path
from PIL import Image, ImageDraw


def draw_icon(size: int) -> Image.Image:
    # Render at 4x for crisp anti-aliasing, then downsample with LANCZOS.
    scale = 4
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded square container with slight margin to match fnOS icon conventions.
    margin = int(s * 0.06)
    radius = int(s * 0.22)
    box = [margin, margin, s - margin - 1, s - margin - 1]

    # Gradient background from deep slate blue to vibrant indigo-cyan.
    bg = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    bg_draw = ImageDraw.Draw(bg)
    for y in range(s):
        t = y / max(1, s - 1)
        r = int(16 + (30 - 16) * t)
        g = int(42 + (90 - 42) * t)
        b = int(96 + (175 - 96) * t)
        bg_draw.line([(0, y), (s, y)], fill=(r, g, b, 255))

    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle(box, radius=radius, fill=255)
    img.paste(bg, (0, 0), mask)

    draw = ImageDraw.Draw(img)
    cx, cy = s // 2, int(s * 0.48)

    # Camera body / outer ring
    outer_r = int(s * 0.27)
    draw.ellipse(
        [cx - outer_r, cy - outer_r, cx + outer_r, cy + outer_r],
        fill=(240, 246, 255, 255),
    )

    # Dark lens bezel
    bezel_r = int(s * 0.21)
    draw.ellipse(
        [cx - bezel_r, cy - bezel_r, cx + bezel_r, cy + bezel_r],
        fill=(15, 23, 42, 255),
    )

    # Cyan inner lens gradient ring
    ring_r = int(s * 0.145)
    draw.ellipse(
        [cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r],
        fill=(14, 165, 233, 255),
    )

    # Deep core pupil
    core_r = int(s * 0.085)
    draw.ellipse(
        [cx - core_r, cy - core_r, cx + core_r, cy + core_r],
        fill=(12, 20, 40, 255),
    )

    # Lens specular highlight
    hl_r = int(s * 0.038)
    hx, hy = cx - int(s * 0.055), cy - int(s * 0.055)
    draw.ellipse(
        [hx - hl_r, hy - hl_r, hx + hl_r, hy + hl_r],
        fill=(224, 242, 254, 235),
    )

    # Recording / live green indicator dot at top-right of camera housing
    dot_r = int(s * 0.036)
    dx, dy = cx + int(s * 0.25), cy - int(s * 0.23)
    draw.ellipse(
        [dx - dot_r, dy - dot_r, dx + dot_r, dy + dot_r],
        fill=(34, 197, 94, 255),
    )

    # Camera base stand / USB collar
    stand_w = int(s * 0.28)
    stand_h = int(s * 0.075)
    stand_top = cy + outer_r - int(s * 0.03)
    draw.rounded_rectangle(
        [cx - stand_w // 2, stand_top, cx + stand_w // 2, stand_top + stand_h],
        radius=max(2, stand_h // 2),
        fill=(226, 232, 240, 240),
    )

    return img.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    pkg_dir = root / "usb-camera"
    ui_images = pkg_dir / "app" / "ui" / "images"
    ui_images.mkdir(parents=True, exist_ok=True)

    draw_icon(64).save(pkg_dir / "ICON.PNG", format="PNG", optimize=True)
    draw_icon(256).save(pkg_dir / "ICON_256.PNG", format="PNG", optimize=True)

    for sz in (16, 24, 32, 48, 64, 128, 256):
        draw_icon(sz).save(ui_images / f"icon_{sz}.png", format="PNG", optimize=True)

    print("Generated icons in", pkg_dir)


if __name__ == "__main__":
    main()
