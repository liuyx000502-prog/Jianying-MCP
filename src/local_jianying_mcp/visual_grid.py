"""视觉宫格合成与动图封面智能抽帧模块（V2.7.0，跨设备全离线可用）。

借鉴剪映官方内部多模态规范（editing-materials）：
1. 动图封面最佳帧抽取：花字/贴纸/文字模板的多帧 GIF/WebP 封面第 0 帧常处于入场前空白态，
   自动在 40%/50%/60%/75% 进度点采样，按像素方差 + 不透明覆盖率挑选最清晰的一帧。
2. 3×2 深灰底 (#242830) 编号宫格合成：将多张候选封面或时间线预览帧拼合成 1 张图，
   防白字贴纸在浅底隐身，大幅节省调用方 Agent 75%~85% 的多模态视觉 Token 额度。
"""

from __future__ import annotations

import io
import math
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

DEFAULT_BG_RGB = (36, 40, 48)  # #242830 深灰底，防白字/发光素材隐身
HEADER_BG_RGB = (22, 25, 31)
BORDER_RGB = (62, 68, 82)
TEXT_RGB = (240, 244, 248)


def _load_label_font(size: int = 16) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    candidates = [
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\msyhbd.ttc"),
        Path(r"C:\Windows\Fonts\simhei.ttf"),
        Path(r"C:\Windows\Fonts\segoeui.ttf"),
        Path(r"C:\Windows\Fonts\arial.ttf"),
    ]
    for fp in candidates:
        if fp.is_file():
            try:
                return ImageFont.truetype(str(fp), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _frame_visual_score(rgba_img: Image.Image) -> float:
    """计算画面内容信息量分数（像素方差 + 可见非透明比例），用于在动图多帧中淘汰空白入场帧。"""
    thumb = rgba_img.resize((96, 96), Image.Resampling.BILINEAR)
    arr = np.asarray(thumb, dtype=np.float32)
    alpha = arr[:, :, 3] / 255.0
    visible_ratio = float(np.mean(alpha > 0.08))
    if visible_ratio < 0.005:
        return 0.0
    # 合成到 #242830 深灰底上计算亮度方差，避免纯白透明通道干扰
    bg = np.array(DEFAULT_BG_RGB, dtype=np.float32)
    comp = arr[:, :, :3] * alpha[:, :, None] + bg[None, None, :] * (1.0 - alpha[:, :, None])
    luma = 0.299 * comp[:, :, 0] + 0.587 * comp[:, :, 1] + 0.114 * comp[:, :, 2]
    std = float(np.std(luma))
    return std * (0.35 + 0.65 * visible_ratio)


def extract_best_frame_bytes(
    img_bytes: bytes,
    mime_type: str | None = None,
) -> tuple[bytes, str, dict[str, Any]]:
    """若是多帧 GIF/WebP 动图，在 40%/50%/60%/75% 处挑选像素方差最高的一帧并转为 PNG；单帧图原样返回。"""
    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            n_frames = int(getattr(im, "n_frames", 1) or 1)
            if n_frames <= 1:
                return img_bytes, (mime_type or "image/png"), {"animated": False, "n_frames": 1, "selected_frame": 0}

            sample_indices = sorted(
                {
                    max(0, min(n_frames - 1, int(round((n_frames - 1) * ratio))))
                    for ratio in (0.40, 0.50, 0.60, 0.75)
                }
            )
            best_idx = sample_indices[0]
            best_score = -1.0
            best_img: Image.Image | None = None

            for idx in sample_indices:
                try:
                    im.seek(idx)
                    rgba = im.convert("RGBA")
                    sc = _frame_visual_score(rgba)
                    if sc > best_score:
                        best_score = sc
                        best_idx = idx
                        best_img = rgba
                except EOFError:
                    continue

            if best_img is None:
                im.seek(0)
                best_img = im.convert("RGBA")
                best_idx = 0

            # 合成到深灰底，保证透明白字贴纸/花字在任何 Agent 视觉模型下都清晰可见
            bg = Image.new("RGBA", best_img.size, (*DEFAULT_BG_RGB, 255))
            merged = Image.alpha_composite(bg, best_img).convert("RGB")
            buf = io.BytesIO()
            merged.save(buf, format="PNG", optimize=True)
            return (
                buf.getvalue(),
                "image/png",
                {
                    "animated": True,
                    "n_frames": n_frames,
                    "selected_frame": best_idx,
                    "sampled_frames": sample_indices,
                    "visual_score": round(best_score, 3),
                },
            )
    except Exception:
        return img_bytes, (mime_type or "application/octet-stream"), {"animated": False, "n_frames": 1, "selected_frame": 0}


def _open_best_rgb(source: bytes | str | Path) -> Image.Image:
    if isinstance(source, (bytes, bytearray)):
        best_bytes, _, _ = extract_best_frame_bytes(bytes(source))
        raw = best_bytes
    else:
        raw = Path(source).read_bytes()
        best_bytes, _, _ = extract_best_frame_bytes(raw)
        raw = best_bytes
    with Image.open(io.BytesIO(raw)) as im:
        rgba = im.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (*DEFAULT_BG_RGB, 255))
        return Image.alpha_composite(bg, rgba).convert("RGB")


def compose_contact_sheet(
    cells: list[dict[str, Any]],
    columns: int = 3,
    cell_width: int = 360,
    cell_height: int = 270,
    header_height: int = 30,
    padding: int = 10,
    output_format: str = "PNG",
) -> tuple[bytes, str, dict[str, Any]]:
    """将多张图片拼合成单张 #242830 深灰底带顶部编号标签的宫格图，大幅节省视觉 Token。

    cells 每项支持：{"label": str, "image_bytes": bytes} 或 {"label": str, "image_path": str}。
    """
    if not cells:
        raise ValueError("cells 不能为空")

    cols = max(1, min(int(columns), min(4, len(cells))))
    rows = max(1, math.ceil(len(cells) / cols))
    cw = max(160, min(int(cell_width), 720))
    ch = max(120, min(int(cell_height), 720))
    hh = max(24, int(header_height))
    pad = max(4, int(padding))

    tile_w = cw
    tile_h = ch + hh
    canvas_w = pad + cols * (tile_w + pad)
    canvas_h = pad + rows * (tile_h + pad)

    canvas = Image.new("RGB", (canvas_w, canvas_h), DEFAULT_BG_RGB)
    draw = ImageDraw.Draw(canvas)
    font = _load_label_font(15)

    rendered = 0
    for idx, cell in enumerate(cells):
        r = idx // cols
        c = idx % cols
        x0 = pad + c * (tile_w + pad)
        y0 = pad + r * (tile_h + pad)

        # 绘制卡片背景与边框
        draw.rectangle([x0, y0, x0 + tile_w - 1, y0 + tile_h - 1], fill=DEFAULT_BG_RGB, outline=BORDER_RGB, width=1)
        draw.rectangle([x0 + 1, y0 + 1, x0 + tile_w - 2, y0 + hh - 1], fill=HEADER_BG_RGB)

        label = str(cell.get("label") or f"#{idx + 1}")
        if len(label) > 34:
            label = label[:33] + "…"
        draw.text((x0 + 8, y0 + 6), label, fill=TEXT_RGB, font=font)

        src = cell.get("image_bytes") if cell.get("image_bytes") is not None else cell.get("image_path")
        if src:
            try:
                img = _open_best_rgb(src)
                img.thumbnail((cw - 4, ch - 4), Image.Resampling.LANCZOS)
                px = x0 + (cw - img.width) // 2
                py = y0 + hh + (ch - img.height) // 2
                canvas.paste(img, (px, py))
                rendered += 1
            except Exception:
                draw.text((x0 + 16, y0 + hh + ch // 2 - 8), "[预览解码失败]", fill=(220, 110, 110), font=font)
        else:
            draw.text((x0 + 16, y0 + hh + ch // 2 - 8), "[无封面]", fill=(160, 168, 180), font=font)

    fmt = "JPEG" if output_format.upper() in ("JPG", "JPEG") else "PNG"
    buf = io.BytesIO()
    if fmt == "JPEG":
        canvas.save(buf, format="JPEG", quality=88, optimize=True)
        mime = "image/jpeg"
    else:
        canvas.save(buf, format="PNG", optimize=True)
        mime = "image/png"

    return (
        buf.getvalue(),
        mime,
        {
            "width": canvas_w,
            "height": canvas_h,
            "columns": cols,
            "rows": rows,
            "cell_count": len(cells),
            "rendered_count": rendered,
        },
    )
