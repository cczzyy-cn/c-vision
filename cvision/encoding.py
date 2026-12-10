"""图片编码：PIL Image -> base64 data URL，供 DeepSeek 视觉请求使用。"""

from __future__ import annotations

import base64
import io
import os

from PIL import Image

# 支持的图片格式 -> data URL MIME 类型
_MIME = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "GIF": "image/gif",
    "WEBP": "image/webp",
}

_DEFAULT_FORMAT = "PNG"

# Harness attachment 的图像限制（单边 <=8192px、单张 <=20MiB），超出会被拒。
IMAGE_MAX_SIDE = 8192
IMAGE_MAX_BYTES = 20 * 1024 * 1024


# ── 配置旋钮（v0.2.37；全是环境变量，见 README「配置」） ─────────────────────────
# 为什么放环境变量而不是逐次传参：这三个值决定「图喂给模型前压到多小」，是**部署决策**
# （本地小模型 / 低算力档 → 压更狠），不是每次调用的决策。环境变量让运维一处设定，
# 模型不必每次记得传参；坏值一律回落默认，配置写错不该把工具搞崩。


def _env_int(name: str, default: int) -> int:
    """读正整数环境变量；缺失/非法/非正一律回落 ``default``。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def default_format() -> str:
    """默认图片格式：``CVISION_DEFAULT_FORMAT``（默认 PNG；值非法回落 PNG）。"""
    raw = (os.environ.get("CVISION_DEFAULT_FORMAT") or "").strip().upper()
    return raw if raw in _MIME else _DEFAULT_FORMAT


def encode_quality(fmt: str) -> int:
    """有损格式（JPEG/WEBP）的编码质量：``CVISION_JPEG_QUALITY``（默认 80）。"""
    return _env_int("CVISION_JPEG_QUALITY", 80)


def attachment_max_side() -> int:
    """附件单边上限：``CVISION_IMAGE_MAX_SIDE``（默认 8192）。

    本地模型算力有限时可设 1280/1600：视觉 token 随像素数近似线性下降，这是本地档
    最大的一笔延迟削减（见 README「给 AI 智能体的使用提示」）。
    """
    return _env_int("CVISION_IMAGE_MAX_SIDE", IMAGE_MAX_SIDE)


def image_to_base64(
    img: Image.Image,
    format: str | None = None,
    max_bytes: int = IMAGE_MAX_BYTES,
) -> tuple[str, str]:
    """将 PIL 图片编码为 base64，返回 ``(mime_type, base64_str)``。

    ``format`` 缺省走 :func:`default_format`（环境变量 ``CVISION_DEFAULT_FORMAT``）。

    v0.2.37：「编码后体积不超过 ``max_bytes``」的检查**折进编码循环**——先编一次，超限才
    按 0.8 倍缩放重编。旧实现由 :func:`fit_for_attachment` 先整图编码一次查体积、这里再编
    一次：2560x1440 的 PNG 在热路径上白烧约 44ms（实测）。限额语义不变。

    ⚠️ 多帧图（GIF/APNG/WEBP）走 :meth:`Image.Image.save` **只写第一帧**——本函数的 ``GIF`` 项只对
    单帧有效。宿主半边已把 GIF 从可回传类型里移除，别指望它做动图。
    """
    fmt = (format or default_format()).upper()
    mime = _MIME.get(fmt)
    if mime is None:
        raise ValueError(f"不支持的图片格式 {fmt!r}，可选：{', '.join(_MIME)}")
    save_kwargs: dict = {}
    if fmt in ("JPEG", "WEBP"):
        save_kwargs["quality"] = encode_quality(fmt)
    current = img
    raw = b""
    for _ in range(9):
        buf = io.BytesIO()
        current.save(buf, format=fmt, **save_kwargs)
        raw = buf.getvalue()
        if len(raw) <= max_bytes:
            break
        w, h = current.size
        if w <= 1 or h <= 1:
            break
        current = current.resize((max(1, int(w * 0.8)), max(1, int(h * 0.8))), Image.LANCZOS)
    b64 = base64.b64encode(raw).decode("ascii")
    return mime, b64


def image_to_data_url(img: Image.Image, format: str | None = None) -> str:
    """将 PIL 图片编码为 ``data:<mime>;base64,<data>`` 形式的 data URL。"""
    mime, b64 = image_to_base64(img, format=format)
    return f"data:{mime};base64,{b64}"


def fit_for_attachment(img: Image.Image, max_side: int | None = None) -> Image.Image:
    """把图缩放到单边不超过 ``max_side``（缺省读 ``CVISION_IMAGE_MAX_SIDE``，默认 8192）。

    v0.2.37：本函数**不再做任何编码**——20MiB 的体积检查移进了 :func:`image_to_base64`
    的编码循环（原因见那里的注释：避免热路径上的重复整图编码）。这里只做廉价的单边缩放。

    缩放会改变像素尺寸：需要屏幕几何的调用方必须在**本函数之前**用原始帧算矩形
    （见 ``capturer.image_screen_frame`` 的时序约定）；图片坐标系的元素（``box``/``center``）
    缩放后要同比例换算。
    """
    if img is None:
        return None  # type: ignore[return-value]
    limit = attachment_max_side() if max_side is None else max_side
    w, h = img.size
    if max(w, h) > limit:
        scale = limit / max(w, h)
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    return img


def crop_region(img: Image.Image, region: str) -> Image.Image:
    """按 ``x,y,w,h`` 裁剪图片区域（像素，相对该图）。"""
    try:
        x, y, w, h = (int(v.strip()) for v in region.split(","))
    except Exception:
        raise ValueError("region 需为 x,y,w,h 四个整数")
    if w <= 0 or h <= 0:
        raise ValueError("region 宽高需为正整数")
    return img.crop((x, y, x + w, y + h))