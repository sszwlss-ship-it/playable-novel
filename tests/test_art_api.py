# -*- coding: utf-8 -*-
import base64
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

import sys
sys.path.insert(0, "src")

import art_api


def png_b64(size=(4, 4), color=(20, 30, 40)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


PROVIDERS = {
    "banana": {"base_url": "https://relay.example.com/v1", "api_key": "sk-test",
               "model": "banana", "supports_edit": True, "timeout": 30},
    "image2": {"base_url": "https://relay.example.com/api", "api_key": "sk-test",
               "model": "image2", "supports_edit": True, "timeout": 30},
}


class EndpointTests(unittest.TestCase):
    def test_endpoint_accepts_v1_and_bare_host(self):
        self.assertEqual(art_api._endpoint("https://x/v1", "/images/generations"),
                         "https://x/v1/images/generations")
        self.assertEqual(art_api._endpoint("https://x", "/images/generations"),
                         "https://x/v1/images/generations")
        self.assertEqual(art_api._endpoint("https://x/v1/images/generations", "/images/edits"),
                         "https://x/v1/images/edits")

    def test_api_size_snaps_to_supported_ratios(self):
        self.assertEqual(art_api.api_size((896, 1152)), "1024x1536")
        self.assertEqual(art_api.api_size((1344, 768)), "1536x1024")
        self.assertEqual(art_api.api_size((1024, 1024)), "1024x1024")


class ConfigTests(unittest.TestCase):
    def test_missing_credentials_has_actionable_error(self):
        with mock.patch.object(art_api, "load_config", return_value={
                "banana": {"base_url": "", "api_key": "", "model": "banana"}}):
            with self.assertRaises(art_api.ApiError) as caught:
                art_api.provider_config("banana")
            self.assertIn("base_url", str(caught.exception))
            self.assertFalse(art_api.configured("banana"))

    def test_configured_provider(self):
        with mock.patch.object(art_api, "load_config", return_value=PROVIDERS):
            self.assertTrue(art_api.configured("banana"))
            self.assertEqual(art_api.provider_config("image2")["model"], "image2")


class GenerateTests(unittest.TestCase):
    def test_text_to_image_posts_generations_and_decodes_b64(self):
        payload = {"data": [{"b64_json": png_b64()}]}
        with mock.patch.object(art_api, "load_config", return_value=PROVIDERS), \
                mock.patch.object(art_api, "_request_json", return_value=payload) as request:
            image = art_api.generate("banana", "画一个药师", size="1024x1536")
        self.assertEqual(image.size, (4, 4))
        url, body = request.call_args.args[:2]
        self.assertTrue(url.endswith("/v1/images/generations"))
        self.assertEqual(body["model"], "banana")
        self.assertEqual(body["size"], "1024x1536")
        self.assertEqual(body["n"], 1)

    def test_edit_uses_multipart_and_reference_file(self):
        payload = {"data": [{"b64_json": png_b64()}]}
        with tempfile.TemporaryDirectory() as folder:
            reference = Path(folder) / "ref.webp"
            Image.new("RGB", (8, 8), (200, 100, 50)).save(reference)
            with mock.patch.object(art_api, "load_config", return_value=PROVIDERS), \
                    mock.patch.object(art_api, "_request_multipart", return_value=payload) as request:
                image = art_api.generate("banana", "换成动漫风格", reference_path=reference)
        self.assertEqual(image.size, (4, 4))
        url, fields, files = request.call_args.args[:3]
        self.assertTrue(url.endswith("/v1/images/edits"))
        self.assertEqual(fields["model"], "banana")
        self.assertIn("image", files)
        self.assertEqual(files["image"][2], "image/png")

    def test_edit_mode_generations_sends_data_url(self):
        payload = {"data": [{"url": "https://img.example.com/out.png"}]}
        providers = {"banana": {**PROVIDERS["banana"], "edit_mode": "generations"}}
        with tempfile.TemporaryDirectory() as folder:
            reference = Path(folder) / "ref.png"
            Image.new("RGB", (8, 8), (10, 10, 10)).save(reference)
            with mock.patch.object(art_api, "load_config", return_value=providers), \
                    mock.patch.object(art_api, "_request_json", return_value=payload) as request, \
                    mock.patch.object(art_api.urllib.request, "urlopen") as open_url:
                response = mock.MagicMock()
                response.__enter__.return_value.read.return_value = Path(
                    reference).read_bytes()
                open_url.return_value = response
                image = art_api.generate("banana", "换风格", reference_path=reference)
        self.assertIsInstance(image, Image.Image)
        body = request.call_args.args[1]
        self.assertTrue(body["image"].startswith("data:image/png;base64,"))


class GeminiTests(unittest.TestCase):
    def test_config_maps_ratio_and_size(self):
        self.assertEqual(art_api._gemini_config("1200x1600"), ("3:4", "1K"))
        self.assertEqual(art_api._gemini_config("1792x2400"), ("3:4", "2K"))
        self.assertEqual(art_api._gemini_config((1344, 768)), ("16:9", "1K"))

    def test_posts_generate_content_and_decodes_inline(self):
        provider = {**PROVIDERS["banana"], "type": "gemini", "model": "gemini-3-pro-image"}
        payload = {"candidates": [{"content": {"parts": [
            {"inline_data": {"data": png_b64(), "mime_type": "image/png"}}]}}]}
        with mock.patch.object(art_api, "load_config", return_value={"banana": provider}), \
                mock.patch.object(art_api, "_request_json", return_value=payload) as request:
            image = art_api.generate("banana", "画一个药师", size="1200x1600")
        self.assertEqual(image.size, (4, 4))
        url, body = request.call_args.args[:2]
        self.assertTrue(url.endswith("/v1beta/models/gemini-3-pro-image:generateContent"))
        self.assertEqual(body["contents"][0]["parts"][0]["text"], "画一个药师")
        self.assertEqual(body["generationConfig"]["imageConfig"],
                         {"aspectRatio": "3:4", "imageSize": "1K"})


class ProviderAdminTests(unittest.TestCase):
    def test_status_does_not_expose_key(self):
        provider = {"base_url": "https://x", "api_key": "secret", "model": "m", "type": "gemini"}
        with mock.patch.object(art_api, "load_config", return_value={"banana": provider}):
            row = art_api.provider_status()["banana"]
        self.assertTrue(row["keySet"])
        self.assertNotIn("api_key", row)
        self.assertEqual(row["type"], "gemini")

    def test_save_provider_keeps_existing_key(self):
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "生图接口.local.json"
            local.write_text(json.dumps({"providers": {"banana": {"api_key": "old"}}}), encoding="utf-8")
            provider = {"base_url": "https://x", "api_key": "old", "model": "m", "type": "gemini"}
            with mock.patch.object(art_api, "LOCAL_PATH", local), \
                    mock.patch.object(art_api, "load_config", return_value={"banana": provider}):
                art_api.save_provider("banana", base_url="https://new", api_key="", model="m2")
            saved = json.loads(local.read_text(encoding="utf-8"))
        self.assertEqual(saved["providers"]["banana"]["api_key"], "old")
        self.assertEqual(saved["providers"]["banana"]["base_url"], "https://new")
        self.assertEqual(saved["providers"]["banana"]["model"], "m2")


class PublishApiTests(unittest.TestCase):
    def test_publish_api_record_has_no_workflow(self):
        import art_assets
        import art_pipeline

        settings = art_pipeline.load_settings()
        profile = {"id": "api_banana", "provider": "banana", "model": "banana"}
        args = {"target": "portrait", "profile": "api_banana", "style": "cinematic",
                "character": "沈星岩", "prompt": "", "brief": {}}
        buffer = io.BytesIO()
        Image.new("RGB", (32, 32), (10, 20, 30)).save(buffer, format="PNG")
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            manifest = {}
            with mock.patch.object(art_assets, "assets_dir", return_value=directory), \
                    mock.patch.object(art_assets, "manifest_at", return_value=manifest):
                record = art_pipeline.publish("测试书", settings, args, profile, 1,
                                              "prompt", {}, buffer.getvalue())
            self.assertTrue((directory / (record["assetId"] + ".webp")).exists())
            stored = manifest["portraits"]["沈星岩"]
            self.assertEqual(stored["provider"], "banana")
            self.assertNotIn("workflow", stored)


if __name__ == "__main__":
    unittest.main()
