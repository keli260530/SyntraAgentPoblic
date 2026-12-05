# -*- coding: utf-8 -*-
"""
Syntra 星樞原創品牌圖示產生器（雙軌脈衝樞紐 + 三節點軌道核心，完全原創幾何識別）。
輸出：
- assets/syntra_icon.png (256x256 高解析度 RGBA)
- assets/syntra_icon.ico (多尺寸 16/24/32/48/64/128/256，供 Windows 視窗標題列與工作列使用)
"""
import math
from pathlib import Path
from PIL import Image, ImageDraw


def _render_syntra_emblem(size: int = 512) -> Image.Image:
    """以 2x 超取樣繪製 Syntra 原創『幾何 S 樞紐 + 三相軌道節點』品牌徽章，再降採樣輸出銳利邊緣。"""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    cx, cy = size / 2.0, size / 2.0

    # 1. 深空黑曜圓角盾形底板（垂直微漸層）
    pad = int(size * 0.055)
    radius = int(size * 0.22)
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=radius,
        fill=(11, 18, 34, 255),
        outline=(6, 182, 212, 255),
        width=max(2, int(size * 0.032)),
    )
    # 內層微光邊框
    in_pad = pad + int(size * 0.045)
    draw.rounded_rectangle(
        [in_pad, in_pad, size - in_pad, size - in_pad],
        radius=max(8, radius - int(size * 0.04)),
        fill=(15, 29, 54, 255),
        outline=(52, 211, 153, 120),
        width=max(1, int(size * 0.012)),
    )

    # 2. 外環雙弧軌道（非對稱斷裂雙弧，呈現動態運算樞紐感）
    ring_r = size * 0.325
    ring_box = [cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r]
    arc_w = max(2, int(size * 0.026))
    draw.arc(ring_box, start=-145, end=-25, fill=(34, 211, 238, 220), width=arc_w)
    draw.arc(ring_box, start=35, end=155, fill=(52, 211, 153, 220), width=arc_w)

    # 3. 幾何 S 型交錯稜柱核心（上下兩組斜切臂 + 中央斜樑，零四角星元素）
    s_w = size * 0.21
    s_h = size * 0.22
    stroke = max(4, int(size * 0.072))

    # 上折臂（青藍 #22d3ee）
    top_pts = [
        (cx + s_w * 0.85, cy - s_h * 0.88),
        (cx - s_w * 0.52, cy - s_h * 0.88),
        (cx - s_w * 0.92, cy - s_h * 0.30),
        (cx + s_w * 0.88, cy + s_h * 0.22),
    ]
    draw.line(top_pts, fill=(34, 211, 238, 255), width=stroke, joint="curve")

    # 下折臂（薄荷綠 #34d399）
    bot_pts = [
        (cx - s_w * 0.85, cy + s_h * 0.88),
        (cx + s_w * 0.52, cy + s_h * 0.88),
        (cx + s_w * 0.92, cy + s_h * 0.30),
        (cx - s_w * 0.88, cy - s_h * 0.22),
    ]
    draw.line(bot_pts, fill=(52, 211, 153, 255), width=stroke, joint="curve")

    # 中央高光連接棱點
    core_r = size * 0.058
    draw.ellipse(
        [cx - core_r, cy - core_r, cx + core_r, cy + core_r],
        fill=(224, 242, 254, 255),
    )

    # 4. 三相軌道節點（120° 等距三角形分佈，強化原創識別度）
    node_r = size * 0.042
    for idx, deg in enumerate((-90, 30, 150)):
        rad = math.radians(deg)
        nx = cx + ring_r * math.cos(rad)
        ny = cy + ring_r * math.sin(rad)
        color = (240, 249, 255, 255) if idx == 0 else (34, 211, 238, 255) if idx == 1 else (52, 211, 153, 255)
        draw.ellipse(
            [nx - node_r, ny - node_r, nx + node_r, ny + node_r],
            fill=color,
            outline=(11, 18, 34, 255),
            width=max(1, int(size * 0.012)),
        )

    return img


def generate_icons():
    assets_dir = Path(__file__).resolve().parent.parent / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    png_path = assets_dir / "syntra_icon.png"
    ico_path = assets_dir / "syntra_icon.ico"

    # 512x512 超取樣繪製後降採樣為 256x256
    hi_res = _render_syntra_emblem(512)
    img_256 = hi_res.resize((256, 256), Image.Resampling.LANCZOS)
    img_256.save(png_path, "PNG")

    # 逐一以 LANCZOS 縮放儲存多尺寸 ICO（16/24/32/48/64/128/256），確保工作列與標題列清晰不糊
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    img_256.save(ico_path, format="ICO", sizes=sizes)

    # 同步統一官網圖示（website/assets/logo-icon.png 與 website/favicon.ico）
    website_dir = Path(__file__).resolve().parent.parent / "website"
    if website_dir.exists():
        web_assets = website_dir / "assets"
        web_assets.mkdir(parents=True, exist_ok=True)
        img_256.save(web_assets / "logo-icon.png", "PNG")
        img_256.save(website_dir / "favicon.ico", format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])

    # 清除舊版模型快取圖示，讓 ui/model_icons.py 下次啟動自動以新造型重繪
    model_icon_dir = assets_dir / "model_icons"
    if model_icon_dir.exists():
        for stale in ("local_syntra.png", "syntra_auto.png", "generic.png"):
            fp = model_icon_dir / stale
            if fp.exists():
                try:
                    fp.unlink()
                except Exception:
                    pass

    print("Generated unified icons:", png_path, ico_path)


if __name__ == "__main__":
    generate_icons()
