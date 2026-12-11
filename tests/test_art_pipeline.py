"""通过真实队列/HTTP 入口验证 ComfyUI 协议、资产交付和取消。"""
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import art_assets
import art_batch
import art_pipeline
import config
import library_server
import model_service
import site_config
import task_runner
import visual_spec

try:
    from PIL import Image
except ImportError:
    Image = None


@unittest.skipUnless(Image, "Pillow is needed for the image delivery path")
class ArtHttpTests(unittest.TestCase):
    BOOK = "测试藏书"
    PERSON = "李小川"

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.input = root / "input"
        self.output = root / "output"
        self.frontend = root / "front"
        self.covers = self.frontend / "assets" / "covers"
        for path in (self.input, self.output / self.BOOK, self.covers):
            path.mkdir(parents=True)
        self.input.joinpath(self.BOOK + ".txt").write_text(
            "第一回\n李小川换上一件深蓝布衫。\n\n李小川戴着黑框眼镜。\n"
            "他身高150，体重108斤。", encoding="utf-8")
        self.output.joinpath(self.BOOK, "人物关系-多幕.json").write_text(
            json.dumps({"nodes": [{"id": self.PERSON, "stage_bio": ["第一次登场。"]}]}), encoding="utf-8")
        self.output.joinpath(self.BOOK, "人物档案.json").write_text(
            json.dumps({"characters": [{"id": self.PERSON, "status": "ok", "surface": "青年。"}]}), encoding="utf-8")
        self.checkpoints = ["noobaiXLNAIXL_vPred10.safetensors"]
        self.klein = {}
        self.uploads = []
        self.submissions = []
        self.interrupted = []
        self.visual_requests = []
        self.execution_error = ""
        self.prompt_id = ""
        self.hold = False
        image = io.BytesIO()
        Image.new("RGB", (64, 64), "navy").save(image, format="PNG")
        self.png = image.getvalue()
        keyed = Image.new("RGB", (64, 64), (0, 255, 0))
        keyed.paste((110, 42, 60), (16, 9, 48, 55))
        image = io.BytesIO()
        keyed.save(image, format="PNG")
        self.layer_png = image.getvalue()

        test = self

        class ComfyStub(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, value):
                payload = value if isinstance(value, bytes) else json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                if self.path.startswith("/object_info/"):
                    node = self.path.rsplit("/", 1)[-1]
                    if node in test.klein:
                        field, name = test.klein[node]
                        self.send({node: {"input": {"required": {field: [[name]]}}}})
                    else:
                        self.send({"CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [test.checkpoints]}}}})
                elif self.path == "/queue":
                    running = [[0, test.prompt_id]] if test.prompt_id and test.hold else []
                    self.send({"queue_running": running, "queue_pending": []})
                elif self.path.startswith("/view?"):
                    prompt = test.submissions[-1]["prompt"]
                    inputs = prompt.get("positive", {}).get("inputs", {})
                    text = inputs.get("text") or inputs.get("prompt") or ""
                    self.send(test.layer_png if "#00FF00" in text else test.png)
                elif self.path == "/history/" + test.prompt_id:
                    if test.execution_error:
                        self.send({test.prompt_id: {"status": {"status_str": "error", "messages": [
                            ["execution_error", {"exception_type": test.execution_error}]
                        ]}}})
                        return
                    self.send({} if test.hold else {test.prompt_id: {"outputs": {
                        "image": {"images": [{"filename": "preview.png", "type": "temp"}]}}}})
                else:
                    self.send_error(404)

            def do_POST(self):
                payload = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/upload/image":
                    name = payload.split(b'filename="', 1)[1].split(b'"', 1)[0].decode("ascii")
                    test.uploads.append(name)
                    self.send({"name": name, "subfolder": "NovelLibrary", "type": "input"})
                    return
                body = json.loads(payload)
                if self.path == "/v1/chat/completions":
                    test.visual_requests.append(body)
                    fields = body["response_format"]["json_schema"]["schema"]["properties"]
                    if "wearer" in fields:
                        choices = json.loads(body["messages"][1]["content"])["candidates"]
                        reply = {"id": choices[0]["id"], "wearer": test.PERSON}
                    else:
                        values = {"storyStage": "青年", "faceHair": "短发",
                                  "eyewear": "黑框眼镜", "build": "150cm，108斤",
                                  "portraitUpper": "深蓝布衫", "fullWardrobe": "深蓝布衫与长裤",
                                  "outer": "深蓝布衫", "inner": "浅灰内搭"}
                        reply = {key: [{"value": values[key], "origin": "inferred", "evidenceIds": [], "quote": ""}]
                                 if key in values else [] for key in fields}
                    self.send({"choices": [{"message": {"content": json.dumps(reply)}, "finish_reason": "stop"}]})
                    return
                if self.path == "/prompt":
                    test.submissions.append(body)
                    test.prompt_id = body["prompt_id"]
                    self.send({"prompt_id": test.prompt_id})
                    return
                if self.path == "/interrupt":
                    test.interrupted.append(body["prompt_id"])
                    test.hold = False
                self.send({})

        comfy = ThreadingHTTPServer(("127.0.0.1", 0), ComfyStub)
        self.serve(stack, comfy)
        stack.enter_context(patch.object(config, "BASE", f"http://127.0.0.1:{comfy.server_port}/v1/chat/completions"))
        settings = art_pipeline.load_settings()
        settings["comfy"].update(url=f"http://127.0.0.1:{comfy.server_port}", poll_interval_ms=50)
        for profile in settings["models"]:
            profile.pop("comfy_url", None)
        settings["book_overrides"][self.BOOK] = "noobai_anime"
        settings_path = root / "art.json"
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        stack.enter_context(patch.object(site_config, "ART_PATH", settings_path))
        for name, path in {"ROOT": self.input, "OUT_DIR": self.output, "PROJECTS_DIR": self.output, "FRONTEND_DIR": self.frontend,
                           "COVERS_DIR": self.covers, "TAGS_DIR": root / "tags",
                           "BOOKS_JSON": self.frontend / "books.json"}.items():
            stack.enter_context(patch.object(config, name, path))
        for name, path in {"OUT_DIR": self.output, "TASK_FILE": self.output / ".task.json", "LOG_FILE": self.output / ".task.log",
                           "LOCK_FILE": self.output / ".running"}.items():
            stack.enter_context(patch.object(task_runner, name, path))
        stack.enter_context(patch.object(model_service, "is_up", return_value=False))
        stack.enter_context(patch.object(model_service, "status", return_value={"phase": "stopped", "alive": False}))
        # 生图批次会先起文本模型写画面设定；测试里没有服务，直接跳过启停。
        stack.enter_context(patch.object(art_batch, "text_session", return_value=nullcontext()))
        self.runner = task_runner.Runner().start()
        stack.callback(self.runner.stop)
        self.httpd = library_server.make_server(0, self.runner)
        self.serve(stack, self.httpd)

    @staticmethod
    def serve(stack, server):
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        stack.callback(thread.join, timeout=5)
        stack.callback(server.server_close)
        stack.callback(server.shutdown)

    def call(self, path, values=None):
        request = Request(f"http://127.0.0.1:{self.httpd.server_port}" + path,
                          data=json.dumps(values).encode() if values is not None else None,
                          headers={"Content-Type": "application/json"})
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            return response.status, response.read()

    def post_art(self, **values):
        return self.call("/api/run", {"book": self.BOOK, "action": "art", **values})

    def recent(self):
        self.wait_for(lambda: self.runner.status()["recent"])
        return self.runner.status()["recent"][0]

    def wait_for(self, condition):
        # 生图流程现在包含 ISNet 边缘蒙版（每张约 1-2 秒 CPU 推理），
        # 5 秒会误判超时；这里放宽到 15 秒，仍能抓住真正的卡死。
        deadline = time.monotonic() + 15
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(condition())

    def test_queue_creates_cover_and_portrait_and_serves_same_book_only(self):
        for target, fields, size in [("theme", {}, (1360, 759)), ("portrait", {"character": self.PERSON}, (1200, 1600))]:
            with self.subTest(target=target):
                status, response = self.post_art(target=target, **fields)
                self.assertEqual(status, 202, response)
                task_id = json.loads(response)["task_id"]
                self.wait_for(lambda: any(t["id"] == task_id for t in self.runner.status()["recent"]))
                self.assertEqual(self.recent()["state"], "done")
                status, data = self.call(art_assets.image_url(self.BOOK, target, fields.get("character", "")))
                self.assertEqual(status, 200)
                with Image.open(io.BytesIO(data)) as image:
                    self.assertEqual(image.size, size)
                    self.assertEqual(image.format, "WEBP")
                self.assertEqual(self.call(art_assets.image_url("别的书", target, self.PERSON))[0], 404)
        manifest = art_assets.load(self.BOOK)[1]
        self.assertEqual(manifest["cover"]["workflow"], "sdxl_t2i.json")
        self.assertEqual(manifest["portraits"][self.PERSON]["source"], "generated")
        self.assertEqual(self.submissions[0]["prompt"]["model"]["inputs"]["sampling"], "v_prediction")
        books = json.loads(self.call("/api/books")[1])["books"]
        self.assertEqual(next(s for s in books[0]["stages"] if s["id"] == "cover")["state"], "completed")
        immersive = json.loads(self.call("/api/immersive?" + urlencode({"book": self.BOOK}))[1])
        self.assertEqual(immersive["book"]["image"], art_assets.image_url(self.BOOK, "theme"))
        self.assertEqual(immersive["dossier"]["characters"][0]["gallery"][0]["src"],
                         art_assets.image_url(self.BOOK, "portrait", self.PERSON))

    def test_running_cancel_targets_only_own_job_and_publishes_nothing(self):
        self.hold = True
        status, response = self.post_art()
        self.assertEqual(status, 202, response)
        self.wait_for(lambda: self.submissions)
        self.assertEqual(self.call("/api/cancel", {"task_id": json.loads(response)["task_id"]})[0], 200)
        self.assertEqual(self.recent()["state"], "cancelled")
        self.assertEqual(self.interrupted, [self.prompt_id])
        self.assertEqual(self.call(art_assets.image_url(self.BOOK, "theme"))[0], 404)

    def test_comfy_out_of_memory_failure_suggests_a_concrete_retry(self):
        self.execution_error = "torch.OutOfMemoryError"
        self.assertEqual(self.post_art()[0], 202)
        entry = self.recent()
        self.assertEqual(entry["state"], "failed")
        self.assertIn("显存不足", entry["reason"])
        self.assertIn("单独重试", entry["reason"])

    def test_batch_uses_same_style_reference_and_publishes_transparent_slot(self):
        profile = art_pipeline.profiles(art_pipeline.load_settings())["qwen21_edit"]
        self.klein = {"UNETLoader": ("unet_name", profile["diffusion"]),
                      "CLIPLoader": ("clip_name", profile["encoder"]),
                      "VAELoader": ("vae_name", profile["autoencoder"])}
        status, body = self.post_art(targets=["slot01_anchor"], character=self.PERSON,
                                     style="ink", profile="qwen21_edit",
                                     brief={"wardrobe": "深蓝外套", "environment": "不适用于穿搭槽"})
        self.assertEqual(status, 202, body)
        ids = json.loads(body)["task_ids"]
        self.assertEqual(len(ids), 1)          # 一批合成一条任务：只切一次模型
        self.wait_for(lambda: {t["id"] for t in self.runner.status()["recent"]} >= set(ids))
        recent = {t["id"]: t for t in json.loads(self.call("/api/process")[1])["recent"]}
        portrait, slot = recent[ids[0]]["result"]["assets"]
        self.assertEqual((portrait["target"], slot["target"]), ("portrait", "slot01_anchor"))
        self.assertEqual(portrait["style"], "ink")
        self.assertEqual(slot["style"], "ink")
        self.assertEqual(self.uploads, [portrait["assetId"] + ".webp"])
        self.assertIn("Chinese ink", self.submissions[1]["prompt"]["positive"]["inputs"]["prompt"])
        self.assertIn("深蓝外套", self.submissions[1]["prompt"]["positive"]["inputs"]["prompt"])
        self.assertNotIn("不适用于穿搭槽", self.submissions[1]["prompt"]["positive"]["inputs"]["prompt"])
        record = art_assets.load(self.BOOK)[1]["versions"][slot["assetId"]]
        self.assertEqual(record["workflow"], "targets/qwen21_edit.json")
        self.assertEqual(record["promptSpec"]["overrides"], {"wardrobe": "深蓝外套"})
        self.assertEqual(record["promptSpec"]["details"]["wardrobe"], "深蓝外套")
        status, data = self.call(slot["url"])
        self.assertEqual(status, 200)
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(image.size, (640, 1536))
            self.assertEqual(image.getchannel("A").getextrema(), (0, 255))
        self.assertEqual(self.call(slot["url"].replace(urlencode({"book":self.BOOK}),
                                                     urlencode({"book":"另一本书"})))[0], 404)
        immersive = json.loads(self.call("/api/immersive?" + urlencode({"book": self.BOOK}))[1])
        self.assertIn("slot01_anchor", immersive["dossier"]["characters"][0]["slotImages"])

    def test_auto_batch_uses_local_spec_and_reuses_its_reference_on_retry(self):
        from contextlib import nullcontext

        profile = art_pipeline.profiles(art_pipeline.load_settings())["qwen21_edit"]
        self.klein = {"UNETLoader": ("unet_name", profile["diffusion"]),
                      "CLIPLoader": ("clip_name", profile["encoder"]),
                      "VAELoader": ("vae_name", profile["autoencoder"])}
        values = dict(targets=["slot01_anchor", "slot02_garment"], character=self.PERSON, style="ink",
                      profile="qwen21_edit", brief={}, autoVisual=True)
        with patch.object(art_batch, "text_session", return_value=nullcontext()) as text_session:
            ids = []
            for _ in range(2):
                status, body = self.post_art(**values)
                self.assertEqual(status, 202, body)
                response = json.loads(body)
                self.assertEqual(response["imageCount"], 3)
                self.assertEqual(len(response["task_ids"]), 1)
                ids.append(response["task_id"])
                self.wait_for(lambda: self.runner.status()["recent"]
                              and self.runner.status()["recent"][0]["id"] == ids[-1])
            text_session.assert_called_once()
            self.assertTrue(text_session.call_args.kwargs["cpu_only"])
        self.assertEqual(len(self.visual_requests), 2)
        prompt = json.loads(self.visual_requests[1]["messages"][1]["content"])
        self.assertEqual({row["kind"] for row in prompt["evidence"]}, {"build", "eyewear", "wardrobe"})
        recent, first = self.runner.status()["recent"]
        self.assertEqual(first["state"], "done", first)
        self.assertEqual(recent["state"], "done", recent)
        self.assertEqual(recent["result"], first["result"])
        portrait, full_body, slot = recent["result"]["assets"]
        self.assertEqual((portrait["target"], slot["target"]), ("portrait", "slot02_garment"))
        self.assertEqual(portrait["visualSpecId"], slot["visualSpecId"])
        self.assertEqual(full_body["referenceAssetId"], portrait["assetId"])
        self.assertEqual(slot["referenceAssetId"], portrait["assetId"])
        self.assertEqual(self.uploads, [portrait["assetId"] + ".webp"] * 2)
        self.assertEqual(len(self.submissions), 3)
        record = art_assets.load(self.BOOK)[1]["versions"][slot["assetId"]]
        self.assertIn("左侧外衣：深蓝布衫", record["prompt"])
        self.assertIn("右侧内搭：浅灰内搭", record["prompt"])
        self.assertEqual(record["promptSpec"]["overrides"], {})
        self.assertNotIn("第一次登场", record["prompt"])
        self.assertNotIn(self.PERSON, record["prompt"])
        self.assertIn("laid flat side by side", record["prompt"])
        self.assertEqual(
            self.submissions[-1]["prompt"]["reference"]["inputs"]["image"],
            "NovelLibrary/" + portrait["assetId"] + ".webp")
        self.assertEqual(record["consistency"]["method"], "reference")
        for image in (portrait, full_body):
            details = art_assets.load(self.BOOK)[1]["versions"][image["assetId"]]["promptSpec"]["details"]
            self.assertEqual(details["eyewear"], "黑框眼镜")
            self.assertEqual(details["build"], "150cm，108斤")

    def test_multi_character_batch_runs_as_one_task(self):
        path = self.output / self.BOOK
        (path / "人物档案.json").write_text(json.dumps({"characters": [
            {"id": self.PERSON, "status": "ok", "surface": "青年。"},
            {"id": "周宁", "status": "ok", "surface": "少女。"},
        ]}), encoding="utf-8")
        status, body = self.post_art(targets=["portrait"], characters=[self.PERSON, "周宁"])
        self.assertEqual(status, 202, body)
        response = json.loads(body)
        self.assertEqual(response["imageCount"], 2)
        self.assertEqual(len(response["task_ids"]), 1)   # 5 个角色只切一次模型
        self.wait_for(lambda: any(t["id"] == response["task_id"] for t in self.runner.status()["recent"]))
        entry = self.runner.status()["recent"][0]
        self.assertEqual(entry["state"], "done", entry)
        self.assertEqual([a["subject"] for a in entry["result"]["assets"]], [self.PERSON, "周宁"])

    def test_missing_checkpoint_and_invalid_character_are_visible(self):
        self.checkpoints.clear()
        # 云端是否可用取决于本机 配置/生图接口.local.json；这条只验证 ComfyUI 缺权重。
        patcher = patch.object(art_pipeline.art_api, "describe", return_value={
            "id": "api", "label": "api", "configured": False, "reason": "未配置"})
        patcher.start()
        self.addCleanup(patcher.stop)
        options = json.loads(self.call("/api/art?" + urlencode({"book": self.BOOK}))[1])
        self.assertFalse(any(profile["available"] for profile in options["profiles"]))
        self.assertEqual(self.post_art(target="portrait", character="另一本书的人")[0], 422)
        self.assertEqual(self.post_art(target="theme")[0], 202)
        recent = self.recent()
        self.assertEqual(recent["state"], "failed")
        self.assertIn("缺少图片模型", recent["reason"])
        self.assertFalse(self.submissions)

    def test_art_picker_and_request_require_a_generated_human_dossier(self):
        path = self.output / self.BOOK
        (path / "人物关系-多幕.json").write_text(json.dumps({"nodes": [
            {"id": self.PERSON}, {"id": "周宁"}, {"id": "小贝", "aliases": ["宠物狗"]},
        ]}), encoding="utf-8")
        (path / "人物档案.json").write_text(json.dumps({"characters": [
            {"id": self.PERSON, "status": "ok", "surface": "青年。"},
            {"id": "小贝", "status": "ok", "surface": "小狗。"},
        ]}), encoding="utf-8")
        options = json.loads(self.call("/api/art?" + urlencode({"book": self.BOOK}))[1])
        self.assertEqual(options["characters"], [self.PERSON])
        self.assertEqual(self.post_art(target="portrait", character="周宁", autoVisual=True)[0], 422)
        self.assertEqual(self.post_art(target="portrait", character="小贝")[0], 422)


class ConsistencyAndLayerTests(unittest.TestCase):
    def test_visual_spec_layers_group_every_field_once(self):
        fields = {key: [{"value": key, "origin": "inferred", "evidenceIds": [], "quote": ""}]
                  for key in visual_spec.FIELDS}
        layers = visual_spec.layered(fields)
        self.assertEqual(set(layers), {"identity", "wardrobe", "props", "scene"})
        grouped = [key for part in layers.values() for key in part]
        self.assertEqual(sorted(grouped), sorted(visual_spec.FIELDS))
        self.assertEqual(visual_spec.flat({"wardrobe": {"portraitUpper": fields["portraitUpper"]}}),
                         {"portraitUpper": fields["portraitUpper"]})

    def test_brief_reads_layered_plan_without_flat_fields(self):
        record = [{"value": "深蓝布衫", "origin": "text", "evidenceIds": ["e1"], "quote": "蓝衫"}]
        plan = {"wardrobe": {"portraitUpper": record, "fullWardrobe": record,
                             "outer": record, "inner": record}}
        self.assertEqual(visual_spec.brief(plan, "portrait")["wardrobe"], "深蓝布衫")

    def test_consistency_auto_injects_lora_chain(self):
        settings = {"consistency": {"mode": "auto"}}
        profile = {"family": "sdxl_anime",
                   "loras": [{"name": "a.safetensors", "strength": 0.7},
                             {"name": "b.safetensors"}]}
        plan = art_pipeline.consistency_plan(settings, profile, has_reference=False)
        self.assertEqual(plan["method"], "lora")
        workflow = {"sample": {"class_type": "KSampler",
                               "inputs": {"model": ["checkpoint", 0]}}}
        art_pipeline.inject_loras(workflow, plan["loras"])
        self.assertEqual(workflow["sample"]["inputs"]["model"], ["__lora_2", 0])
        self.assertEqual(workflow["__lora_1"]["inputs"]["model"], ["checkpoint", 0])
        self.assertEqual(workflow["__lora_1"]["inputs"]["lora_name"], "a.safetensors")
        self.assertEqual(workflow["__lora_2"]["inputs"]["strength_model"], 0.8)

    def test_consistency_ipadapter_degrades_without_weights(self):
        settings = {"consistency": {"mode": "ipadapter",
                                    "ipadapter": {"sdxl_anime": {"model": "x", "clip_vision": ""}}}}
        plan = art_pipeline.consistency_plan(settings, {"family": "sdxl_anime"}, has_reference=True)
        self.assertEqual(plan["method"], "reference")
        self.assertIn("IP-Adapter", plan["skipped"])

    def test_inject_ipadapter_rewires_sampler(self):
        class FakeComfy:
            def has_node(self, _name):
                return True

        workflow = {"sample": {"class_type": "KSampler",
                               "inputs": {"model": ["checkpoint", 0]}}}
        art_pipeline.inject_ipadapter(
            workflow, {"model": "ip.safetensors", "clip_vision": "clip.safetensors"},
            "NovelLibrary/ref.webp", FakeComfy())
        self.assertEqual(workflow["sample"]["inputs"]["model"], ["__ipadapter", 0])
        self.assertEqual(workflow["__ipadapter_image"]["inputs"]["image"], "NovelLibrary/ref.webp")
        self.assertEqual(workflow["__ipadapter"]["inputs"]["clip_vision"], ["__ipadapter_clip", 0])
