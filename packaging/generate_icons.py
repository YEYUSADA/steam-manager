"""生成 steam游戏管家 的徽标资源（icon.svg / icon.png / app.ico / favicon）。

设计：圆形深蓝渐变徽章 + 白色活塞连杆图形（Steam 风格但独立绘制）。
用法（开发时，可选安装 Pillow）::

    .venv/Scripts/python.exe packaging/generate_icons.py
"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging"
STATIC = ROOT / "steam_manager" / "gui" / "static"

SIZE = 1024
SS = 2  # 超采样倍数（抗锯齿）
W = SIZE * SS


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _gradient_background() -> Image.Image:
    """生成圆形徽章背景：径向+线性蓝色渐变，带左上高光。"""
    # 先在 256 尺寸上算渐变，再放大到超采样画布
    small = 256
    grad = Image.new("RGBA", (small, small), (0, 0, 0, 0))
    pixels = grad.load()
    c1 = (102, 192, 244)   # 高光蓝 #66c0f4
    c2 = (34, 108, 160)    # 中蓝
    c3 = (12, 38, 64)      # 深蓝 #0c2640
    for y in range(small):
        for x in range(small):
            dx = (x / (small - 1)) * 2 - 1
            dy = (y / (small - 1)) * 2 - 1
            # 径向从左上偏亮到右下偏暗
            diag = 0.5 + 0.5 * ((dx + dy) / 2.0)
            if diag < 0.45:
                t = diag / 0.45
                r = _lerp(c1[0], c2[0], t)
                g = _lerp(c1[1], c2[1], t)
                b = _lerp(c1[2], c2[2], t)
            else:
                t = (diag - 0.45) / 0.55
                r = _lerp(c2[0], c3[0], t)
                g = _lerp(c2[1], c3[1], t)
                b = _lerp(c2[2], c3[2], t)
            # 中心偏左上再加一点光
            glow = max(0.0, 1.0 - math.hypot(dx + 0.35, dy + 0.45) / 1.1) * 0.18
            r = min(255, int(r + 255 * glow))
            g = min(255, int(g + 255 * glow))
            b = min(255, int(b + 255 * glow))
            pixels[x, y] = (r, g, b, 255)
    return grad.resize((W, W), Image.BICUBIC)


def _mask() -> Image.Image:
    """白色徽标图形遮罩（L 模式，255 为白色）。"""
    mask = Image.new("L", (W, W), 0)
    d = ImageDraw.Draw(mask)

    def s(v: float) -> float:
        return v * SS

    def ring(cx: float, cy: float, r: float, width: float) -> None:
        d.ellipse(
            [s(cx - r), s(cy - r), s(cx + r), s(cy + r)],
            outline=255,
            width=int(round(s(width))),
        )

    def disc(cx: float, cy: float, r: float) -> None:
        d.ellipse([s(cx - r), s(cy - r), s(cx + r), s(cy + r)], fill=255)

    def rod(x1: float, y1: float, x2: float, y2: float, width: float) -> None:
        # 圆头粗连杆
        d.line([s(x1), s(y1), s(x2), s(y2)], fill=255, width=int(round(s(width))))
        disc(x1, y1, width / 2)
        disc(x2, y2, width / 2)

    # 大环（左下）
    big_cx, big_cy, big_r, big_w = 448, 610, 168, 66
    ring(big_cx, big_cy, big_r, big_w)
    # 小环（右上）
    small_cx, small_cy, small_r, small_w = 712, 318, 78, 58
    ring(small_cx, small_cy, small_r, small_w)

    # 连杆：从大环外缘连到小环外缘
    vx, vy = small_cx - big_cx, small_cy - big_cy
    length = math.hypot(vx, vy)
    ux, uy = vx / length, vy / length
    p1x, p1y = big_cx + ux * (big_r - big_w / 2), big_cy + uy * (big_r - big_w / 2)
    p2x, p2y = small_cx - ux * (small_r - small_w / 2), small_cy - uy * (small_r - small_w / 2)
    rod(p1x, p1y, p2x, p2y, 62)

    # 大环内部曲柄（Steam 风格活塞连杆）
    rod(big_cx, big_cy, big_cx + ux * 96, big_cy + uy * 96, 52)
    disc(big_cx, big_cy, 46)

    return mask


def _render_base() -> Image.Image:
    """合成 2048 基准图（圆形徽章 + 白色徽标 + 边缘高光）。"""
    bg = _gradient_background()
    # 圆形裁剪
    circle = Image.new("L", (W, W), 0)
    cd = ImageDraw.Draw(circle)
    cd.ellipse([0, 0, W - 1, W - 1], fill=255)
    canvas = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    canvas.paste(bg, (0, 0), circle)

    # 外圈微亮描边
    rim = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    rd = ImageDraw.Draw(rim)
    rd.ellipse([6 * SS, 6 * SS, W - 6 * SS, W - 6 * SS], outline=(255, 255, 255, 58), width=10 * SS)
    canvas = Image.alpha_composite(canvas, Image.composite(rim, Image.new("RGBA", (W, W), (0, 0, 0, 0)), circle))

    # 顶部高光弧
    gloss = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    gd = ImageDraw.Draw(gloss)
    gd.ellipse([-SIZE * SS * 0.22, -SIZE * SS * 0.78, W + SIZE * SS * 0.22, SIZE * SS * 0.52], fill=(255, 255, 255, 30))
    gloss = gloss.filter(ImageFilter.GaussianBlur(28 * SS / 2))
    gloss.putalpha(Image.composite(gloss.getchannel("A"), Image.new("L", (W, W), 0), circle))
    canvas = Image.alpha_composite(canvas, gloss)

    # 白色徽标 + 轻微投影
    mask = _mask()
    shadow = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    shadow_mask = Image.new("L", (W, W), 0)
    shadow_mask.paste(mask, (0, int(10 * SS)))
    shadow_mask = shadow_mask.filter(ImageFilter.GaussianBlur(9 * SS / 2))
    shadow.putalpha(shadow_mask.point(lambda v: int(v * 0.28)))
    canvas = Image.alpha_composite(canvas, shadow)

    white = Image.new("RGBA", (W, W), (255, 255, 255, 255))
    canvas = Image.composite(white, canvas, mask)
    return canvas


def _svg() -> str:
    """输出与位图一致的 SVG 徽标。"""
    return """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="128" height="128">
  <defs>
    <radialGradient id="bg" cx="0.32" cy="0.24" r="0.95">
      <stop offset="0" stop-color="#66c0f4"/>
      <stop offset="0.48" stop-color="#216c9f"/>
      <stop offset="1" stop-color="#0c2640"/>
    </radialGradient>
    <linearGradient id="gloss" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#ffffff" stop-opacity="0.28"/>
      <stop offset="1" stop-color="#ffffff" stop-opacity="0"/>
    </linearGradient>
  </defs>
  <circle cx="64" cy="64" r="62" fill="url(#bg)"/>
  <path d="M64 4 A60 60 0 0 1 124 64 L104 64 A40 40 0 0 0 64 24 Z" fill="url(#gloss)"/>
  <circle cx="64" cy="64" r="60.5" fill="none" stroke="#ffffff" stroke-opacity="0.22" stroke-width="1.6"/>
  <g fill="none" stroke="#ffffff" stroke-linecap="round" stroke-linejoin="round">
    <circle cx="56" cy="76.5" r="21" stroke-width="8.3"/>
    <circle cx="89" cy="39.5" r="9.8" stroke-width="7.3"/>
    <path d="M69.5 62.5 L79.5 51.5" stroke-width="7.8"/>
    <path d="M56 76.5 L68.5 62.8" stroke-width="6.5"/>
  </g>
  <circle cx="56" cy="76.5" r="5.8" fill="#ffffff"/>
</svg>
"""


def main() -> None:
    base = _render_base()
    png = base.resize((512, 512), Image.LANCZOS)
    png.save(PACKAGING / "icon.png")

    (PACKAGING / "icon.svg").write_text(_svg(), encoding="utf-8")
    (STATIC / "favicon.svg").write_text(_svg(), encoding="utf-8")

    # app.ico / favicon.ico 多尺寸
    ico_sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)]
    base.resize((256, 256), Image.LANCZOS).save(
        PACKAGING / "app.ico", format="ICO", sizes=ico_sizes
    )
    base.resize((64, 64), Image.LANCZOS).save(
        STATIC / "favicon.ico", format="ICO", sizes=[(64, 64), (48, 48), (32, 32), (16, 16)]
    )
    print("icons generated")


if __name__ == "__main__":
    main()
