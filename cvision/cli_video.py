"""``watch`` 工具的 CLI 入口：抽帧 + 元数据，一行 JSON 回给宿主。

用法::

    python -m cvision.cli_video --path 视频文件 [--fps 2] [--max-frames 16] [--max-side 768]

响应::

    {"ok": true, "kind": "video", "meta": {...}, "frames": ["data:image/jpeg;base64,...", ...]}
    {"ok": false, "error": "..."}   # ffmpeg 缺失/抽帧失败等，一律结构化回错
"""

from __future__ import annotations

import argparse
import json
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="视频抽帧（watch 工具的 Python 半边）")
    parser.add_argument("--path", required=True, help="视频文件路径")
    parser.add_argument("--fps", type=float, default=2.0, help="采样帧率，默认 2（与 basalt 原生视频采样同口径）")
    parser.add_argument("--max-frames", type=int, default=16, dest="max_frames", help="帧数上限，默认 16")
    parser.add_argument("--max-side", type=int, default=768, dest="max_side", help="帧长边上限，默认 768（控 token）")
    parser.add_argument("--quality", type=int, default=3, help="JPEG 质量（1-31，越小越好），默认 3")
    args = parser.parse_args(argv)

    try:
        from cvision import video

        meta, frames = video.extract(
            args.path, fps=args.fps, max_frames=args.max_frames,
            max_side=args.max_side, quality=args.quality,
        )
        sys.stdout.write(json.dumps({"ok": True, "kind": "video", "meta": meta, "frames": frames}, ensure_ascii=False) + "\n")
        return 0
    except Exception as e:  # noqa: BLE001 - 契约：任何失败都回结构化错误，不吐 traceback
        sys.stdout.write(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False) + "\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())