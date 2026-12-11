import http.client
import io
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, "src")

import book_edit
import config
import library_server as S
import user_state

try:
    from PIL import Image
except ImportError:
    Image = None


def use_test_sources(test, *names):
    root = Path(test.tmp.name) / "input"
    root.mkdir()
    for name in names:
        (root / f"{name}.txt").write_text("第一章 测试\n原文夹具。", encoding="utf-8")
    sources = patch.object(config, "ROOT", root)
    sources.start()
    test.addCleanup(sources.stop)


class FakeRunner:
    def __init__(self, current=None):
        self.state = {"current": current, "queue": [], "recent": [],
                      "server_now": "2026-12-04T20:00:00+08:00", "tick": 7}
        self.enqueued = []

    def status(self):
        return dict(self.state)

    def enqueue(self, book, action="recap", **args):
        self.enqueued.append((book, action, args))
        return "t-test"

    def start(self):
        return self

    def stop(self):
        return None


class PureChecks(unittest.TestCase):
    def test_tail_missing_file_is_empty(self):
        self.assertEqual(S.tail_lines(Path("/nonexistent/x.log")), [])

    def test_tail_keeps_last_n(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.log"
            p.write_text("\n".join(str(i) for i in range(30)), encoding="utf-8")
            self.assertEqual(S.tail_lines(p, 3), ["27", "28", "29"])

    def test_static_blocks_escape(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a.css").write_text("x", encoding="utf-8")
            (Path(d).parent / "secret.txt").write_text("no", encoding="utf-8")
            self.assertIsNotNone(S.resolve_static("/a.css", root))
            self.assertIsNone(S.resolve_static("/../secret.txt", root))

    def test_static_missing_returns_none(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(S.resolve_static("/nope.html", Path(d)))

    def test_error_body_has_rfc7807_fields(self):
        b = S.error_body(409, 4001, "busy", "已有任务在跑")
        for k in ("type", "title", "status", "detail", "instance",
                  "code", "slug", "user_hint", "retryable"):
            self.assertIn(k, b)
        self.assertTrue(b["type"].startswith("https://"))

    def test_is_busy(self):
        self.assertFalse(S.is_busy({"current": None}))
        self.assertTrue(S.is_busy({"current": {"id": "t1"}}))

    def test_cover_gallery_sorts_strips_suffix_and_skips_other_files(self):
        import library_catalog
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name in ("乙_16x9.webp", "甲_16x9.webp", "说明.txt"):
                (root / name).write_bytes(b"x")
            items = library_catalog.cover_gallery(root)
        self.assertEqual([i["name"] for i in items], ["乙", "甲"])
        self.assertEqual(items[0]["url"], "./assets/covers/乙_16x9.webp")

    def test_cover_gallery_respects_limit(self):
        import library_catalog
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for i in range(5):
                (root / f"书{i}_16x9.webp").write_bytes(b"x")
            self.assertEqual(len(library_catalog.cover_gallery(root, limit=2)), 2)

    def test_cover_gallery_missing_dir_is_empty(self):
        import library_catalog
        self.assertEqual(library_catalog.cover_gallery(Path("/nonexistent/covers")), [])


class HttpChecks(unittest.TestCase):
    """真起一个服务，用 http.client 打一遍，验证路由与错误体。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        use_test_sources(self, "山口邮局", "渡口纪事-桥沙")
        # /api/books?scan=1 会 book_manifest.sync_catalog 落盘；只把 ROOT 指到临时目录
        # 不够，OUT_DIR 也必须隔离，否则会把夹具书《甲》写进真实 输出/。
        self.out = Path(self.tmp.name) / "输出"
        self.out.mkdir()
        out_dir = patch.object(config, "OUT_DIR", self.out)
        out_dir.start()
        self.addCleanup(out_dir.stop)
        self.runner = FakeRunner()
        self._orig_builder = S.CATALOG_BUILDER
        self._orig_write = S.library_catalog.write_json_atomic
        S.library_catalog.write_json_atomic = lambda *a, **k: None   # 别覆盖真实快照
        self.httpd = S.make_server(0, self.runner)
        self.port = self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        S.CATALOG_BUILDER = self._orig_builder
        S.library_catalog.write_json_atomic = self._orig_write
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def _req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        c.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers=headers)
        r = c.getresponse()
        data = json.loads(r.read().decode("utf-8") or "{}")
        c.close()
        return r.status, data

    def test_health(self):
        code, d = self._req("GET", "/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(d["alive"])
        self.assertIn("model", d)

    def test_books_served(self):
        S.CATALOG_BUILDER = lambda: {"schemaVersion": 1, "catalogVersion": "1",
                                     "books": [{"id": "《甲》", "title": "甲"}],
                                     "filterTags": [], "hiddenDirs": []}
        code, d = self._req("GET", "/api/books")
        self.assertEqual(code, 200)
        self.assertEqual(d["schemaVersion"], 1)
        self.assertEqual(d["books"][0]["id"], "《甲》")

    def test_books_accepts_scan_param(self):
        S.CATALOG_BUILDER = lambda: {"books": [], "filterTags": [], "hiddenDirs": []}
        code, _ = self._req("GET", "/api/books?scan=1")
        self.assertEqual(code, 200)

    def test_art_providers_are_readable(self):
        code, d = self._req("GET", "/api/art/providers")
        self.assertEqual(code, 200)
        self.assertIn("banana", d["providers"])
        self.assertNotIn("api_key", d["providers"]["banana"])

    def test_art_provider_rejects_unknown(self):
        code, _ = self._req("POST", "/api/art/provider", {"provider": "nope"})
        self.assertEqual(code, 400)

    def test_books_failure_is_500_with_code(self):
        def boom():
            raise RuntimeError("输出/ 读不了")
        S.CATALOG_BUILDER = boom
        code, d = self._req("GET", "/api/books")
        self.assertEqual(code, 500)
        self.assertEqual(d["code"], 4001)
        self.assertIn("输出/", d["detail"])

    def test_particles_lists_covers(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "甲_16x9.webp").write_bytes(b"x")
            with patch.object(config, "COVERS_DIR", root):
                code, data = self._req("GET", "/api/particles")
        self.assertEqual(code, 200)
        self.assertEqual(data["covers"], [{"url": "./assets/covers/甲_16x9.webp", "name": "甲"}])

    def test_homepage_is_served(self):
        """`前端展示/index.html` 存在就等于首页能开（静态根就是它），并且已接 /api/books。"""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", "/")
        r = c.getresponse()
        body = r.read()
        c.close()
        self.assertEqual(r.status, 200)
        self.assertIn(b"loadBooksFromServer", body)

    def test_process_shape(self):
        code, d = self._req("GET", "/api/process")
        self.assertEqual(code, 200)
        self.assertEqual(d["schema_version"], 2)      # 2026-12-05 起多任务类型
        for k in ("current", "queue", "recent", "books", "failedChunks"):
            self.assertIn(k, d)
        self.assertIn("modelDisplay", d["server"])
        # server.alive 以前写死 True，现在是模型服务的真实探活
        self.assertIn("alive", d["server"])
        self.assertIn("phase", d["server"])

    def test_unknown_api_is_501_with_hint(self):
        code, d = self._req("GET", "/api/nope")
        self.assertEqual(code, 501)
        self.assertEqual(d["slug"], "not_implemented")
        self.assertTrue(d["user_hint"])

    def test_run_without_book_is_400(self):
        code, d = self._req("POST", "/api/run", {})
        self.assertEqual(code, 400)
        self.assertEqual(d["code"], 2101)

    def test_run_unknown_book_is_400(self):
        code, d = self._req("POST", "/api/run", {"book": "不存在的书"})
        self.assertEqual(code, 400)
        self.assertEqual(d["slug"], "book_not_found")

    def test_duplicate_returns_409(self):
        """同一本书同一个阶段已经在跑，再点一次给 409 duplicate（不是 busy）。"""
        self.runner.state["current"] = {"id": "t0", "book": "山口邮局", "action": "recap"}
        code, d = self._req("POST", "/api/run", {"book": "山口邮局"})
        self.assertEqual(code, 409)
        self.assertEqual(d["code"], 4001)
        self.assertEqual(d["slug"], "duplicate")

    def test_queue_while_busy_is_allowed(self):
        """单槽串行但允许多条排队：跑着一本时，另一本书照样能入队。"""
        self.runner.state["current"] = {"id": "t0", "book": "山口邮局", "action": "recap"}
        code, d = self._req("POST", "/api/run", {"book": "渡口纪事-桥沙", "action": "recap"})
        self.assertEqual(code, 202)
        self.assertTrue(d["ok"])
        self.assertEqual(self.runner.enqueued[-1][1], "recap")

    def test_retry_needs_chunk(self):
        code, d = self._req("POST", "/api/retry", {"book": "山口邮局"})
        self.assertEqual(code, 400)
        self.assertEqual(d["slug"], "chunk_required")

    def test_log_returns_lines(self):
        code, d = self._req("GET", "/api/log?lines=10")
        self.assertEqual(code, 200)
        self.assertIsInstance(d["lines"], list)

    def test_static_missing_404(self):
        code, d = self._req("GET", "/no-such-page.html")
        self.assertEqual(code, 404)
        self.assertEqual(d["slug"], "static_not_found")


class StateApiChecks(unittest.TestCase):
    """GET/PUT /api/state —— 读写 状态/state.json。"""

    def setUp(self):
        self._orig_dir = user_state.STATE_DIR
        self.tmp = tempfile.TemporaryDirectory()
        user_state.STATE_DIR = Path(self.tmp.name)
        user_state.STATE_FILE = user_state.STATE_DIR / "state.json"
        self.runner = FakeRunner()
        self._orig_builder = S.CATALOG_BUILDER
        S.CATALOG_BUILDER = lambda: {"books": []}
        self.httpd = S.make_server(0, self.runner)
        self.port = self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        user_state.STATE_DIR = self._orig_dir
        user_state.STATE_FILE = user_state.STATE_DIR / "state.json"
        S.CATALOG_BUILDER = self._orig_builder
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def _req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        c.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers=headers)
        r = c.getresponse()
        data = json.loads(r.read().decode("utf-8") or "{}")
        c.close()
        return r.status, data

    def test_state_get_returns_defaults(self):
        code, d = self._req("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertIn("reading", d)
        self.assertIn("prefs", d)
        self.assertEqual(d["schemaVersion"], 1)

    def test_state_put_merges_and_roundtrips(self):
        code, d = self._req("PUT", "/api/state",
                            {"reading": {"《北岸来信》": {"lastChunk": 7,
                                                       "updatedAt": "2026-12-05"}}})
        self.assertEqual(code, 200)
        self.assertTrue(d["ok"])
        code, d = self._req("GET", "/api/state")
        self.assertEqual(d["reading"]["《北岸来信》"]["lastChunk"], 7)

    def test_state_put_rejects_unknown_section(self):
        code, d = self._req("PUT", "/api/state", {"topSecret": {}})
        self.assertEqual(code, 400)
        self.assertEqual(d["slug"], "state_invalid")

    def test_state_put_empty_body_is_400(self):
        code, d = self._req("PUT", "/api/state", {})
        self.assertEqual(code, 400)
        self.assertEqual(d["slug"], "body_required")


class DeprecatedAndGraphChecks(unittest.TestCase):
    """_deprecated 静态拒访、/graphs 越界、/api/model 切换。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        use_test_sources(self, "山口邮局")
        self._original_model_paths = (config._ACTIVE_FILE, S.model_service.CONFIG_PATH, config.ACTIVE_MODEL)
        config._ACTIVE_FILE = Path(self.tmp.name) / "active-model.txt"
        S.model_service.CONFIG_PATH = Path(self.tmp.name) / "service.json"
        self._orig_root = S.WEB_ROOT
        self._orig_out = S.GRAPH_ROOT
        S.WEB_ROOT = Path(self.tmp.name)
        (S.WEB_ROOT / "assets" / "_deprecated").mkdir(parents=True)
        (S.WEB_ROOT / "assets" / "_deprecated" / "old.html").write_text("x", encoding="utf-8")
        (S.WEB_ROOT / "ok.html").write_text("y", encoding="utf-8")
        self._out = Path(self.tmp.name) / "输出"
        self._out.mkdir()
        S.GRAPH_ROOT = self._out
        self.runner = FakeRunner()
        self._orig_builder = S.CATALOG_BUILDER
        S.CATALOG_BUILDER = lambda: {"books": []}
        self.httpd = S.make_server(0, self.runner)
        self.port = self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        config._ACTIVE_FILE, S.model_service.CONFIG_PATH, original_model = self._original_model_paths
        config.activate_model(original_model, persist=False)
        S.WEB_ROOT = self._orig_root
        S.GRAPH_ROOT = self._orig_out
        S.CATALOG_BUILDER = self._orig_builder
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def _req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        c.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers=headers)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            data = json.loads(raw.decode("utf-8")) if raw.strip() else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            data = {"_raw": raw[:200].decode("utf-8", errors="replace")}
        return r.status, data

    def test_deprecated_is_blocked(self):
        code, _ = self._req("GET", "/assets/_deprecated/old.html")
        self.assertEqual(code, 404)

    def test_normal_static_still_works(self):
        code, _ = self._req("GET", "/ok.html")
        self.assertEqual(code, 200)

    def test_graphs_escape_blocked(self):
        code, _ = self._req("GET", "/graphs/../../etc/passwd")
        self.assertIn(code, (403, 404))

    def test_graphs_missing_book_404(self):
        import urllib.parse
        encoded = urllib.parse.quote("没有这本书")
        code, d = self._req("GET", f"/graphs/{encoded}")
        self.assertEqual(code, 404)
        self.assertEqual(d["slug"], "graph_not_found")

    def _fake_book(self, name="测试书"):
        """造一本最小可渲染的书，并让 /graphs 路由的 config.OUT_DIR 指到它。"""
        d = self._out / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "人物全景图-多幕.html").write_text("<html>旧渲染器产物</html>", encoding="utf-8")
        graph = {
            "schema_version": 3, "book_title": name, "protagonist_name": "甲",
            "stage_names": ["第一幕"], "tier_names": ["上层", "中层", "下层"],
            "nodes": [
                {"id": "甲", "short_name": "甲", "aliases": [], "faction": "甲派", "tier": 1,
                 "weight": 9, "start": 0, "dead_at": 99, "role": "主角", "stage_bio": ["登场"]},
                {"id": "乙", "short_name": "乙", "aliases": [], "faction": "乙派", "tier": 2,
                 "weight": 6, "start": 0, "dead_at": 99, "role": "配角", "stage_bio": ["登场"]},
            ],
            "links": [{"source": "甲", "target": "乙",
                       "phases": [{"label": "同盟", "kind": "ally", "flipped": False,
                                   "evidence": "原文一句。"}]}],
            "protagonist_journey": [],
        }
        (d / "人物关系-多幕.json").write_text(json.dumps(graph, ensure_ascii=False),
                                             encoding="utf-8")
        return name

    def _raw_graph(self, name):
        import http.client
        import urllib.parse
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request("GET", "/graphs/" + urllib.parse.quote(name))
        r = c.getresponse()
        body = r.read().decode("utf-8", errors="replace")
        c.close()
        return r.status, body

    def test_graphs_serves_v3_page(self):
        """生产 /graphs 按需渲染 v3 关系页，并带回图书馆出口。"""
        name = self._fake_book()
        original = config.OUT_DIR
        config.OUT_DIR = self._out
        try:
            code, body = self._raw_graph(name)
        finally:
            config.OUT_DIR = original
        self.assertEqual(code, 200)
        self.assertIn('id="graph-svg"', body)
        self.assertIn("回到图书馆", body)
        self.assertNotIn("旧渲染器产物", body)

    def test_graphs_falls_back_when_v3_missing(self):
        """v3 目录不在时必须回退旧渲染器，而不是 500。"""
        name = self._fake_book("回退书")
        original_out, original_dir = config.OUT_DIR, S.relation_v3_html.V3_RELATION_DIR
        original_mod = S.relation_v3_html._module
        config.OUT_DIR = self._out
        S.relation_v3_html.V3_RELATION_DIR = Path(self.tmp.name) / "没有v3"
        S.relation_v3_html._module = None
        try:
            code, body = self._raw_graph(name)
        finally:
            config.OUT_DIR = original_out
            S.relation_v3_html.V3_RELATION_DIR = original_dir
            S.relation_v3_html._module = original_mod
        self.assertEqual(code, 200)
        self.assertIn("人物全景与主角晋升图", body)      # 旧渲染器的标题
        self.assertNotIn("回到图书馆", body)            # v3 才有的回程出口
        self.assertNotIn("旧渲染器产物", body)   # 数据齐时会现渲染旧渲染器，不是吐旧文件

    def test_model_switch_and_invalid(self):
        code, d = self._req("POST", "/api/model", {"model": "gemma12b"})
        self.assertEqual(code, 200)
        self.assertTrue(d["ok"])
        self.assertTrue(d["needRestart"])
        code, d = self._req("POST", "/api/model", {"model": "不存在的"})
        self.assertEqual(code, 400)
        self.assertEqual(d["slug"], "model_unknown")

    def test_graph_action_enqueues(self):
        """关系图不再是 501：前置齐了入队 202，缺解说稿给 409 + prerequisite_missing。"""
        code, d = self._req("POST", "/api/graph", {"book": "山口邮局"})
        self.assertIn(code, (202, 409))
        if code == 202:
            self.assertEqual(d["action"], "graph")
        else:
            self.assertEqual(d["slug"], "prerequisite_missing")
            self.assertTrue(d["user_hint"])

    def test_run_rejects_unknown_action(self):
        code, d = self._req("POST", "/api/run", {"book": "山口邮局", "action": "剪视频"})
        self.assertEqual(code, 400)
        self.assertEqual(d["slug"], "unknown_action")
        self.assertIn("dossier", d["user_hint"])

    def test_pending_lists_input_txt(self):
        code, d = self._req("GET", "/api/pending")
        self.assertEqual(code, 200)
        self.assertIn("items", d)
        self.assertIn("count", d)
        for item in d["items"]:
            self.assertTrue(item["id"])
            self.assertTrue(item["fileName"].lower().endswith(".txt"))

    def test_service_status_shape(self):
        code, d = self._req("GET", "/api/service")
        self.assertEqual(code, 200)
        for k in ("phase", "alive", "port", "model", "models", "config", "log_tail"):
            self.assertIn(k, d)
        self.assertIn(d["phase"], ("ready", "starting", "stopped", "failed", "unknown"))
        self.assertTrue(any(m["key"] == d["model"] for m in d["models"]))


class ConfigApiChecks(unittest.TestCase):
    """GET/PUT /api/config 与 /api/config/reset —— 配置读写只落临时目录。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._orig = (S.site_config.UI_PATH, S.site_config.PIPELINE_PATH,
                      S.site_config.TAXONOMY_PATH, S.site_config.CONFIG_DIR)
        S.site_config.CONFIG_DIR = self.root
        S.site_config.UI_PATH = self.root / "ui.json"
        S.site_config.PIPELINE_PATH = self.root / "pipeline.json"
        S.site_config.TAXONOMY_PATH = self.root / "taxonomy.json"
        # 重置词表会顺带清 标签/ 下的打标缓存。不隔离 TAGS_DIR 就会删掉真实产物
        # （实测跑一次全量测试，5 本书的打标结果全没了）。
        self.tags = self.root / "标签"
        self.tags.mkdir()
        self._orig_tags = config.TAGS_DIR
        config.TAGS_DIR = self.tags
        # /api/books 会把快照写回 config.BOOKS_JSON；不隔离就会清空真实书架。
        self._orig_books_json = config.BOOKS_JSON
        config.BOOKS_JSON = self.root / "books.json"
        self._orig_builder = S.CATALOG_BUILDER
        S.CATALOG_BUILDER = lambda **kw: {"books": [], "filterTags": [], "hiddenDirs": []}
        self.httpd = S.make_server(0, FakeRunner())
        self.port = self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        (S.site_config.UI_PATH, S.site_config.PIPELINE_PATH,
         S.site_config.TAXONOMY_PATH, S.site_config.CONFIG_DIR) = self._orig
        config.TAGS_DIR = self._orig_tags
        config.BOOKS_JSON = self._orig_books_json
        S.CATALOG_BUILDER = self._orig_builder
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def _req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        c.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers=headers)
        r = c.getresponse()
        data = json.loads(r.read().decode("utf-8") or "{}")
        c.close()
        return r.status, data

    def test_get_config_shape(self):
        code, d = self._req("GET", "/api/config")
        self.assertEqual(code, 200)
        for key in ("taxonomy", "ui", "pipeline", "stages", "readonly",
                    "art", "model", "files", "pipelineWired"):
            self.assertIn(key, d)
        self.assertEqual(len(d["stages"]), 7)
        self.assertEqual(len(d["readonly"]), 5)
        self.assertTrue(d["pipelineWired"])      # 新任务读取保存的生成参数

    def test_put_ui_and_read_back(self):
        code, d = self._req("PUT", "/api/config",
                            {"section": "ui", "data": {"gridCols": 2}})
        self.assertEqual(code, 200)
        self.assertTrue(d["ok"])
        code, d = self._req("GET", "/api/config")
        self.assertEqual(d["ui"]["gridCols"], 2)

    def test_put_ui_invalid_is_422_with_problems(self):
        code, d = self._req("PUT", "/api/config",
                            {"section": "ui", "data": {"fontSize": "巨大"}})
        self.assertEqual(code, 422)
        self.assertEqual(d["code"], 2107)
        self.assertEqual(d["slug"], "config_invalid")
        self.assertIn("fontSize", d["detail"])
        self.assertFalse(S.site_config.UI_PATH.exists())   # 校验失败不落盘

    def test_put_readonly_is_400_with_hint(self):
        code, d = self._req("PUT", "/api/config",
                            {"section": "readonly", "data": {"chunkBase": "1 基"}})
        self.assertEqual(code, 400)
        self.assertEqual(d["code"], 2109)
        self.assertEqual(d["slug"], "config_readonly")
        self.assertTrue(d["user_hint"])

    def test_put_without_section_is_400(self):
        code, d = self._req("PUT", "/api/config", {"data": {}})
        self.assertEqual(code, 400)
        self.assertEqual(d["code"], 2107)

    def test_put_stages_writes_pipeline(self):
        code, _ = self._req("PUT", "/api/config",
                            {"section": "stages", "data": {"dossier": False}})
        self.assertEqual(code, 200)
        saved = json.loads(S.site_config.PIPELINE_PATH.read_text(encoding="utf-8"))
        self.assertFalse(saved["stages"]["dossier"])

    def test_reset_pipeline(self):
        self._req("PUT", "/api/config",
                  {"section": "pipeline", "data": {"targetWordsMin": 600}})
        code, d = self._req("POST", "/api/config/reset", {"section": "pipeline"})
        self.assertEqual(code, 200)
        self.assertTrue(d["restored"])
        self.assertEqual(S.site_config.effective_pipeline()["targetWordsMin"], 450)

    def test_reset_taxonomy_clears_cache_not_wordlist(self):
        S.site_config.TAXONOMY_PATH.write_text('{"dimensions":{}}', encoding="utf-8")
        code, d = self._req("POST", "/api/config/reset", {"section": "taxonomy"})
        self.assertEqual(code, 200)
        self.assertFalse(d["restored"])
        self.assertTrue(S.site_config.TAXONOMY_PATH.exists())

    def test_reset_unknown_is_422(self):
        code, d = self._req("POST", "/api/config/reset", {"section": "nope"})
        self.assertEqual(code, 422)
        self.assertEqual(d["code"], 2107)

    def test_books_include_hidden_flag_reaches_builder(self):
        seen = {}

        def builder(**kw):
            seen.update(kw)
            return {"books": [], "filterTags": [], "hiddenDirs": []}

        S.CATALOG_BUILDER = builder
        self._req("GET", "/api/books?includeHidden=1")
        self.assertTrue(seen.get("include_hidden"))
        seen.clear()
        self._req("GET", "/api/books")
        self.assertFalse(seen)




class ReaderApiChecks(unittest.TestCase):
    """GET /api/chapters 与 /api/source —— 只读临时目录里的假产物。"""

    BOOK = "《甲》"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.out = self.root / "输出"
        self.inp = self.root / "输入"
        book = self.out / self.BOOK
        book.mkdir(parents=True)
        self.inp.mkdir()
        long_text = "一段足够长的正文，用来跨过一百三十字的有效阈值。" * 8
        (book / f"{self.BOOK}_解说.md").write_text(
            f"<!-- chunk 0 -->\n## 第 1 片（第 1-2 行）\n\n{long_text}\n\n"
            f"<!-- chunk 1 -->\n## 第 2 片（第 3-4 行）\n\n", encoding="utf-8")
        (book / f"{self.BOOK}_解说.md.plan.json").write_text(json.dumps({
            "chunks": [{"id": 0, "start": 1, "end": 2, "score": 3, "level": "easy"},
                       {"id": 1, "start": 3, "end": 4, "score": 5, "level": "hard"}],
        }, ensure_ascii=False), encoding="utf-8")
        (book / "耗时质量.jsonl").write_text(json.dumps(
            {"chunk": 0, "score": 88.0, "retries": 0, "status": "ok"}, ensure_ascii=False),
            encoding="utf-8")
        (self.inp / f"{self.BOOK}.txt").write_text(
            "页头\n第二行\n第三行\n第四行\n", encoding="utf-8")

        self._orig = (config.OUT_DIR, config.ROOT)
        config.OUT_DIR = self.out
        config.ROOT = self.inp
        self.httpd = S.make_server(0, FakeRunner())
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        config.OUT_DIR, config.ROOT = self._orig
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def _req(self, method, path, body=None, raw=None):
        import urllib.parse
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        payload = None
        if raw is not None:
            payload = raw
            headers["Content-Type"] = "application/octet-stream"
        elif body is not None:
            payload = json.dumps(body)
            headers["Content-Type"] = "application/json"
        c.request(method, path, body=payload, headers=headers)
        r = c.getresponse()
        data = json.loads(r.read().decode("utf-8") or "{}")
        c.close()
        return r.status, data

    def test_chapters_shape(self):
        import urllib.parse
        code, d = self._req("GET", "/api/chapters?book=" + urllib.parse.quote(self.BOOK))
        self.assertEqual(code, 200)
        self.assertEqual(d["total"], 2)
        self.assertTrue(d["hasBody"])
        self.assertEqual(len(d["chunks"]), 2)
        first = d["chunks"][0]
        self.assertEqual(first["score"], 88.0)
        self.assertEqual(first["difficulty"], 3)      # plan 的 score 是难度
        self.assertNotIn("<!--", first["text"])
        self.assertTrue(d["chunks"][0]["sourceAvailable"])

    def test_chapters_without_book_is_400(self):
        code, d = self._req("GET", "/api/chapters")
        self.assertEqual(code, 400)
        self.assertEqual(d["slug"], "book_required")

    def test_chapters_reject_path_traversal(self):
        code, d = self._req("GET", "/api/chapters?book=..%2F..%2Fetc%2Fpasswd")
        self.assertEqual(code, 400)
        self.assertEqual(d["code"], 2111)

    def test_source_slice(self):
        import urllib.parse
        code, d = self._req("GET", f"/api/source?book={urllib.parse.quote(self.BOOK)}&chunk=1")
        self.assertEqual(code, 200)
        self.assertTrue(d["available"])
        self.assertEqual(d["text"], "页头\n第二行")

    def test_source_needs_chunk(self):
        import urllib.parse
        code, d = self._req("GET", "/api/source?book=" + urllib.parse.quote(self.BOOK))
        self.assertEqual(code, 400)
        self.assertEqual(d["slug"], "chunk_required")

    def test_source_missing_file_is_available_false(self):
        import urllib.parse
        (self.inp / f"{self.BOOK}.txt").unlink()
        code, d = self._req("GET", f"/api/source?book={urllib.parse.quote(self.BOOK)}&chunk=1")
        self.assertEqual(code, 200)
        self.assertFalse(d["available"])


class UploadChecks(unittest.TestCase):
    """POST /api/upload —— 写进临时 输入/。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.inp = self.root / "输入"
        self.inp.mkdir()
        self._orig = config.ROOT
        config.ROOT = self.inp
        self.httpd = S.make_server(0, FakeRunner())
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        config.ROOT = self._orig
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def _post(self, name, data: bytes):
        import urllib.parse
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("POST", "/api/upload?name=" + urllib.parse.quote(name),
                  body=data, headers={"Content-Type": "application/octet-stream"})
        r = c.getresponse()
        payload = json.loads(r.read().decode("utf-8") or "{}")
        c.close()
        return r.status, payload

    def test_upload_utf8(self):
        code, d = self._post("新书.txt", ("测试正文" * 500).encode("utf-8"))
        self.assertEqual(code, 200)
        self.assertEqual(d["book"], "新书")
        self.assertTrue((self.inp / "新书.txt").exists())

    def test_upload_gbk(self):
        code, d = self._post("老书.txt", ("测试正文" * 500).encode("gb18030"))
        self.assertEqual(code, 200)
        self.assertIn(d["encoding"], ("gb18030", "utf-8"))
        self.assertTrue((self.inp / "老书.txt").exists())

    def test_upload_duplicate_is_409(self):
        (self.inp / "已有.txt").write_text("x" * 2000, encoding="utf-8")
        code, d = self._post("已有.txt", ("测试正文" * 500).encode("utf-8"))
        self.assertEqual(code, 409)
        self.assertEqual(d["code"], 2110)

    def test_upload_non_txt_rejected(self):
        code, d = self._post("书.pdf", b"x" * 2000)
        self.assertEqual(code, 400)
        self.assertEqual(d["slug"], "not_txt")


    def test_upload_empty_rejected(self):
        code, d = self._post("空.txt", b"")
        self.assertEqual(code, 400)
        self.assertEqual(d["slug"], "file_empty")

    def test_upload_too_short_rejected(self):
        code, d = self._post("短.txt", "只有几个字".encode("utf-8"))
        self.assertEqual(code, 400)
        self.assertEqual(d["slug"], "text_too_short")

    def test_upload_takes_basename_only(self):
        code, d = self._post("../../逃逸.txt", ("测试正文" * 500).encode("utf-8"))
        self.assertEqual(code, 200)
        self.assertEqual(d["book"], "逃逸")
        self.assertTrue((self.inp / "逃逸.txt").exists())
        self.assertFalse((self.root / "逃逸.txt").exists())

    def test_upload_undecodable_rejected(self):
        code, d = self._post("乱码.txt", bytes(range(256)) * 40)
        self.assertIn(code, (400, 422))
        self.assertIn(d.get("slug"), ("encoding_undetectable", "text_too_short"))


class BookEditHttpChecks(unittest.TestCase):
    """GET/PUT /api/book 与封面上传路由。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._orig = (config.BOOKS_META, config.BOOK_TAGS, config.COVERS_DIR)
        config.BOOKS_META = self.root / "books_meta.json"
        config.BOOK_TAGS = self.root / "book_tags.json"
        config.COVERS_DIR = self.root / "covers"
        config.COVERS_DIR.mkdir()
        self.httpd = S.make_server(0, FakeRunner())
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        config.BOOKS_META, config.BOOK_TAGS, config.COVERS_DIR = self._orig
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def _req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        c.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers=headers)
        r = c.getresponse()
        data = json.loads(r.read().decode("utf-8") or "{}")
        c.close()
        return r.status, data

    def test_meta_and_tags_roundtrip(self):
        import urllib.parse
        book = urllib.parse.quote("《甲》")
        self.assertEqual(self._req("PUT", "/api/book/meta",
                                   {"book": "《甲》", "author": "作者"})[0], 200)
        self.assertEqual(self._req("PUT", "/api/book/tags",
                                   {"book": "《甲》", "tags": ["古典名著"]})[0], 200)
        code, data = self._req("GET", "/api/book?book=" + book)
        self.assertEqual(code, 200)
        self.assertEqual(data["meta"]["author"], "作者")
        self.assertEqual(data["tags"], ["古典名著"])

    @unittest.skipUnless(Image, "Pillow needed for cover conversion")
    def test_cover_upload_writes_cropped_webp(self):
        import urllib.parse
        buffer = io.BytesIO()
        Image.new("RGB", (400, 400), "navy").save(buffer, format="PNG")
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("POST", "/api/book/cover?book=" + urllib.parse.quote("《甲》"),
                  body=buffer.getvalue(), headers={"Content-Type": "image/png"})
        r = c.getresponse()
        data = json.loads(r.read().decode("utf-8") or "{}")
        c.close()
        self.assertEqual(r.status, 200)
        self.assertEqual(data["cover"], "./assets/covers/《甲》_16x9.webp")
        self.assertTrue((config.COVERS_DIR / "《甲》_16x9.webp").is_file())


class BookEditTests(unittest.TestCase):
    """逐书元数据/标签/封面的写盘与校验。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.covers = self.root / "covers"
        self._orig = (config.BOOKS_META, config.BOOK_TAGS, config.COVERS_DIR)
        config.BOOKS_META = self.root / "books_meta.json"
        config.BOOK_TAGS = self.root / "book_tags.json"
        config.COVERS_DIR = self.covers
        self.covers.mkdir()

    def tearDown(self):
        config.BOOKS_META, config.BOOK_TAGS, config.COVERS_DIR = self._orig
        self.tmp.cleanup()

    def test_meta_roundtrip_and_tags_override(self):
        book_edit.update_meta("《甲》", {"title": "甲", "author": "作者", "logline": "一句话"})
        book_edit.update_tags("《甲》", ["古典名著", "世情白描", "古典名著"])
        row = book_edit.meta_for("《甲》")
        self.assertEqual(row["meta"]["author"], "作者")
        self.assertEqual(row["tags"], ["古典名著", "世情白描"])

    def test_tags_can_be_cleared(self):
        book_edit.update_tags("《甲》", ["古典名著"])
        book_edit.update_tags("《甲》", [])
        self.assertEqual(book_edit.meta_for("《甲》")["tags"], [])

    def test_meta_rejects_empty_patch(self):
        with self.assertRaises(ValueError):
            book_edit.update_meta("《甲》", {})

    @unittest.skipUnless(Image, "Pillow needed for cover conversion")
    def test_cover_is_cropped_to_16x9_webp(self):
        buffer = io.BytesIO()
        Image.new("RGB", (400, 400), "navy").save(buffer, format="PNG")
        url = book_edit.save_cover("《甲》", buffer.getvalue())
        path = self.covers / "《甲》_16x9.webp"
        self.assertEqual(url, "./assets/covers/《甲》_16x9.webp")
        self.assertTrue(path.is_file())
        with Image.open(path) as image:
            self.assertEqual(image.size, (1360, 759))
            self.assertEqual(image.format, "WEBP")


if __name__ == "__main__":
    unittest.main()

