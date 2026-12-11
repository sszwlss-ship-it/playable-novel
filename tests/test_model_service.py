# -*- coding: utf-8 -*-
import sys
import unittest

sys.path.insert(0, "src")

import model_service


class ModelArgsTests(unittest.TestCase):
    def test_qwen4_mmproj_only_for_low_context(self):
        # 256K 关系抽取不挂视觉投影，32K 验收才挂，避免多占显存
        self.assertNotIn("--mmproj", model_service.build_args("qwen4_35b"))
        self.assertIn("--mmproj", model_service.build_args("qwen4_35b", context=32768))

    def test_env_accepts_path_objects(self):
        from pathlib import Path
        backend = Path("C:/backend")
        env = model_service.env_with_backend(backend)
        self.assertIn(str(backend), env["PATH"])


if __name__ == "__main__":
    unittest.main()
