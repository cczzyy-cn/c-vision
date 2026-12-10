"""encoding 模块单元测试（仅 PIL，跨平台可跑）。

v0.2.37 起新增三组契约：
1. **热路径不许重复编码**——旧实现 `fit_for_attachment` 为查 20MiB 上限先整图编码一次、
   `image_to_data_url` 再编一次；现在体积检查折进编码循环，正常路径只编一次；
2. **体积限额仍然生效**——超限缩放改由 `image_to_base64` 的循环负责；
3. **配置旋钮**（`CVISION_DEFAULT_FORMAT` / `CVISION_JPEG_QUALITY` / `CVISION_IMAGE_MAX_SIDE`）
   的读取与回落。
"""

import base64
import io
import os
import unittest
from unittest import mock

from PIL import Image

from cvision.encoding import (
    crop_region,
    fit_for_attachment,
    image_to_base64,
    image_to_data_url,
)


def _img(size=(32, 24)):
    return Image.new("RGB", size, (10, 200, 30))


def _noisy_img(size=(200, 200)):
    """带噪点的图：JPEG 质量档位不同才会真的产生不同体积。"""
    return Image.frombytes("RGB", size, bytes((i * 37) % 256 for i in range(size[0] * size[1] * 3)))


def _count_saves(img):
    """给实例的 save 挂计数器，返回 (计数器列表, 原图)。"""
    calls = []
    original = img.save

    def counting_save(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    img.save = counting_save
    return calls


class TestBase64DataUrl(unittest.TestCase):
    def test_data_url_png(self):
        url = image_to_data_url(_img(), format="PNG")
        self.assertTrue(url.startswith("data:image/png;base64,"))
        self.assertIn("iVBORw0KGgo", url)

    def test_data_url_jpeg(self):
        url = image_to_data_url(_img(), format="JPEG")
        self.assertTrue(url.startswith("data:image/jpeg;base64,"))

    def test_base64_tuple(self):
        mime, b64 = image_to_base64(_img(), format="WEBP")
        self.assertEqual(mime, "image/webp")
        self.assertTrue(b64)

    def test_invalid_format(self):
        with self.assertRaises(ValueError):
            image_to_data_url(_img(), format="BMP")

    def test_roundtrip(self):
        _, b64 = image_to_base64(_img(), format="PNG")
        img = Image.open(io.BytesIO(base64.b64decode(b64)))
        self.assertEqual(img.size, (32, 24))


class TestCropRegion(unittest.TestCase):
    def test_crop(self):
        img = Image.new("RGB", (100, 100), (255, 255, 255))
        for x in range(10, 30):
            for y in range(10, 30):
                img.putpixel((x, y), (255, 0, 0))
        crop = crop_region(img, "0,0,50,50")
        self.assertEqual(crop.size, (50, 50))
        self.assertEqual(crop.getpixel((15, 15)), (255, 0, 0))

    def test_invalid_region(self):
        with self.assertRaises(ValueError):
            crop_region(_img(), "a,b,c")
        with self.assertRaises(ValueError):
            crop_region(_img(), "0,0,-5,10")


class TestFitForAttachment(unittest.TestCase):
    def test_scales_down_over_max_side(self):
        img = Image.new("RGB", (20000, 100), (1, 2, 3))
        out = fit_for_attachment(img, max_side=8192)
        self.assertLessEqual(max(out.size), 8192)

    def test_small_image_unchanged(self):
        img = Image.new("RGB", (100, 80), (1, 2, 3))
        out = fit_for_attachment(img)
        self.assertEqual(out.size, (100, 80))

    def test_fit_does_not_encode_at_all(self):
        """v0.2.37：fit 只做廉价缩放。旧实现为查体积整图编码一次——热路径白烧 ~44ms。"""
        calls = _count_saves(_img((100, 80)))
        fit_for_attachment(_img((100, 80)))
        self.assertEqual(calls, [], "fit_for_attachment 不该触发任何 save")


class TestEncodeSizeLimit(unittest.TestCase):
    """20MiB 限额的检查从 fit 移进了编码循环：语义不变，但只编必要的次数。"""

    def test_normal_path_encodes_exactly_once(self):
        img = _img((200, 150))
        calls = _count_saves(img)
        image_to_data_url(img, format="PNG")
        self.assertEqual(len(calls), 1, f"正常路径应只编码一次，实际 {len(calls)} 次")

    def test_byte_limit_downscales_until_it_fits(self):
        img = Image.new("RGB", (4000, 4000), (255, 0, 0))
        mime, b64 = image_to_base64(img, format="PNG", max_bytes=50 * 1024)
        self.assertEqual(mime, "image/png")
        out = Image.open(io.BytesIO(base64.b64decode(b64)))
        self.assertLess(max(out.size), 4000, "超限必须缩放")
        self.assertLessEqual(len(base64.b64decode(b64)), 50 * 1024)

    def test_byte_limit_gives_up_at_1px_instead_of_looping_forever(self):
        mime, b64 = image_to_base64(Image.new("RGB", (1, 1)), format="PNG", max_bytes=1)
        self.assertEqual(mime, "image/png")
        self.assertTrue(b64)


class TestConfigKnobs(unittest.TestCase):
    """v0.2.37 的配置旋钮：缺省回落、非法值回落、生效值真生效。"""

    def test_default_format_from_env(self):
        with mock.patch.dict(os.environ, {"CVISION_DEFAULT_FORMAT": "JPEG"}):
            self.assertTrue(image_to_data_url(_img()).startswith("data:image/jpeg;base64,"))

    def test_default_format_invalid_falls_back_to_png(self):
        with mock.patch.dict(os.environ, {"CVISION_DEFAULT_FORMAT": "BMP"}):
            self.assertTrue(image_to_data_url(_img()).startswith("data:image/png;base64,"))

    def test_max_side_from_env(self):
        with mock.patch.dict(os.environ, {"CVISION_IMAGE_MAX_SIDE": "640"}):
            out = fit_for_attachment(Image.new("RGB", (2000, 100)))
        self.assertEqual(max(out.size), 640)

    def test_max_side_invalid_falls_back(self):
        with mock.patch.dict(os.environ, {"CVISION_IMAGE_MAX_SIDE": "abc"}):
            out = fit_for_attachment(Image.new("RGB", (2000, 100)))
        self.assertEqual(max(out.size), 2000, "非法值不该把图缩没")

    def test_jpeg_quality_from_env_changes_size(self):
        img = _noisy_img()
        with mock.patch.dict(os.environ, {"CVISION_JPEG_QUALITY": "40"}):
            _, low = image_to_base64(img, format="JPEG")
        with mock.patch.dict(os.environ, {"CVISION_JPEG_QUALITY": "90"}):
            _, high = image_to_base64(img, format="JPEG")
        self.assertLess(len(base64.b64decode(low)), len(base64.b64decode(high)))


if __name__ == "__main__":
    unittest.main()