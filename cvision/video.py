"""视频抽帧：ffprobe 元数据 + ffmpeg 抽帧（`watch` 工具的 Python 半边）。

背景（2026-12-11 两端调查）：
- **DSH 宿主侧硬闸**：`ContentBlockMap` 只有 text/image/file 等块（dsh-llm types.ts），适配器
  serialize 对非 text/image 块直接抛 unsupported；attachments 服务只有 `saveImage`/`saveFile`，
  没有 `saveVideo`。原生视频内容块在当前 DSH 不可行（宿主 README 明说音视频是 future）。
- **模型侧已就绪**：本地 basalt 服务支持视频输入（`video_url` 契约、2fps 采样、4~768 帧），
  但 DSH 的 llm 适配器不转发视频——通道断在宿主层。
- 因此插件今天能给模型的最强表达 = **帧序列 ImageBlock**；原生视频块的设计备忘见
  `docs/analysis/video-native-design.md`。

纪律：
- ffmpeg/ffprobe 是**外部依赖**（不是 pip 包，不进 requirements.txt）：缺失时给可操作错误
  （winget 安装命令），不抛裸 FileNotFoundError。
- **旋转元数据**：basalt 不读旋转标记（竖屏视频会横着进模型）；ffmpeg 默认读 display matrix
  自动旋转——抽出来的帧是正的，这是帧序列路线相对原生视频的一个优势。
- **音频**：basalt 不读音轨；帧序列路线同样不带音频。meta 里如实声明，别让模型猜。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

FFMPEG_HINT = (
    "未找到 ffmpeg/ffprobe：视频抽帧依赖它们（外部依赖，不走 pip）。"
    "Windows 上执行 winget install ffmpeg 后重试；或把可执行文件放进 PATH。"
)


def _tool_path(name: str) -> str | None:
    return shutil.which(name)


def require_ffmpeg() -> tuple[str, str]:
    """返回 (ffmpeg, ffprobe) 路径；缺失抛 RuntimeError（带可操作提示）。"""
    ffmpeg = _tool_path("ffmpeg")
    ffprobe = _tool_path("ffprobe")
    if ffmpeg is None or ffprobe is None:
        raise RuntimeError(FFMPEG_HINT)
    return ffmpeg, ffprobe


def probe(path: str | Path) -> dict:
    """ffprobe 元数据：时长/分辨率/帧率/旋转/音轨。失败抛 RuntimeError（带 stderr）。"""
    _ffmpeg, ffprobe = require_ffmpeg()
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 读取失败：{proc.stderr.strip()[:300]}")
    info = json.loads(proc.stdout)
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise RuntimeError("文件里没有视频流")
    audio = any(s.get("codec_type") == "audio" for s in streams)
    duration = float(video.get("duration") or info.get("format", {}).get("duration") or 0)
    num, _, den = (video.get("r_frame_rate") or "0/1").partition("/")
    try:
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    rotation = 0.0
    for tag in (video.get("side_data_list") or []):
        if tag.get("rotation") is not None:
            rotation = float(tag["rotation"])
            break
    return {
        "path": str(path),
        "duration": duration,
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "fps": fps,
        "rotation": rotation,
        "has_audio": audio,
        "codec": video.get("codec_name"),
    }


def frame_plan(duration: float, fps: float, max_frames: int) -> list[float]:
    """均匀采样时刻表（纯函数，供单测钉住）：[0, duration) 内等间隔，上限 max_frames。

    - duration <= 0 → 空表（调用方报错）；
    - duration*fps > max_frames → 实际采样率降到 max_frames/duration（保上限优先）；
    - 至少 1 帧、至多 max_frames 帧；时刻避开末尾（ffmpeg fps 滤镜的语义）。
    """
    if duration <= 0:
        return []
    limit = max(1, int(max_frames))
    effective = min(fps, limit / duration)
    count = max(1, min(limit, int(duration * effective)))
    if count <= 1:
        return [0.0]
    step = duration / count
    return [round(i * step, 3) for i in range(count)]


def extract(
    path: str | Path,
    fps: float = 2.0,
    max_frames: int = 16,
    max_side: int = 768,
    quality: int = 3,
) -> tuple[dict, list[str]]:
    """抽帧：返回 (meta, [data_url...])。meta 含抽帧口径（effective fps、帧数、是否带旋转/音轨）。

    单次 ffmpeg 调用（fps 滤镜 + 缩放），JPEG 落临时目录再读回编码 data URL——与 see 的
    回传形状同构，宿主逐帧 saveImage。
    """
    from cvision import encoding  # 延迟导入：纯元数据路径不必拉 PIL

    ffmpeg, _ffprobe = require_ffmpeg()
    meta = probe(path)
    if meta["duration"] <= 0:
        raise RuntimeError(f"视频时长读不出来（duration={meta['duration']}）：{path}")
    plan = frame_plan(meta["duration"], fps, max_frames)
    if not plan:
        raise RuntimeError(f"视频没有可抽的帧：{path}")
    effective = min(fps, max_frames / meta["duration"])
    ms = int(max_side)
    scale = f"scale='min(iw,{ms})':'min(ih,{ms})':force_original_aspect_ratio=decrease"
    with tempfile.TemporaryDirectory(prefix="cvision-vid-") as tmp:
        proc = subprocess.run(
            [
                ffmpeg, "-v", "error", "-y", "-i", str(path),
                "-vf", f"fps={effective:.6f},{scale}",
                "-q:v", str(int(quality)),
                str(Path(tmp) / "f_%03d.jpg"),
            ],
            capture_output=True, text=True, encoding="utf-8",
            timeout=120 + len(plan) * 2,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg 抽帧失败：{proc.stderr.strip()[:300]}")
        frames = sorted(Path(tmp).glob("f_*.jpg"))
        urls = [encoding.image_to_data_url(_open_image(p), format="JPEG") for p in frames]

    meta.update({
        "sampled_fps": round(effective, 3),
        "frame_count": len(urls),
        "max_side": int(max_side),
        "audio_note": "音轨不携带（basalt 与帧序列路线都不读音频）" if meta["has_audio"] else "无音轨",
        "rotation_note": (
            f"源带旋转标记 {meta['rotation']}°，ffmpeg 已自动转正（basalt 原生视频路线不读旋转，会横着进模型）"
            if abs(meta["rotation"]) > 0.01 else "源无旋转标记"
        ),
    })
    return meta, urls


def _open_image(p: Path):
    from PIL import Image

    return Image.open(p)