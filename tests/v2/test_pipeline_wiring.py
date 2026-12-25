"""真实流程接线回归：入库→标题初编组→证据卡→书简介→角色主档，全部走正式入口并落到真实表."""

from __future__ import annotations

from contextlib import contextmanager
import json
import pathlib
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from chuanshu.pipelines.dossier_art import DossierArtPipeline
from chuanshu.pipelines import incremental_ingest
from chuanshu.pipelines.recap_atoms import TwoTapRecapPipeline
from chuanshu.pipelines.flow_v2_pipeline import (
    confirm_flow_v2_group,
    run_library_flow_v2,
    split_flow_v2_group,
)
from chuanshu.pipelines.work_summary import WorkSummaryPipeline
from chuanshu.server.handlers import ApiRouterContext
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager


class _FakeLLM:
    def __init__(self, root: pathlib.Path) -> None:
        self.root_dir = root
        self.active_model = "qwen4_35b"
        self.purposes: list[str] = []

    def is_live_online(self):
        return True

    @contextmanager
    def two_tap_atomic_session(self):
        yield

    def generate_text(self, messages, purpose="", target="", json_schema=None, fallback_fn=None, **kwargs):
        self.purposes.append(purpose)
        if purpose == "raw_title_grouping":
            payload = json.loads(messages[1]["content"])
            ids = [x["id"] for x in payload.get("files", [])]
            return json.dumps({"groups": [{"ids": ids, "reason": "同一书名家族"}] if len(ids) >= 2 else []}, ensure_ascii=False), {"duration_ms": 5}
        if purpose == "group_content_adjudication":
            payload = json.loads(messages[1]["content"])
            fids = [x["file_id"] for x in payload.get("files", [])]
            if not fids:
                return json.dumps({"files": [], "needs_review": True}, ensure_ascii=False), {"duration_ms": 5}
            return json.dumps(
                {
                    "canonical_file_id": fids[0],
                    "files": [{"file_id": fids[0], "role": "main", "keep": True, "reason": "主本"}] + [
                        {"file_id": fid, "role": "duplicate", "keep": True, "reason": "同书版本"} for fid in fids[1:]
                    ],
                    "merge_plan": {"primary_file_id": fids[0], "append_files": [], "exclude_files": []},
                    "misplaced_files": [],
                    "needs_review": False,
                },
                ensure_ascii=False,
            ), {"duration_ms": 5}
        if purpose == "intake_classify_batch":
            return json.dumps({"items": []}, ensure_ascii=False), {"duration_ms": 5}
        if purpose == "recap_tap1":
            return (
                "### 开局·夜雨来客\n张三推开木门，发现桌上放着一封没有署名的信，心中顿生疑窦 [§0]。"
                "屋内灯火摇曳，他反复端详信封上的字迹，却始终找不到寄信人的线索，只能先把疑惑压在心底。\n\n"
                "### 中盘·门外低语\n李四站在门外低声说明，这封信是昨夜有人悄悄送来的，来人没有留下姓名，也没有说明来意 [§1]。"
                "两人在廊下低声商议许久，把近来发生的大小事逐一对照，越说越觉得背后另有隐情。\n\n"
                "### 收束·天亮之前\n两人对视一眼，决定天亮前沿着来信留下的蛛丝马迹查清真相，以免错过最关键的时机 [§2]。"
                "夜色渐深，他们分头准备，约定在城门口会合，故事由此埋下新的伏笔。\n"
                "TITLE: 夜雨来信"
            ), {"duration_ms": 10, "kv_cache_hit": False}
        if purpose == "atoms_tap2":
            return json.dumps(
                {
                    "lore": [{"cat": "person", "name": "张三", "detail": "在信前起疑", "basis": "fact", "s": 0}],
                    "edges": [
                        {
                            "u": "张三",
                            "v": "李四",
                            "kind": "alliance",
                            "label": "同查真相",
                            "tension": 0.6,
                            "s": 1,
                            "tags": [{"dim": "social", "label": "同伴", "dir": "sym"}],
                        }
                    ],
                    "visuals": [{"person": "张三", "val": "青年，布衣", "s": 0}],
                },
                ensure_ascii=False,
            ), {"duration_ms": 8, "kv_cache_hit": True}
        if purpose == "book_summary_from_recaps":
            return "《夜雨来信》讲述张三与李四因一封无名信卷入迷局，两人在天亮前追查真相的悬疑故事。" * 2, {
                "route_model": "gemma12b"
            }
        if fallback_fn is not None:
            return fallback_fn(), {"duration_ms": 1}
        return "", {"duration_ms": 1}


class PipelineWiringTests(unittest.TestCase):
    def _make_env(self, td: str):
        root = pathlib.Path(td)
        db = Db(root / "chuanshu.db")
        blobs = BlobStore(db, root / "数据")
        llm = _FakeLLM(root)
        return root, db, blobs, llm

    def _intake_context(self, root, db, blobs, llm):
        context = object.__new__(ApiRouterContext)
        context.root_dir = root
        context.input_dir = root / "输入"
        context.input_dir.mkdir()
        context.db, context.blobs, context.llm = db, blobs, llm
        context.exts = ExtensionManager(db)
        context.scheduler = None
        context.events = Mock()
        context.assistant = Mock()
        context.assistant.dispatch_extension_routes.return_value = None
        context._scan_in_progress = threading.Lock()
        context._intake_write_lock = threading.Lock()
        return context

    def test_title_grouping_pagination_on_empty_library(self):
        with tempfile.TemporaryDirectory() as td:
            root, db, blobs, llm = self._make_env(td)
            try:
                context = self._intake_context(root, db, blobs, llm)
                for kind in ("multi", "single"):
                    with self.subTest(kind=kind):
                        result = context.dispatch_json(
                            "GET", "/api/v2/library/title-grouping/groups",
                            {"kind": [kind], "limit": ["24"]}, {},
                        )
                        self.assertIsNone(result["run"])
                        self.assertEqual(result["groups"], [])
                        self.assertEqual(result["total"], 0)
            finally:
                db.close()

    def test_deep_ingest_runs_flow_v2_grouping_and_registers_titles(self):
        with tempfile.TemporaryDirectory() as td:
            root, db, blobs, llm = self._make_env(td)
            try:
                context = self._intake_context(root, db, blobs, llm)
                para = "张三推开木门，发现桌上放着一封没有署名的信，心中顿生疑窦。李四站在门外低声说道，这封信是昨夜有人送来的。两人对视一眼，都明白这件事绝不简单，决定天亮前查清真相。"
                body = "第一章 夜雨来客\n" + "\n".join([para] * 20)
                files = [
                    ("《重生之玩物人生》.txt", body.encode("utf-8")),
                    ("《重生之玩物人生第二部》.txt", (body + "\n第二章 新局\n" + para).encode("utf-8")),
                ]
                res = context.intake_files(files)
                self.assertEqual([it["status"] for it in res["items"]], ["completed", "completed"])
                self.assertIn("raw_title_grouping", llm.purposes)
                tg = res.get("title_grouping") or {}
                self.assertGreaterEqual(int((tg.get("stats") or {}).get("files") or 0), 2)
                conn = db.read_conn()
                self.assertGreaterEqual(conn.execute("SELECT COUNT(*) AS c FROM title_registry").fetchone()["c"], 2)
                self.assertGreaterEqual(conn.execute("SELECT COUNT(*) AS c FROM work_groups").fetchone()["c"], 1)
                self.assertGreaterEqual(conn.execute("SELECT COUNT(*) AS c FROM work_group_files").fetchone()["c"], 2)
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM settings WHERE key='flow_v2_last_run'").fetchone()["c"], 1)
                self.assertGreaterEqual(
                    conn.execute("SELECT COUNT(*) AS c FROM works WHERE title_norm != ''").fetchone()["c"], 2
                )
            finally:
                db.close()

    def test_fast_scan_skips_online_model(self):
        with tempfile.TemporaryDirectory() as td:
            root, db, blobs, llm = self._make_env(td)
            try:
                context = self._intake_context(root, db, blobs, llm)
                body = "第一章 开局\n" + "\n".join(["张三推门而入，屋里安静得只剩钟声，他忽然听见门外有人低声呼唤自己的名字。"] * 30)
                (context.input_dir / "《夜雨来信》.txt").write_text(body, encoding="utf-8")
                (context.input_dir / "《晨风来信》.txt").write_text(body + "\n第二章 消息\n", encoding="utf-8")
                res = context.dispatch_json("POST", "/api/v2/intake/scan", {}, {"skip_llm_fast_mode": True})
                context.events.emit.assert_called_with("library.title_grouping_updated", {"action": "scan"})
                self.assertEqual([item["status"] for item in res["items"]], ["completed", "completed"])
                self.assertEqual(llm.purposes, [])
                self.assertGreaterEqual(db.read_conn().execute("SELECT COUNT(*) AS c FROM title_registry").fetchone()["c"], 1)
                conn = db.read_conn()
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM settings WHERE key='flow_v2_last_run'").fetchone()["c"], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM work_group_files").fetchone()["c"], 2)
            finally:
                db.close()

    def test_directory_batches_resume_and_reuse_the_first_cleaning(self):
        with tempfile.TemporaryDirectory() as td:
            root, db, blobs, llm = self._make_env(td)
            try:
                context = self._intake_context(root, db, blobs, llm)
                def story(name, start, end):
                    return "\n".join(
                        f"第{i}章 {name}{i}\n" + f"{name}走过长廊，仔细辨认房门上刻下的章序{i}。" * 15
                        for i in range(start, end + 1)
                    )
                for name, text in [
                    ("同一部书1-1.txt", story("林雨", 1, 1)),
                    ("同一部书2-2.txt", story("林雨", 2, 2)),
                    ("另一部书.txt", "第一章 出航\n" + "火箭飞越海岸，飞行员向控制中心报告航线坐标。" * 30),
                ]:
                    (context.input_dir / name).write_text(text, encoding="utf-8")
                with patch.object(context, "intake_files", wraps=context.intake_files) as intake, patch.object(
                    incremental_ingest, "write_manifest_files", wraps=incremental_ingest.write_manifest_files
                ) as writes, patch("chuanshu.pipelines.flow_v2_pipeline._clean_and_write_step2") as second_pass:
                    first = context._scan_input_dir(use_llm=False, byte_limit=4096, file_limit=2)
                    batches = [[name for name, _ in call.args[0]] for call in intake.call_args_list]
                    self.assertIn(["同一部书1-1.txt", "同一部书2-2.txt"], batches)
                    self.assertEqual(writes.call_count, 3)
                    second_pass.assert_not_called()
                self.assertEqual(first["batch_count"], 2)
                self.assertFalse(first["errors"])
                self.assertLessEqual(first["largest_batch_bytes"], 4096)
                conn = db.read_conn()
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM raw_files").fetchone()[0], 3)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM works WHERE deleted_at IS NULL AND is_hidden = 0").fetchone()[0], 2)
                again = context._scan_input_dir(use_llm=False, byte_limit=4096, file_limit=2)
                self.assertEqual(len(again["skipped_files"]), 3)
                self.assertFalse(again["items"])
            finally:
                db.close()

    def test_scanning_again_after_interruption_keeps_the_completed_batch(self):
        with tempfile.TemporaryDirectory() as td:
            root, db, blobs, llm = self._make_env(td)
            try:
                context = self._intake_context(root, db, blobs, llm)
                for title, text in (("雨巷旧事", "一枚旧信封在雨中的青石路上漂过。"), ("火星航行", "舰队穿过小行星带，抵达前哨基地。")):
                    (context.input_dir / f"{title}.txt").write_text("第一章 开始\n" + text * 30, encoding="utf-8")
                process = context.intake_files
                def interrupted(files, **kwargs):
                    if db.read_conn().execute("SELECT 1 FROM raw_files").fetchone():
                        raise RuntimeError("模拟进程中途退出")
                    return process(files, **kwargs)
                with patch.object(context, "intake_files", side_effect=interrupted):
                    with self.assertRaisesRegex(RuntimeError, "模拟进程中途退出"):
                        context._scan_input_dir(use_llm=False, file_limit=1)
                result = context._scan_input_dir(use_llm=False, file_limit=1)
                self.assertEqual(len(result["items"]), 1)
                self.assertEqual(len(result["skipped_files"]), 1)
                self.assertEqual(db.read_conn().execute("SELECT COUNT(*) FROM raw_files").fetchone()[0], 2)
            finally:
                db.close()

    def test_confirmed_catalog_rules_apply_on_import_and_respect_human_edits(self):
        from chuanshu.pipelines.prerecap_prepare import prepare_prerecap_metadata
        from chuanshu.storage.oplog import write_with_snapshot

        with tempfile.TemporaryDirectory() as td:
            root, db, blobs, llm = self._make_env(td)
            try:
                context = self._intake_context(root, db, blobs, llm)
                context.dispatch_json("PUT", "/api/v2/settings", {}, {"catalog_rules": {
                    "author_aliases": {"旧笔名": "正式署名"}, "title_tags": {"夜雨来信": ["指定题材"]},
                }})
                raw = ("第一章 开局\n" + "走廊里的人影在等待另一位读者。" * 30).encode()
                result = context.intake_files([("夜雨来信 作者：旧笔名.txt", raw)], use_llm=False)
                wid = result["items"][0]["work_id"]
                conn = db.read_conn()
                self.assertEqual(conn.execute("SELECT author FROM works WHERE work_id=?", (wid,)).fetchone()[0], "正式署名")
                tags = context.exts.get_effective_values("work", wid, "work.tags")
                self.assertIn("指定题材", tags[0]["payload"])
                with db.write() as writer:
                    write_with_snapshot(writer, "user", "patch_work", "人工确认作者", [
                        {"table": "works", "op": "update", "pk": {"work_id": wid}, "values": {"author": "旧笔名"}},
                    ])
                prepare_prerecap_metadata(db, blobs, context.exts, root_dir=root, work_ids=[wid])
                self.assertEqual(conn.execute("SELECT author FROM works WHERE work_id=?", (wid,)).fetchone()[0], "旧笔名")
            finally:
                db.close()

    def test_recap_stage_persists_evidence_card_and_links_chunks(self):
        with tempfile.TemporaryDirectory() as td:
            root, db, blobs, llm = self._make_env(td)
            try:
                text = "\n".join(
                    [
                        "第一章 夜雨来客",
                        "张三推开木门，发现桌上放着一封没有署名的信。",
                        "李四站在门外低声说道，这封信是昨夜有人送来的。",
                        "两人对视一眼，决定天亮前查清真相。",
                    ]
                )
                sha = blobs.put_bytes(text, "text/plain", "txt")
                lines = text.split("\n")
                with db.write() as conn:
                    conn.execute("INSERT INTO series(series_id, name) VALUES ('s1', '测试书系')")
                    conn.execute("INSERT INTO works(work_id, series_id, title) VALUES ('w1', 's1', '夜雨来信')")
                    conn.execute(
                        """INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, clean_sha256, char_count, line_count)
                           VALUES ('e1', 'w1', 'test.txt', ?, ?, ?, ?)""",
                        (sha, sha, len(text), len(lines)),
                    )
                    conn.execute("UPDATE works SET active_edition_id = 'e1' WHERE work_id = 'w1'")
                    conn.execute(
                        """INSERT INTO chunks(chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest)
                           VALUES ('c1', 'e1', 0, 0, ?, ?, 'digest-evidence-1')""",
                        (len(lines) - 1, len(text)),
                    )
                pipe = TwoTapRecapPipeline(db, blobs, ExtensionManager(db), llm)
                res = pipe.run_chunk_two_tap("c1")
                card_id = res.get("evidence_card_id")
                self.assertTrue(card_id and card_id.startswith("card_"))
                conn = db.read_conn()
                card = conn.execute("SELECT * FROM evidence_cards WHERE card_id = ?", (card_id,)).fetchone()
                self.assertIsNotNone(card)
                self.assertEqual(card["status"], "validated")
                self.assertEqual(card["chunk_idx"], 0)
                chunk = conn.execute("SELECT * FROM chunks WHERE chunk_id = 'c1'").fetchone()
                self.assertEqual(chunk["evidence_card_id"], card_id)
                self.assertIn("v2", str(chunk["recap_version"]))
                atoms = conn.execute("SELECT * FROM chunk_atoms WHERE edition_id = 'e1' AND chunk_idx = 0").fetchall()
                self.assertGreaterEqual(len(atoms), 2)
                self.assertTrue(all(a["card_id"] == card_id for a in atoms))
            finally:
                db.close()

    def test_work_summary_written_from_recaps_and_cached(self):
        with tempfile.TemporaryDirectory() as td:
            root, db, blobs, llm = self._make_env(td)
            try:
                sha = blobs.put_bytes("第一章 夜雨来客\n张三与李四对话。", "text/plain", "txt")
                with db.write() as conn:
                    conn.execute("INSERT INTO series(series_id, name) VALUES ('s1', '测试书系')")
                    conn.execute("INSERT INTO works(work_id, series_id, title, author) VALUES ('w1', 's1', '夜雨来信', '某')")
                    conn.execute(
                        """INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, clean_sha256, char_count, line_count)
                           VALUES ('e1', 'w1', 't.txt', ?, ?, 100, 3)""",
                        (sha, sha),
                    )
                    conn.execute("UPDATE works SET active_edition_id = 'e1' WHERE work_id = 'w1'")
                    conn.execute(
                        """INSERT INTO chunks(chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest,
                                              recap_title, recap_markdown, recap_state)
                           VALUES ('c1', 'e1', 0, 0, 2, 100, 'd1', '夜雨来客', '张三与李四因无名信展开调查。', 'approved')"""
                    )
                pipe = WorkSummaryPipeline(db, llm, root)
                first = pipe.generate_book_summary("w1", "e1")
                self.assertTrue(first.get("summary_id"))
                self.assertFalse(first.get("cached"))
                self.assertIn("book_summary_from_recaps", llm.purposes)
                row = db.read_conn().execute("SELECT * FROM work_summaries WHERE work_id = 'w1'").fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["summary_type"], "book_intro")
                self.assertEqual(row["status"], "ready")
                second = pipe.generate_book_summary("w1", "e1")
                self.assertTrue(second.get("cached"))
                self.assertEqual(llm.purposes.count("book_summary_from_recaps"), 1)
            finally:
                db.close()

    def test_flow_v2_confirm_and_split(self):
        with tempfile.TemporaryDirectory() as td:
            root, db, blobs, llm = self._make_env(td)
            try:
                def book(prefix: str) -> str:
                    return "\n\n".join(
                        f"第{i}章 线索{i}\n{prefix}第{i}章正文：张三在旧城追查线索，与李四核对账册，发现背后另有隐情。" * 3
                        for i in range(1, 9)
                    )

                res = run_library_flow_v2(
                    db,
                    llm=llm,
                    root_dir=root,
                    files=[
                        {"filename": "《重生之玩物人生》.txt", "text": book("甲")},
                        {"filename": "《重生之玩物人生第二部》.txt", "text": book("乙")},
                    ],
                    use_llm=True,
                )
                self.assertEqual(res["stats"]["titles"], 2)
                conn = db.read_conn()
                groups = conn.execute("SELECT * FROM work_groups").fetchall()
                self.assertEqual(len(groups), 1)
                gid = groups[0]["group_id"]
                files = conn.execute("SELECT * FROM work_group_files WHERE group_id = ?", (gid,)).fetchall()
                self.assertEqual(len(files), 2)

                # 需要复核的组可人工确认
                with db.write() as wc:
                    wc.execute("UPDATE work_groups SET status = 'needs_review', needs_review = 1 WHERE group_id = ?", (gid,))
                confirmed = confirm_flow_v2_group(db, gid, reason="test confirm")
                self.assertEqual(confirmed["status"], "confirmed")
                self.assertEqual(db.read_conn().execute("SELECT status FROM work_groups WHERE group_id = ?", (gid,)).fetchone()["status"], "confirmed")

                # 拆分：拆出一个成员为新组，原组保留其余成员；全拆应被拒绝
                split = split_flow_v2_group(db, gid, [files[0]["file_id"]], reason="test split")
                self.assertEqual(split["new_group"]["status"], "confirmed")
                self.assertEqual(len(split["moved_title_ids"]), 1)
                self.assertGreater(split["parent"]["size"], 0)
                self.assertNotEqual(split["new_group"]["coarse_group_id"], gid)
                self.assertEqual(db.read_conn().execute("SELECT COUNT(*) AS c FROM work_groups").fetchone()["c"], 2)
                with self.assertRaises(ValueError):
                    split_flow_v2_group(db, split["new_group"]["coarse_group_id"], [files[0]["file_id"]])
            finally:
                db.close()

    def test_dossier_syncs_universe_and_shared_character_master(self):
        with tempfile.TemporaryDirectory() as td:
            root, db, blobs, llm = self._make_env(td)
            try:
                with db.write() as conn:
                    conn.execute("INSERT INTO series(series_id, name, main_work_id) VALUES ('s1', '测试书系', 'w1')")
                    conn.execute("INSERT INTO works(work_id, series_id, title) VALUES ('w1', 's1', '正传')")
                    conn.execute("INSERT INTO works(work_id, series_id, title) VALUES ('w2', 's1', '同人')")
                    conn.execute(
                        "INSERT INTO entities(entity_id, series_id, work_id, continuity_lane, entity_type, name, role_tier, first_chunk_idx) VALUES ('ent1','s1','w1','canonical','character','张三','protagonist',0)"
                    )
                    conn.execute(
                        "INSERT INTO entities(entity_id, series_id, work_id, continuity_lane, entity_type, name, role_tier, first_chunk_idx) VALUES ('ent2','s1','w2','parallel','character','张三','supporting',0)"
                    )
                pipe = DossierArtPipeline(db, ExtensionManager(db))
                self.assertEqual(pipe._sync_character_masters("w1"), 1)
                self.assertEqual(pipe._sync_character_masters("w2"), 1)
                conn = db.read_conn()
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM universes WHERE series_id = 's1'").fetchone()["c"], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM character_masters").fetchone()["c"], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM work_characters").fetchone()["c"], 2)
                ent1 = conn.execute("SELECT master_id, scope FROM entities WHERE entity_id = 'ent1'").fetchone()
                ent2 = conn.execute("SELECT master_id, scope FROM entities WHERE entity_id = 'ent2'").fetchone()
                self.assertTrue(ent1["master_id"])
                self.assertEqual(ent1["master_id"], ent2["master_id"])
                self.assertEqual(ent1["scope"], "work")
            finally:
                db.close()

    def test_fanwork_cannot_rewrite_canonical_master_or_add_global_oc(self):
        with tempfile.TemporaryDirectory() as td:
            root, db, blobs, llm = self._make_env(td)
            try:
                with db.write() as conn:
                    conn.execute("INSERT INTO series(series_id, name, main_work_id) VALUES ('s1', '测试书系', 'w1')")
                    conn.execute("INSERT INTO works(work_id, series_id, title, active_edition_id) VALUES ('w1', 's1', '正传', 'e1')")
                    conn.execute("INSERT INTO works(work_id, series_id, title, work_kind) VALUES ('w2', 's1', '同人', 'fanwork')")
                    conn.execute("INSERT INTO universes(universe_id, name, canonical_work_id, canonical_edition_id, series_id, status, locked) VALUES ('u1','测试宇宙','w1','e1','s1','canonical',1)")
                    conn.execute("UPDATE works SET universe_id='u1'")
                    conn.execute("INSERT INTO work_universes(work_id, universe_id, role) VALUES ('w1','u1','primary'), ('w2','u1','primary')")
                    conn.execute("INSERT INTO entities(entity_id, series_id, work_id, continuity_lane, entity_type, name, role_tier, first_chunk_idx, brief) VALUES ('ent1','s1','w1','canonical','character','张三','protagonist',0,'原著基准人设')")
                    conn.execute("INSERT INTO entities(entity_id, series_id, work_id, continuity_lane, entity_type, name, role_tier, first_chunk_idx, brief) VALUES ('ent2','s1','w2','parallel','character','张三','supporting',0,'同人黑化身份')")
                    conn.execute("INSERT INTO entities(entity_id, series_id, work_id, continuity_lane, entity_type, name, role_tier, first_chunk_idx, brief) VALUES ('ent3','s1','w2','parallel','character','原创配角','supporting',0,'同人原创角色')")
                pipe = DossierArtPipeline(db, ExtensionManager(db))
                pipe._sync_character_masters("w1")
                pipe._sync_character_masters("w2")
                conn = db.read_conn()
                self.assertEqual(conn.execute("SELECT COUNT(*) c FROM character_masters").fetchone()["c"], 1)
                master = conn.execute("SELECT * FROM character_masters").fetchone()
                self.assertEqual(master["base_profile"], "原著基准人设")
                self.assertEqual(master["source_work_id"], "w1")
                linked = conn.execute("SELECT master_id FROM work_characters WHERE work_id='w2' AND local_name='张三'").fetchone()
                self.assertEqual(linked["master_id"], master["master_id"])
                local = conn.execute("SELECT master_id FROM work_characters WHERE work_id='w2' AND local_name='原创配角'").fetchone()
                self.assertIsNone(local["master_id"])
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
