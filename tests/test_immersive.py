"""Live single-book immersion and original-novel contracts, using only temporary data."""
import http.client
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import config
import immersive_data
import library_catalog
import library_server
import novel_reader
import site_config
import user_state
import dossier_build


class ImmersiveTree(unittest.TestCase):
    BOOK = "《真实测试小说》"
    RAW = "作者序\n这是一段卷首说明。\n第一章 初次相遇\n林青在车站遇见周宁。\n她记得窗边的雨声。\n第二章 再次出发\n周宁告别了故乡。\n故事继续。"
    RECAP = "这段是解说概括，不是小说原文。" * 16

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        overrides = {
            "ROOT": "input", "OUT_DIR": "output", "PROJECTS_DIR": "output",
            "TAGS_DIR": "tags", "FRONTEND_DIR": "front", "COVERS_DIR": "front/assets/covers",
            "TAXONOMY_JSON": "settings/taxonomy.json", "BOOKS_META": "settings/books_meta.json",
            "BOOKS_JSON": "front/books.json", "PLAN_FALLBACK_DIR": "plans",
        }
        for name, relative in overrides.items():
            self.stack.enter_context(patch.object(config, name, self.base / relative))
        for path in (config.ROOT, config.OUT_DIR, config.TAGS_DIR,
                     config.FRONTEND_DIR / "immersive", config.COVERS_DIR, self.base / "settings"):
            path.mkdir(parents=True, exist_ok=True)
        self.source = config.ROOT / f"{self.BOOK}.txt"
        self.source.write_bytes(self.RAW.encode("gb18030"))
        self.book_dir = config.OUT_DIR / self.BOOK
        self.book_dir.mkdir()
        self.md = self.book_dir / f"{self.BOOK}_解说.md"
        (config.FRONTEND_DIR / "immersive" / "index.html").write_text("<html>shared template</html>", encoding="utf-8")
        config.BOOKS_META.write_text(json.dumps({"books": {self.BOOK: {
            "title": "真实小说", "author": "真实作者", "logline": "两位旧友的重逢。",
        }}}, ensure_ascii=False), encoding="utf-8")
        novel_reader._chapters.cache_clear()
        self.addCleanup(novel_reader._chapters.cache_clear)

    def snapshot(self):
        return {str(path.relative_to(self.base)): path.read_bytes() if path.is_file() else None
                for path in self.base.rglob("*")}

    def write_recap(self):
        self.md.write_text("<!-- chunk 0 -->\n## 第 1 片（第 1-8 行）\n\n" + self.RECAP, encoding="utf-8")
        Path(str(self.md) + ".plan.json").write_text(json.dumps({"chunks": [
            {"id": 0, "start": 1, "end": 8, "score": 2},
        ]}), encoding="utf-8")

    def write_graph(self, dossier=True):
        graph = {
            "book_title": "真实小说", "protagonist_name": "林青",
            "stage_names": ["开篇", "重逢", "离乡"],
            "nodes": [
                {"id": "林青", "role": "主角", "faction": "旧友", "weight": 10,
                 "aliases": ["小青"], "stage_bio": ["来到车站。", "见到周宁。", "送别周宁。"]},
                {"id": "周宁", "role": "友人", "faction": "旧友", "weight": 8,
                 "stage_bio": ["返回故乡。", "重逢旧友。", "再次离乡。"]},
                {"id": "陈禾", "role": "配角", "weight": 4, "stage_bio": []},
            ],
            "links": [{"source": "林青", "target": "周宁", "phases": [
                {"label": "旧识", "kind": "ally"}, {"label": "重逢", "kind": "ally"},
            ]}],
        }
        config.temporal_json_path(self.BOOK).write_text(json.dumps(graph, ensure_ascii=False), encoding="utf-8")
        config.temporal_html_path(self.BOOK).write_text("<html>graph</html>", encoding="utf-8")
        if dossier:
            (self.book_dir / "人物档案.json").write_text(json.dumps({"characters": [{
                "id": "林青", "role": "重逢者", "tierLabel": "细心的旧友", "surface": "说话时会认真倾听。",
                "core": "珍惜旧日友谊。", "drive": "为朋友送行。", "flaw": "不善表达告别。",
                "habit": "把票根夹在书里。", "quote": "“路上平安。”", "items": ["旧票根"],
                "novelProfile": {"voice": "轻声说话"}, "moments": [],
            }]}, ensure_ascii=False), encoding="utf-8")


class OriginalNovelTests(ImmersiveTree):
    def test_real_heading_units_keep_titles_and_never_use_character_pagination(self):
        for unit in "章节回卷集":
            with self.subTest(unit=unit):
                headings = [f"第一{unit} 测站初收观测表 河湾再遇送信人", f"第2{unit} 再次出发"]
                text = headings[0] + "\n" + "正文。" * 4000 + "\n" + headings[1] + "\n结尾。"
                self.source.write_text(text, encoding="utf-8")
                novel_reader._chapters.cache_clear()
                directory = novel_reader.read_novel(self.BOOK)
                self.assertEqual([row["title"] for row in directory["chapters"]], headings)
                combined = "\n".join(novel_reader.read_novel(self.BOOK, n)["text"] for n in (1, 2))
                self.assertEqual(combined, text)

    def test_gbk_directory_and_single_chapter_work_without_plan_and_write_nothing(self):
        before = self.snapshot()
        directory = novel_reader.read_novel(self.BOOK)
        self.assertEqual(directory["total"], 3)
        self.assertEqual([row["title"] for row in directory["chapters"]], ["卷首", "第一章 初次相遇", "第二章 再次出发"])
        self.assertTrue(all("text" not in row for row in directory["chapters"]))
        first = novel_reader.read_novel(self.BOOK, 2)
        self.assertEqual(first["text"], "第一章 初次相遇\n林青在车站遇见周宁。\n她记得窗边的雨声。")
        self.assertEqual((first["startLine"], first["endLine"]), (3, 5))
        self.assertFalse(Path(str(self.md) + ".plan.json").exists())
        self.assertEqual(self.snapshot(), before)

    def test_headingless_reading_pages_preserve_all_source_lines_without_plan(self):
        text = "\n".join("没有章节标题的原文。" * 50 for _ in range(40))
        self.source.write_bytes(text.encode("gb18030"))
        before = self.snapshot()
        directory = novel_reader.read_novel(self.BOOK)
        self.assertGreater(directory["total"], 1)
        combined = "\n".join(novel_reader.read_novel(self.BOOK, index)["text"]
                             for index in range(1, directory["total"] + 1))
        self.assertEqual(combined, text)
        self.assertEqual(self.snapshot(), before)


class ImmersiveAdapterTests(ImmersiveTree):
    def test_model_string_nulls_are_cleaned_at_write_and_when_reading_legacy_dossiers(self):
        normalized = dossier_build.normalize({"id": "林青"}, {
            "quote": " null ", "core": "NONE", "surface": "真实刻画",
            "items": ["票根", "null"], "novelProfile": {"powerSystem": "null", "voice": "轻声"},
        }, [])
        self.assertIsNone(normalized["quote"])
        self.assertIsNone(normalized["core"])
        self.assertIsNone(normalized["novelProfile"]["powerSystem"])
        self.assertEqual(normalized["items"], ["票根"])
        self.write_graph()
        path = self.book_dir / "人物档案.json"
        old = json.loads(path.read_text(encoding="utf-8"))
        old["characters"][0]["quote"] = "null"
        old["characters"][0]["novelProfile"]["powerSystem"] = "None"
        path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
        before = self.snapshot()
        payload = immersive_data.build_immersive(self.BOOK)
        lead = payload["dossier"]["characters"][0]
        self.assertEqual(lead["quote"], "")
        self.assertIsNone(lead["novelProfile"]["powerSystem"])
        self.assertEqual(payload["extra"]["林青"]["dialogues"], [])
        self.assertEqual(self.snapshot(), before)

    def test_partial_dossier_does_not_present_graph_only_people_as_generated_profiles(self):
        self.write_graph()
        before = self.snapshot()
        people = immersive_data.build_immersive(self.BOOK)["dossier"]["characters"]
        lead, other = people[:2]
        self.assertEqual(lead["dossierStatus"], "ready")
        self.assertEqual(lead["surfaceSource"], "dossier")
        self.assertEqual(other["dossierStatus"], "pending")
        self.assertEqual(other["surfaceSource"], "graph")
        self.assertEqual(other["arcSource"], "graph")
        self.assertTrue(other["arc"])
        self.assertEqual(self.snapshot(), before)

    def test_missing_source_remains_in_catalog_with_explicit_reading_unavailable(self):
        self.write_recap()
        self.source.unlink()
        before = self.snapshot()
        book = library_catalog.build_catalog()["books"][0]
        self.assertFalse(book["hasSource"])
        self.assertEqual(next(s for s in book["stages"] if s["id"] == "raw")["detail"], "原文缺失")
        self.assertEqual(self.snapshot(), before)

    def test_asset_manifest_binds_portrait_only_to_exact_book_and_character(self):
        self.write_graph(dossier=False)
        other_book = "另一本同名人物小说"
        (config.ROOT / f"{other_book}.txt").write_bytes(self.RAW.encode("gb18030"))
        other_dir = config.OUT_DIR / other_book
        other_dir.mkdir()
        other_dir.joinpath("人物关系-多幕.json").write_bytes(config.temporal_json_path(self.BOOK).read_bytes())
        assets = config.FRONTEND_DIR / "immersive" / "assets"
        portraits = assets / "portraits"
        portraits.mkdir(parents=True)
        (portraits / "real_lin_qing_portrait.webp").write_bytes(b"test-portrait")
        (assets / "manifest.json").write_text(json.dumps({"books": {
            self.BOOK: {"林青": "real_lin_qing", "周宁": "missing_image"},
        }}, ensure_ascii=False), encoding="utf-8")
        before = self.snapshot()
        here = immersive_data.build_immersive(self.BOOK)
        there = immersive_data.build_immersive(other_book)
        lead = here["dossier"]["characters"][0]
        self.assertEqual(lead["assetSlug"], "real_lin_qing")
        self.assertEqual(lead["gallery"][0]["src"], "/immersive/assets/portraits/real_lin_qing_portrait.webp")
        self.assertEqual(here["dossier"]["characters"][1]["gallery"], [])
        for character in there["dossier"]["characters"]:
            self.assertEqual(character["gallery"], [])
            self.assertNotIn("assetSlug", character)
        self.assertEqual(self.snapshot(), before)

    def test_asset_manifest_ignores_path_slug_and_missing_portraits(self):
        self.write_graph(dossier=False)
        assets = config.FRONTEND_DIR / "immersive" / "assets"
        portraits = assets / "portraits"
        portraits.mkdir(parents=True)
        (assets / "manifest.json").write_text(json.dumps({"books": {self.BOOK: {
            "林青": "../other", "周宁": "not_available", "陈禾": None,
        }}}), encoding="utf-8")
        before = self.snapshot()
        payload = immersive_data.build_immersive(self.BOOK)
        self.assertTrue(all(character["gallery"] == [] for character in payload["dossier"]["characters"]))
        self.assertTrue(all("assetSlug" not in character for character in payload["dossier"]["characters"]))
        self.assertEqual(self.snapshot(), before)

    def test_empty_optional_fields_have_consistent_live_adapter_types(self):
        self.write_graph(dossier=False)
        before = self.snapshot()
        payload = immersive_data.build_immersive(self.BOOK)
        self.assertEqual(payload["book"]["hotspots"], [])
        self.assertEqual(payload["book"]["epigraph"], "")
        self.assertEqual(payload["dossier"]["radarDims"], [])
        for character in payload["dossier"]["characters"]:
            for key in ("aliases", "items", "gallery", "arc", "moments", "bonds"):
                self.assertIsInstance(character[key], list, (character["id"], key))
            for key in ("quote", "ending", "surface", "core", "drive", "flaw", "habit"):
                self.assertIsInstance(character[key], str, (character["id"], key))
            self.assertIsNone(character["stats"])
            self.assertEqual(character["visualSpec"], {"variants": [], "palette": []})
            meta = payload["immersion"][character["id"]]
            self.assertIsInstance(meta["soundscape"], dict)
            self.assertEqual([act["act"] for act in meta["acts"]], [1, 2, 3])
            self.assertEqual(meta["exhibits"], [])
            self.assertEqual(payload["extra"][character["id"]]["dialogues"], [])
        for row in payload["sourceChapters"]:
            self.assertIsNone(row["paragraphs"])
            chapter = novel_reader.read_novel(self.BOOK, row["no"])
            self.assertTrue(chapter["text"])
        self.assertFalse(Path(str(self.md) + ".plan.json").exists())
        self.assertEqual(self.snapshot(), before)

    def test_original_chapter_metadata_and_recap_paragraphs_are_separate_and_read_only(self):
        self.write_recap()
        before = self.snapshot()
        payload = immersive_data.build_immersive(self.BOOK)
        self.assertTrue(payload["hasSource"])
        self.assertEqual(len(payload["sourceChapters"]), 3)
        self.assertEqual(payload["book"]["chapters"], payload["sourceChapters"])
        self.assertEqual(payload["sourceChapters"][1]["title"], "第一章 初次相遇")
        self.assertEqual(payload["recapChapters"][0]["title"], "第 1 片")
        recap_text = "\n".join(p["text"] for p in payload["recapChapters"][0]["paragraphs"])
        self.assertEqual(recap_text, self.RECAP)
        self.assertNotIn("<!-- chunk", recap_text)
        self.assertNotIn(self.RECAP, json.dumps(payload["sourceChapters"], ensure_ascii=False))
        self.assertEqual(self.snapshot(), before)

    def test_graph_and_dossier_map_real_characters_bonds_and_immersion_fields(self):
        self.write_graph()
        self.write_recap()
        before = self.snapshot()
        payload = immersive_data.build_immersive(self.BOOK)
        characters = payload["dossier"]["characters"]
        self.assertEqual([character["id"] for character in characters], ["林青", "周宁", "陈禾"])
        lead = characters[0]
        self.assertEqual(lead["surface"], "说话时会认真倾听。")
        self.assertEqual(lead["role"], "重逢者")
        self.assertEqual(lead["aliases"], ["小青"])
        self.assertEqual(lead["items"], ["旧票根"])
        self.assertEqual(lead["bonds"][0]["target"], "周宁")
        self.assertEqual(lead["bonds"][0]["rel"], "重逢")
        self.assertEqual(lead["bonds"][0]["note"], "旧识；重逢")
        self.assertTrue(lead["arc"])
        self.assertEqual(payload["graphUrl"], "/graphs/" + quote(self.BOOK, safe=""))
        exhibits = payload["immersion"]["林青"]["exhibits"]
        self.assertEqual([item["title"] for item in exhibits], ["旧票根"])
        self.assertEqual(exhibits[0]["marginNote"], "“路上平安。”")
        self.assertEqual(len(payload["immersion"]["林青"]["acts"]), 3)
        self.assertEqual(payload["extra"]["林青"]["dialogues"][0]["line"], "“路上平安。”")
        self.assertEqual(self.snapshot(), before)

    def test_source_only_book_has_empty_real_people_and_recap_without_demo_data(self):
        before = self.snapshot()
        payload = immersive_data.build_immersive(self.BOOK)
        self.assertEqual(payload["dossier"]["characters"], [])
        self.assertEqual(payload["recapChapters"], [])
        self.assertEqual(payload["immersion"], {})
        self.assertEqual(payload["extra"], {})
        self.assertTrue(payload["hasSource"])
        self.assertTrue(payload["book"]["image"].startswith("data:image/svg+xml,"))
        encoded = json.dumps(payload, ensure_ascii=False)
        for demo_fact in ("破局者", "苏晚晴", "三千万", "星辰并购", "九霄问道录", "沈星河"):
            self.assertNotIn(demo_fact, encoded)
        self.assertEqual(self.snapshot(), before)

    def test_graph_without_dossier_uses_explicit_placeholders_and_no_invented_facts(self):
        self.write_graph(dossier=False)
        before = self.snapshot()
        payload = immersive_data.build_immersive(self.BOOK)
        lead = payload["dossier"]["characters"][0]
        self.assertEqual(lead["surface"], "来到车站。")
        # 没有档案时 tier 不再抄 role，否则详情页会连着显示两遍「主角」
        self.assertEqual(lead["tierLabel"], "登场人物")
        self.assertEqual(lead["role"], "主角")
        self.assertEqual(lead["core"], "尚无记录")
        self.assertEqual(lead["quote"], "")
        self.assertEqual(lead["items"], [])
        self.assertEqual(lead["gallery"], [])
        self.assertIsNone(lead["stats"])
        self.assertEqual(payload["immersion"]["林青"]["exhibits"], [])
        self.assertEqual(payload["extra"]["林青"]["dialogues"], [])
        for invented in ("隐藏线索", "解开后面谜团", "私人日记", "苏晚晴", "走到这一步，没人能替我做决定"):
            self.assertNotIn(invented, json.dumps(payload, ensure_ascii=False))
        self.assertEqual(self.snapshot(), before)

    def test_book_with_only_output_can_open_without_source_or_generated_people(self):
        self.source.unlink()
        before = self.snapshot()
        payload = immersive_data.build_immersive(self.BOOK)
        self.assertFalse(payload["hasSource"])
        self.assertEqual(payload["sourceChapters"], [])
        self.assertEqual(payload["recapChapters"], [])
        self.assertEqual(payload["dossier"]["characters"], [])
        self.assertEqual(self.snapshot(), before)

    def test_catalog_uses_shared_immersive_template_for_each_book(self):
        before = self.snapshot()
        book = library_catalog.build_catalog()["books"][0]
        self.assertTrue(book["detailReady"])
        self.assertEqual(book["detailUrl"], "/immersive/index.html?book=" + quote(self.BOOK, safe=""))
        self.assertFalse((config.FRONTEND_DIR / "immersive" / self.BOOK).exists())
        self.assertEqual(self.snapshot(), before)

    def test_read_path_repairs_protagonist_faction_on_existing_graph(self):
        # 已落盘的旧图里主角阵营可能是「其他」，读取时补成「主角」
        self.write_graph(dossier=False)
        graph = json.loads(config.temporal_json_path(self.BOOK).read_text(encoding="utf-8"))
        graph["nodes"][0]["faction"] = "其他"
        config.temporal_json_path(self.BOOK).write_text(json.dumps(graph, ensure_ascii=False), encoding="utf-8")
        payload = immersive_data.build_immersive(self.BOOK)
        lead = next(c for c in payload["dossier"]["characters"] if c["id"] == "林青")
        self.assertEqual(lead["faction"], "主角")


class ImmersiveHttpTests(ImmersiveTree):
    def setUp(self):
        super().setUp()
        self.httpd = library_server.make_server(0, None)
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)

    def get(self, route):
        connection = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=3)
        try:
            connection.request("GET", route)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_immersive_endpoint_returns_real_book_and_does_not_write_products(self):
        before = self.snapshot()
        code, payload = self.get("/api/immersive?book=" + quote(self.BOOK))
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["bookId"], self.BOOK)
        self.assertEqual(payload["book"]["title"], "真实小说")
        self.assertEqual(payload["book"]["author"], "真实作者")
        self.assertEqual(self.snapshot(), before)

    def test_second_server_cannot_bind_the_active_library_port(self):
        second = None
        try:
            with self.assertRaises(OSError):
                second = library_server.make_server(self.httpd.server_port, None)
        finally:
            if second is not None:
                second.server_close()
        code, payload = self.get("/api/novel?book=" + quote(self.BOOK))
        self.assertEqual(code, 200, payload)

    def test_novel_directory_and_single_chapter_endpoints_do_not_depend_on_plan(self):
        before = self.snapshot()
        code, directory = self.get("/api/novel?book=" + quote(self.BOOK))
        self.assertEqual(code, 200, directory)
        self.assertEqual(directory["total"], 3)
        code, chapter = self.get("/api/novel?book=" + quote(self.BOOK) + "&chapter=3")
        self.assertEqual(code, 200, chapter)
        self.assertEqual(chapter["text"], "第二章 再次出发\n周宁告别了故乡。\n故事继续。")
        self.assertEqual(self.snapshot(), before)

    def test_both_endpoints_reject_paths_and_missing_books_with_structured_errors(self):
        for endpoint in ("/api/immersive", "/api/novel"):
            for unsafe in ("../outside", "C:outside", "bad\\path"):
                with self.subTest(endpoint=endpoint, unsafe=unsafe):
                    code, payload = self.get(endpoint + "?book=" + quote(unsafe, safe=""))
                    self.assertEqual(code, 400, payload)
                    self.assertEqual(payload["status"], 400)
            with self.subTest(endpoint=endpoint, missing=True):
                code, payload = self.get(endpoint + "?book=" + quote("不存在的书"))
                self.assertEqual(code, 404, payload)
                self.assertEqual(payload["status"], 404)

    def test_novel_rejects_missing_and_malformed_chapter_numbers(self):
        for chapter, expected in (("0", 404), ("99", 404), ("abc", 400)):
            with self.subTest(chapter=chapter):
                code, payload = self.get("/api/novel?book=" + quote(self.BOOK) + "&chapter=" + chapter)
                self.assertEqual(code, expected, payload)


class OriginalProgressTests(ImmersiveTree):
    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(user_state, "STATE_DIR", self.base / "state"))
        self.stack.enter_context(patch.object(user_state, "STATE_FILE", self.base / "state" / "state.json"))
        self.stack.enter_context(patch.object(site_config, "CONFIG_DIR", self.base / "settings"))
        self.stack.enter_context(patch.object(site_config, "UI_PATH", self.base / "settings" / "ui.json"))
        self.stack.enter_context(patch.object(site_config, "PIPELINE_PATH", self.base / "settings" / "pipeline.json"))

    def test_original_chapter_roundtrips_alongside_existing_recap_progress(self):
        before_input_output = {key: value for key, value in self.snapshot().items()
                               if key.startswith(("input", "output"))}
        user_state.merge({"reading": {self.BOOK: {"lastChunk": 4, "originalChapter": 2}}})
        reading = user_state.read()["reading"][self.BOOK]
        self.assertEqual(reading["lastChunk"], 4)
        self.assertEqual(reading["originalChapter"], 2)
        user_state.merge({"reading": {self.BOOK: {"lastChunk": 5, "mode": "recap"}}})
        reread = user_state.read()["reading"][self.BOOK]
        self.assertEqual((reread["lastChunk"], reread["originalChapter"], reread["mode"]), (5, 2, "recap"))
        self.assertEqual(json.loads(user_state.STATE_FILE.read_text(encoding="utf-8"))["reading"][self.BOOK]["originalChapter"], 2)
        self.assertFalse(site_config.UI_PATH.exists())
        self.assertEqual({key: value for key, value in self.snapshot().items()
                          if key.startswith(("input", "output"))}, before_input_output)

    def test_original_chapter_rejects_invalid_types_without_persisting(self):
        for value in (False, True, 0, -1, "2", 1.5, [], {}):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    user_state.merge({"reading": {self.BOOK: {"lastChunk": 1, "originalChapter": value}}})
                self.assertFalse(user_state.STATE_FILE.exists())
                self.assertFalse(site_config.UI_PATH.exists())


class BrowserSaveQueueTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required to execute the live browser adapter")
    def test_actual_browser_adapter_serializes_progress_saves_and_retries_failures(self):
        adapter = Path(__file__).resolve().parents[1] / "前端展示" / "immersive" / "js" / "library-data.js"
        program = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const script = fs.readFileSync(process.argv[1], 'utf8');
const calls = [];
let persisted = null;
let active = 0;
let maxActive = 0;
const context = {};
context.window = context;
context.API = {put(route, body) {
  assert.equal(route, '/api/state');
  active++;
  maxActive = Math.max(maxActive, active);
  return new Promise((resolve, reject) => {
    const snapshot = JSON.parse(JSON.stringify(body));
    calls.push({snapshot,
      succeed() { persisted = snapshot.reading.real; active--; resolve({ok:true}); },
      fail() { active--; resolve({ok:false,error:{title:'temporary failure'}}); },
      reject() { active--; reject(new Error('network unavailable')); }
    });
  });
}};
vm.createContext(context);
vm.runInContext(script, context, {filename:'library-data.js'});
const adapter = context.LibraryImmersion;
adapter.data = {bookId:'real',book:{chapters:[{no:1},{no:2},{no:3}]}};
adapter.reading = {lastChunk:5};
adapter.mode = 'source';
const tick = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  const first = adapter.save(0, true);
  const second = adapter.save(1, true);
  const duplicate = adapter.save(1, true);
  assert.equal(duplicate, second, 'same requested chapter must reuse its queued save');
  await tick();
  assert.equal(calls.length, 1, 'second HTTP request must wait for first response');
  assert.equal(calls[0].snapshot.reading.real.originalChapter, 1);
  calls[0].succeed();
  await first;
  await tick();
  assert.equal(calls.length, 2);
  assert.equal(calls[1].snapshot.reading.real.originalChapter, 2);
  assert.equal(calls[1].snapshot.reading.real.lastChunk, 5);
  calls[1].succeed();
  await second;
  assert.equal(maxActive, 1);
  assert.equal(persisted.originalChapter, 2);
  assert.equal(adapter.lastSaved, 'source:2');

  const failed = adapter.save(2, true);
  await tick();
  calls[2].fail();
  assert.equal((await failed).ok, false);
  assert.equal(adapter.lastSaved, 'source:2', 'failed save cannot be marked persisted');
  const retried = adapter.save(2, true);
  await tick();
  assert.equal(calls.length, 4, 'an HTTP failure must allow retrying the same chapter');
  calls[3].succeed();
  await retried;
  assert.equal(persisted.originalChapter, 3);

  const rejected = adapter.save(0, true);
  await tick();
  calls[4].reject();
  assert.equal((await rejected).ok, false);
  const networkRetry = adapter.save(0, true);
  await tick();
  assert.equal(calls.length, 6, 'a rejected HTTP promise must also permit same-chapter retry');
  calls[5].succeed();
  await networkRetry;
  assert.equal(persisted.originalChapter, 1);
  assert.equal(maxActive, 1);
  console.log('save queue ordering, deduplication and failure retries OK');
})().catch(error => {console.error(error.stack);process.exitCode = 1;});
"""
        result = subprocess.run([shutil.which("node"), "-e", program, str(adapter)],
                                capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("failure retries OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
