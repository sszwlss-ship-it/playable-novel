# -*- coding: utf-8 -*-
import sys
import unittest
from unittest import mock

from PIL import Image, ImageDraw

sys.path.insert(0, "src")

import art_image


class DespillTests(unittest.TestCase):
    def test_near_opaque_rgba_still_keys_chroma(self):
        """Qwen 回传 alpha=250–255 的近不透明图，仍要按色幕抠图。"""
        image = Image.new("RGBA", (100, 100), (0, 255, 0, 250))
        ImageDraw.Draw(image).rectangle((25, 25, 74, 74), fill=(180, 140, 110, 251))
        with mock.patch.object(art_image, "_matte_session", return_value=None):
            out = art_image.fit_asset(image, {"w": 100, "h": 100, "mode": "alpha"},
                                      "slot04_expressions")
        self.assertEqual(out.getpixel((2, 2))[3], 0)
        self.assertEqual(out.getpixel((50, 50))[3], 255)
    def test_green_spill_is_capped_to_red_blue_average(self):
        image = Image.new("RGBA", (4, 1))
        image.putdata([(40, 120, 50, 255), (40, 90, 50, 255),
                       (120, 80, 90, 255), (30, 49, 47, 0)])
        out = list(art_image.despill_green(image).getdata())
        self.assertEqual(out[0][1], 45)   # 绿边压回红蓝均值，避免留下橄榄黄
        self.assertEqual(out[1][1], 45)
        self.assertEqual(out[2], (120, 80, 90, 255))  # 本来就偏红的像素不动
        self.assertEqual(out[3], (0, 0, 0, 0))        # 全透明像素 RGB 清零，防插值泛绿

    def test_magenta_layer_clears_near_transparent_rgb(self):
        """洋红分层图的半透明天空不能残留粉色 RGB。"""
        image = Image.new("RGBA", (100, 100), (255, 0, 255, 10))
        ImageDraw.Draw(image).rectangle((10, 80, 90, 99), fill=(80, 80, 70, 255))
        out = art_image.chroma_key(image, magenta=True)
        self.assertEqual(out.getpixel((50, 10))[:3], (0, 0, 0))
        self.assertEqual(out.getpixel((50, 10))[3], 0)
        self.assertEqual(out.getpixel((50, 90))[3], 255)

    def test_outer_background_excludes_enclosed_hole(self):
        hard = Image.new("L", (9, 9), 255)
        for i in range(9):
            hard.putpixel((i, 0), 0)
            hard.putpixel((i, 8), 0)
            hard.putpixel((0, i), 0)
            hard.putpixel((8, i), 0)
        hard.putpixel((4, 4), 0)                      # 轮廓围住的空洞
        outer = art_image.outer_background(hard)
        self.assertEqual(outer.getpixel((0, 0)), 255)  # 外部背景可被 AI 补发丝
        self.assertEqual(outer.getpixel((4, 4)), 0)    # 内部空洞保持透明


if __name__ == "__main__":
    unittest.main()
