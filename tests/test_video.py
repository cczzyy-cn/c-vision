"""``cvision.video`` / ``cvision.cli_video`` 单测。

抽帧依赖外部 ffmpeg：单测默认**全部打桩**（which + subprocess），CI 无 ffmpeg 也跑得动；
真 ffmpeg 的冒烟用 skipIf 门控（有 ffmpeg 的机器上才跑）。
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from cvision import cli_video, video


def _ffprobe_json(width=1920, height=1440, duration="2.735", fps="30/1", rotation=None):
    side = [] if rotation is None else [{"rotation": rotation}]
    return json.dumps({
        "streams": [
            {"codec_type": "video", "codec_name": "hevc", "width": width, "height": height,
             "r_frame_rate": fps, "side_data_list": side},
            {"codec_type": "audio", "codec_name": "aac"},
        ],
        "format": {"duration": duration},
    })


class FramePlanTest(unittest.TestCase):
    """frame_plan 纯函数：采样口径的算术必须钉死。"""

    def test_even_spacing_within_duration(self):
        plan = video.frame_plan(10.0, 2.0, 16)
        self.assertEqual(len(plan), 16)
        self.assertEqual(plan[0], 0.0)
        self.assertLess(plan[-1], 10.0)
        steps = {round(b - a, 3) for a, b in zip(plan, plan[1:])}
        self.assertEqual(len(steps), 1, "间隔必须均匀")

    def test_max_frames_caps_sampling_rate(self):
        # 60s @ 2fps = 120 帧 > 上限 16 → 采样率降到 16/60，帧数贴上限
        plan = video.frame_plan(60.0, 2.0, 16)
        self.assertLessEqual(len(plan), 16)
        self.assertGreaterEqual(len(plan), 15, "上限是软目标：尽量贴满")

    def test_short_video_gives_single_frame(self):
        self.assertEqual(video.frame_plan(0.3, 2.0, 16), [0.0])

    def test_non_positive_duration_is_empty(self):
        self.assertEqual(video.frame_plan(0.0, 2.0, 16), [])


class ProbeTest(unittest.TestCase):
    def test_probe_parses_metadata_and_rotation(self):
        with mock.patch.object(video.shutil, "which", lambda name: f"/bin/{name}"), \
                mock.patch.object(video.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=_ffprobe_json(rotation="90"), stderr="")
            meta = video.probe("x.mp4")
        self.assertEqual(meta["width"], 1920)
        self.assertEqual(meta["height"], 1440)
        self.assertAlmostEqual(meta["duration"], 2.735)
        self.assertAlmostEqual(meta["fps"], 30.0)
        self.assertAlmostEqual(meta["rotation"], 90.0)
        self.assertTrue(meta["has_audio"])

    def test_probe_failure_raises_with_stderr(self):
        with mock.patch.object(video.shutil, "which", lambda name: f"/bin/{name}"), \
                mock.patch.object(video.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="boom")
            with self.assertRaises(RuntimeError) as ctx:
                video.probe("x.mp4")
        self.assertIn("boom", str(ctx.exception))

    def test_missing_ffmpeg_is_actionable(self):
        with mock.patch.object(video.shutil, "which", lambda name: None):
            with self.assertRaises(RuntimeError) as ctx:
                video.probe("x.mp4")
        self.assertIn("winget install ffmpeg", str(ctx.exception))


class ExtractTest(unittest.TestCase):
    """extract 全打桩：ffmpeg 调用形状 + 帧回传口径。"""

    def _fake_run(self, frames=2):
        def run(cmd, **kwargs):
            if "ffprobe" in cmd[0]:
                return subprocess.CompletedProcess(args=[], returncode=0, stdout=_ffprobe_json(), stderr="")
            # ffmpeg：往临时目录写真 jpg，供读回编码
            from PIL import Image
            pattern = cmd[-1]
            for i in range(frames):
                Image.new("RGB", (8, 6), (10, 20, 30)).save(pattern.replace("%03d", str(i)))
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        return run

    def test_extract_returns_meta_and_data_urls(self):
        with mock.patch.object(video.shutil, "which", lambda name: f"/bin/{name}"), \
                mock.patch.object(video.subprocess, "run", side_effect=self._fake_run(frames=2)):
            meta, urls = video.extract("x.mp4", fps=2, max_frames=16, max_side=768)
        self.assertEqual(len(urls), 2)
        self.assertTrue(all(u.startswith("data:image/jpeg;base64,") for u in urls))
        self.assertEqual(meta["sampled_fps"], 2.0)
        self.assertEqual(meta["frame_count"], 2)
        self.assertIn("音轨不携带", meta["audio_note"])

    def test_extract_rotation_note_when_source_rotated(self):
        run = self._fake_run(frames=1)

        def run_rotated(cmd, **kwargs):
            if "ffprobe" in cmd[0]:
                return subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=_ffprobe_json(rotation="-90"), stderr="")
            return run(cmd, **kwargs)

        with mock.patch.object(video.shutil, "which", lambda name: f"/bin/{name}"), \
                mock.patch.object(video.subprocess, "run", side_effect=run_rotated):
            meta, _ = video.extract("x.mp4")
        self.assertIn("已自动转正", meta["rotation_note"])

    def test_extract_ffmpeg_failure_raises(self):
        def run(cmd, **kwargs):
            if "ffprobe" in cmd[0]:
                return subprocess.CompletedProcess(args=[], returncode=0, stdout=_ffprobe_json(), stderr="")
            return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="filter bad")
        with mock.patch.object(video.shutil, "which", lambda name: f"/bin/{name}"), \
                mock.patch.object(video.subprocess, "run", side_effect=run):
            with self.assertRaises(RuntimeError) as ctx:
                video.extract("x.mp4")
        self.assertIn("filter bad", str(ctx.exception))


class CliVideoTest(unittest.TestCase):
    def test_success_contract(self):
        meta = {"duration": 1.0, "width": 320, "height": 240, "fps": 30, "sampled_fps": 2,
                "codec": "h264", "audio_note": "无音轨", "rotation_note": "源无旋转标记", "frame_count": 1}
        with mock.patch.object(video, "extract", lambda *a, **k: (meta, ["data:image/jpeg;base64,AA"])):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_video.main(["--path", "x.mp4"])
        payload = json.loads(buf.getvalue())
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["frames"], ["data:image/jpeg;base64,AA"])

    def test_failure_is_structured_not_traceback(self):
        def boom(*a, **k):
            raise RuntimeError("未找到 ffmpeg/ffprobe")
        with mock.patch.object(video, "extract", boom):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_video.main(["--path", "x.mp4"])
        payload = json.loads(buf.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("ffmpeg", payload["error"])


@unittest.skipIf(shutil.which("ffmpeg") is None, "真 ffmpeg 冒烟：本机无 ffmpeg")
class RealFfmpegSmokeTest(unittest.TestCase):
    def test_extract_real_clip(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            clip = str(Path(tmp) / "clip.mp4")
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=30",
                 "-t", "1", clip],
                check=True, capture_output=True,
            )
            meta, urls = video.extract(clip, fps=2, max_frames=8, max_side=320)
            self.assertGreaterEqual(meta["duration"], 0.9)
            self.assertGreaterEqual(len(urls), 2)
            self.assertTrue(all(u.startswith("data:image/jpeg;base64,") for u in urls))


if __name__ == "__main__":
    sys.exit(unittest.main())