"""四步流程 v2 第四步：完整性算法 + 总编排 + 干净落库测试."""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from chuanshu.pipelines.content_completeness import merge_most_complete
from chuanshu.pipelines.flow_v2_pipeline import (
    apply_flow_v2_to_library,
    ingest_files_with_flow_v2,
    run_flow_v2,
)
from chuanshu.pipelines.prerecap_gate import check_prerecap_readiness
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager
from chuanshu.tasks.scheduler import ApprovalRequiredError, TaskScheduler


def _cleaned(name: str, chapters: list[tuple[str, list[str]]]) -> dict:
    lines: list[str] = []
    blocks: list[dict] = []
    for title, paras in chapters:
        start = len(lines) + 1
        lines.append(title)
        lines.extend(paras)
        end = len(lines)
        body = "\n".join(paras)
        blocks.append(
            {
                "block_id": f"ub_{len(blocks) + 1:04d}",
                "chapter_title": title,
                "line_start": start,
                "line_end": end,
                "chars": len(body.replace(" ", "")),
                "preview": body[:80],
            }
        )
    text = "\n".join(lines)
    return {
        "cleaned_text": text,
        "stats": {"cleaned_chars": len(text)},
        "manifest": {
            "source_name": name,
            "unique_blocks": blocks,
            "removed_blocks": [],
            "stats": {"cleaned_chars": len(text)},
        },
    }


def _book_text(prefix: str, chapter_count: int = 8, extra: str = "") -> str:
    chapters = []
    for i in range(1, chapter_count + 1):
        body = f"{prefix}第{i}章正文：林青在旧城追查第{i}条线索，与苏婉核对账册，发现幕后之人留下新的记号。" * 3
        if extra and i == 1:
            body += extra
        chapters.append(f"第{i}章 线索{i}\n{body}")
    return "\n\n".join(chapters)


class CompletenessTests(unittest.TestCase):
    def test_picks_most_complete_superset(self) -> None:
        short = _cleaned("短版.txt", [("第1章 开端", ["甲段内容。", "乙段内容。"]), ("第2章 后续", ["丙段内容。"])])
        full = _cleaned(
            "全本.txt",
            [
                ("第1章 开端", ["甲段内容。", "乙段内容。"]),
                ("第2章 后续", ["丙段内容。", "丁段补全内容。"]),
                ("第3章 终章", ["戊段独有内容。"]),
            ],
        )
        res = merge_most_complete([short, full], file_roles={"f1": "main", "f2": "duplicate"}, file_ids=["f1", "f2"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["base_file_id"], "f2")
        merged_text = res["merged_text"]
        for needle in ("甲段内容", "乙段内容", "丙段内容", "丁段补全内容", "戊段独有内容"):
            self.assertIn(needle, merged_text)
        self.assertEqual(res["stats"]["merged_chapters"], 3)
        cov = {x["file_id"]: x["coverage_of_most_complete"] for x in res["coverage"]}
        self.assertEqual(cov["f2"], 1.0)
        self.assertLess(cov["f1"], 1.0)

    def test_merges_complementary_versions_paragraph_union(self) -> None:
        a = _cleaned("A.txt", [("第1章 开端", ["共同段落。", "A独有段落。"]), ("第2章 后续", ["共同后续。"])])
        b = _cleaned("B.txt", [("第1章 开端", ["共同段落。", "B独有段落。"]), ("第3章 终章", ["B线终章。"])])
        res = merge_most_complete([a, b], file_roles={"fa": "main", "fb": "duplicate"}, file_ids=["fa", "fb"])
        self.assertTrue(res["ok"])
        merged = res["merged_text"]
        for needle in ("共同段落", "A独有段落", "B独有段落", "共同后续", "B线终章"):
            self.assertIn(needle, merged)
        self.assertEqual(res["stats"]["merged_chapters"], 3)
        # 共同段落只保留一次
        self.assertEqual(merged.count("共同段落"), 1)

    def test_extras_fanworks_and_misplaced_are_not_merged(self) -> None:
        main = _cleaned("正文.txt", [("第1章 开端", ["正文专属内容。"])])
        extra = _cleaned("番外.txt", [("第1章 番外", ["番外专属内容。"])])
        fan = _cleaned("同人.txt", [("第1章 同人", ["同人专属内容。"])])
        res = merge_most_complete(
            [main, extra, fan],
            file_roles={"f1": "main", "f2": "extra", "f3": "fanwork"},
            file_ids=["f1", "f2", "f3"],
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["included_files"], ["f1"])
        self.assertEqual(sorted(x["file_id"] for x in res["excluded_files"]), ["f2", "f3"])
        self.assertIn("正文专属内容", res["merged_text"])
        self.assertNotIn("番外专属内容", res["merged_text"])
        self.assertNotIn("同人专属内容", res["merged_text"])
        # 只有番外/同人可合并版本时不得硬合
        only_extra = merge_most_complete([extra], file_roles={"f2": "extra"}, file_ids=["f2"])
        self.assertFalse(only_extra["ok"])
        self.assertEqual(only_extra["error"], "no_mergeable_versions")

    def test_chapter_number_normalization_prevents_duplicate_chapters(self) -> None:
        a = _cleaned("中文编号.txt", [("第一章 陨落", ["共同正文。"]), ("第二章 重生", ["后续正文。"])])
        b = _cleaned(
            "数字编号.txt",
            [("第1章：陨落", ["共同正文。"]), ("002. 重生", ["后续正文。", "补全段落。"])],
        )
        res = merge_most_complete([a, b], file_roles={"a": "main", "b": "superset"}, file_ids=["a", "b"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["stats"]["merged_chapters"], 2)
        self.assertEqual(res["merged_text"].count("共同正文"), 1)
        self.assertLess(res["merged_text"].index("共同正文"), res["merged_text"].index("后续正文"))

    def test_later_half_as_base_does_not_move_front_chapters_to_tail(self) -> None:
        front = _cleaned(
            "1-3.txt",
            [("第1章 开端", ["第一章正文。"]), ("第2章 发展", ["第二章正文。"]), ("第3章 转折", ["第三章前文。"])],
        )
        later = _cleaned(
            "3-5.txt",
            [
                ("第3章 转折", ["第三章后文更长，用于让后半部成为字数更多的底本。"] * 3),
                ("第4章 高潮", ["第四章正文。"]),
                ("第5章 收束", ["第五章正文。"]),
            ],
        )
        res = merge_most_complete([front, later], file_roles={"front": "segment", "later": "segment"}, file_ids=["front", "later"])
        text = res["merged_text"]
        positions = [text.index(f"第{n}章") for n in range(1, 6)]
        self.assertEqual(positions, sorted(positions))

    def test_chapter_insert_keeps_sequence_and_deduplicates_near_variant(self) -> None:
        common_a = "张三在雨夜推开藏书楼的大门，先检查了门槛上的泥印，再把湿透的外衣挂在木架旁边。"
        old_b = "李四提着灯走到长桌尽头，发现账本第三页被人撕走，只留下半截细绳。"
        new_b = "李四提着灯走到长桌尽头，发现账本第三页被人撕走了，只留下半截细绳。"
        common_d = "两人决定在天亮之前沿河道追上送信的驿卒。"
        inserted = "王五从窗外递来一张湿透的地图，上面标出了废弃渡口的位置，必须先收好再出发。"
        a = _cleaned("底本.txt", [("第1章 雨夜", [common_a, old_b, common_d])])
        b = _cleaned("加料.txt", [("第1章 雨夜", [common_a, new_b, inserted, common_d])])
        res = merge_most_complete([a, b], file_roles={"a": "main", "b": "superset"}, file_ids=["a", "b"])
        text = res["merged_text"]
        self.assertEqual(res["stats"]["merged_chapters"], 1)
        self.assertEqual(text.count("半截细绳"), 1)
        self.assertEqual(text.count("湿透的地图"), 1)
        self.assertLess(text.index("账本第三页"), text.index("湿透的地图"))
        self.assertLess(text.index("湿透的地图"), text.index("天亮之前"))


class _FlowFakeLLM:
    def __init__(self, *, adjudicate_builder, authors_by_name=None):
        self.adjudicate_builder = adjudicate_builder
        self.authors_by_name = dict(authors_by_name or {})
        self.calls: list[str] = []

    def generate_text(self, messages, **kwargs):
        purpose = kwargs.get("purpose")
        self.calls.append(purpose)
        payload = json.loads(messages[1]["content"])
        if purpose == "raw_title_grouping":
            ids = [x["id"] for x in payload["files"]]
            # 前三本同名家族归一组，第四本独立
            data = {"groups": [{"ids": ids[:3], "reason": "同一书名家族"}]}
            if self.authors_by_name:
                data["authors"] = {
                    x["id"]: self.authors_by_name[x["filename"]]
                    for x in payload["files"]
                    if x["filename"] in self.authors_by_name
                }
            return json.dumps(data, ensure_ascii=False), {}
        if purpose == "group_content_adjudication":
            return self.adjudicate_builder(payload), {}
        raise AssertionError(f"unexpected purpose {purpose}")


class FlowV2PipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)
        self.db = Db(self.root / "flow.db")
        self.files = [
            {"filename": "www.xx.com@主本1-1180.txt", "text": _book_text("主本", 8)},
            {"filename": "主本精校版.txt", "text": _book_text("主本", 7)},
            {"filename": "主本番外.txt", "text": _book_text("番外", 8, extra="番外专属段落内容。")},
            {"filename": "完全不同的书.txt", "text": _book_text("另一本", 8)},
        ]

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _builder(self, payload: dict) -> str:
        files = payload["files"]
        by_name = {f["source_name"]: f["file_id"] for f in files}
        f1 = by_name["www.xx.com@主本1-1180.txt"]
        f2 = by_name["主本精校版.txt"]
        f3 = by_name["主本番外.txt"]
        return json.dumps(
            {
                "canonical_file_id": f1,
                "files": [
                    {"file_id": f1, "role": "main", "keep": True, "reason": "主线完整"},
                    {"file_id": f2, "role": "duplicate", "keep": True, "reason": "少一章的同书版本"},
                    {"file_id": f3, "role": "extra", "keep": True, "reason": "番外"},
                ],
                "merge_plan": {
                    "primary_file_id": f1,
                    "append_files": [{"file_id": f2, "position": "after_main", "as": "duplicate", "reason": "同书版本"}],
                    "exclude_files": [f3],
                },
                "misplaced_files": [],
                "needs_review": False,
            },
            ensure_ascii=False,
        )

    def test_full_four_step_pipeline_and_clean_db(self) -> None:
        out1 = self.root / "out1"
        llm = _FlowFakeLLM(adjudicate_builder=self._builder)
        res = run_flow_v2(self.files, llm, output_dir=out1, db=self.db, root_dir=self.root)
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["stats"]["groups"], 2)  # 三本家族组 + 一本独立书
        self.assertEqual(res["stats"]["needs_review_groups"], 0)
        group = next(g for g in res["groups"] if g["stats"]["files"] == 3)
        self.assertEqual(group["status"], "confirmed")
        self.assertFalse(group["needs_review"])
        roles = {f["source_name"]: f["role"] for f in group["files"]}
        self.assertEqual(roles["www.xx.com@主本1-1180.txt"], "main")
        self.assertEqual(roles["主本精校版.txt"], "duplicate")
        self.assertEqual(roles["主本番外.txt"], "extra")
        # 最完整本落盘，含主本全文，不含番外内容
        merged_path = pathlib.Path(group["merged_summary"]["merged_clean_path"])
        self.assertTrue(merged_path.exists())
        merged_text = merged_path.read_text(encoding="utf-8")
        self.assertIn("主本第8章正文", merged_text)
        self.assertNotIn("番外专属段落内容", merged_text)
        self.assertTrue(pathlib.Path(group["merged_summary"]["merged_manifest_path"]).exists())
        # 原始书名不改
        self.assertIn("www.xx.com@主本1-1180.txt", roles)
        # 每本 manifest/clean 文件落盘
        for f in group["files"]:
            self.assertTrue(pathlib.Path(f["manifest_path"]).exists())
            self.assertTrue(pathlib.Path(f["clean_path"]).exists())

        # 干净数据库：持久化到 work_groups / work_group_files 与 settings，不把大数组/正文塞进库
        conn = self.db.read_conn()
        last_run = conn.execute("SELECT value_json FROM settings WHERE key = 'flow_v2_last_run'").fetchone()
        self.assertIsNotNone(last_run)
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM work_groups").fetchone()["c"], 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM work_group_files").fetchone()["c"], 4)
        summary = conn.execute("SELECT summary_json FROM work_groups WHERE group_id = ?", (group["group_id"],)).fetchone()["summary_json"]
        self.assertNotIn("番外专属段落内容", summary)
        self.assertNotIn("cleaned_text", summary)
        self.assertLess(len(summary), 3000)
        # 组内文件记录角色正确
        rows = conn.execute(
            "SELECT source_name, role, merged FROM work_group_files WHERE group_id = ?", (group["group_id"],)
        ).fetchall()
        mapping = {r["source_name"]: (r["role"], r["merged"]) for r in rows}
        self.assertEqual(mapping["主本番外.txt"], ("extra", 0))
        self.assertEqual(mapping["www.xx.com@主本1-1180.txt"], ("main", 1))

        # 再跑一次同一编组幂等更新，不堆积重复行
        res2 = run_flow_v2(self.files, llm, output_dir=self.root / "out2", db=self.db, root_dir=self.root)
        self.assertEqual(res2["stats"]["groups"], 2)
        conn = self.db.read_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM work_groups").fetchone()["c"], 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM work_group_files").fetchone()["c"], 4)

    def test_step2_parallel_matches_serial(self) -> None:
        llm = _FlowFakeLLM(adjudicate_builder=self._builder)
        serial = run_flow_v2(
            self.files, llm, output_dir=self.root / "serial", db=self.db, root_dir=self.root, clean_workers=1
        )
        parallel = run_flow_v2(
            self.files, llm, output_dir=self.root / "parallel", db=self.db, root_dir=self.root, clean_workers=3
        )
        self.assertEqual(serial["stats"], parallel["stats"])
        gs = next(g for g in serial["groups"] if g["stats"]["files"] == 3)
        gp = next(g for g in parallel["groups"] if g["stats"]["files"] == 3)
        self.assertEqual(
            pathlib.Path(gs["merged_summary"]["merged_clean_path"]).read_text(encoding="utf-8"),
            pathlib.Path(gp["merged_summary"]["merged_clean_path"]).read_text(encoding="utf-8"),
        )
        for f in gp["files"]:
            self.assertTrue(pathlib.Path(f["manifest_path"]).exists())
            self.assertTrue(pathlib.Path(f["clean_path"]).exists())

    def test_same_filename_with_different_source_keeps_both_group_records(self) -> None:
        first = self.files[0]
        second = {**first, "text": first["text"] + "\n这份原稿有别的结尾。"}
        output_dir = self.root / "same_name"
        one = run_flow_v2([first], None, output_dir=output_dir, db=self.db)["groups"][0]
        two = run_flow_v2([second], None, output_dir=output_dir, db=self.db)["groups"][0]
        rows = self.db.read_conn().execute("SELECT group_id, sha256, clean_path FROM work_group_files").fetchall()
        self.assertEqual({row["group_id"] for row in rows}, {one["group_id"], two["group_id"]})
        self.assertEqual(len({row["sha256"] for row in rows}), 2)
        self.assertEqual(len({row["clean_path"] for row in rows}), 2)

    def test_apply_writes_merged_to_library_and_enqueues_recap(self) -> None:
        out = self.root / "out_apply"
        llm = _FlowFakeLLM(adjudicate_builder=self._builder)
        res = run_flow_v2(self.files, llm, output_dir=out, db=self.db, root_dir=self.root)
        group = next(g for g in res["groups"] if g["stats"]["files"] == 3)
        blobs = BlobStore(self.db, self.root / "数据")
        source_editions: dict[str, tuple[str, str]] = {}
        with self.db.write() as conn:
            for idx, f in enumerate(self.files):
                sid = f"ser_{idx}"
                wid = f"work_{idx}"
                eid = f"ed_{idx}"
                sha = blobs.put_bytes(f["text"].encode("utf-8"), "text/plain", "txt")
                conn.execute("INSERT INTO series(series_id, name, main_work_id) VALUES (?,?,?)", (sid, f"书系{idx}", wid))
                conn.execute("INSERT INTO works(work_id, series_id, title, active_edition_id) VALUES (?,?,?,?)", (wid, sid, f["filename"], eid))
                conn.execute(
                    """INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, clean_sha256, char_count, line_count)
                       VALUES (?,?,?,?,?,?,?)""",
                    (eid, wid, f["filename"], sha, sha, len(f["text"]), f["text"].count("\n") + 1),
                )
                conn.execute(
                    """INSERT INTO chunks(chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest, recap_state)
                       VALUES (?,?,?,?,?,?,?,'pending')""",
                    (f"old_ck_{idx}", eid, 0, 0, 1, 10, "d"),
                )
                source_editions[f["filename"]] = (wid, eid)
            # 另一本书恰好使用同样的文件名，但原稿内容不同。
            wrong_sha = blobs.put_bytes("这是另一部小说的正文。")
            conn.execute("INSERT INTO works(work_id, series_id, title) VALUES ('same_name', 'ser_0', '无关作品')")
            conn.execute(
                """INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, clean_sha256)
                   VALUES ('same_name_ed', 'same_name', 'www.xx.com@主本1-1180.txt', ?, ?)""",
                (wrong_sha, wrong_sha),
            )
            conn.execute("UPDATE works SET active_edition_id = 'same_name_ed' WHERE work_id = 'same_name'")

        class _FakeScheduler:
            def __init__(self) -> None:
                self.calls: list[dict] = []
                self.series_calls: list[list[str]] = []

            def enqueue_task(self, work_id, stage_key, **kw):
                self.calls.append({"work_id": work_id, "stage_key": stage_key, **kw})
                return {"task_id": f"task_recap_{len(self.calls)}", "deduplicated": False}

            def register_series_for_maintenance(self, series_ids, **kw):
                self.series_calls.append(list(series_ids))
                return {"registered": list(series_ids), "active_series_id": series_ids[0] if series_ids else "", "pending_series_ids": list(series_ids[1:])}

        sched = _FakeScheduler()
        applied = apply_flow_v2_to_library(self.db, blobs, res, scheduler=sched)
        self.assertEqual(len(applied), 1)
        info = applied[0]
        base_wid, base_eid = source_editions["www.xx.com@主本1-1180.txt"]
        dup_wid, dup_eid = source_editions["主本精校版.txt"]
        extra_wid, extra_eid = source_editions["主本番外.txt"]
        self.assertEqual(info["work_id"], base_wid)
        self.assertEqual(info["edition_id"], base_eid)
        other = self.db.read_conn().execute(
            "SELECT work_id, clean_sha256 FROM editions WHERE edition_id = 'same_name_ed'",
        ).fetchone()
        self.assertEqual(tuple(other), ("same_name", wrong_sha))
        self.assertGreater(info["chunk_count"], 0)
        self.assertEqual(info["absorbed_edition_ids"], [dup_eid])
        self.assertEqual(info["absorbed_work_ids"], [dup_wid])
        conn = self.db.read_conn()
        base_ed = conn.execute("SELECT * FROM editions WHERE edition_id = ?", (base_eid,)).fetchone()
        merged_text = pathlib.Path(group["merged_summary"]["merged_clean_path"]).read_text(encoding="utf-8")
        self.assertEqual(int(base_ed["char_count"]), len(merged_text))
        self.assertEqual(blobs.read_text(base_ed["clean_sha256"]), merged_text)
        self.assertGreater(conn.execute("SELECT COUNT(*) c FROM chunks WHERE edition_id = ? AND recap_state = 'pending'", (base_eid,)).fetchone()["c"], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM chunks WHERE chunk_id = ?", ("old_ck_0",)).fetchone()["c"], 0)
        # 同书版本被吸收到主本作品下；原作品软删除隐藏
        dup_ed = conn.execute("SELECT * FROM editions WHERE edition_id = ?", (dup_eid,)).fetchone()
        self.assertEqual(dup_ed["work_id"], base_wid)
        self.assertEqual(dup_ed["edition_role"], "duplicate")
        self.assertEqual(dup_ed["absorbed_into_id"], base_eid)
        dup_work = conn.execute("SELECT * FROM works WHERE work_id = ?", (dup_wid,)).fetchone()
        self.assertIsNotNone(dup_work["deleted_at"])
        self.assertEqual(int(dup_work["is_hidden"]), 1)
        # 番外保持独立作品，不动
        extra_work = conn.execute("SELECT * FROM works WHERE work_id = ?", (extra_wid,)).fetchone()
        self.assertIsNone(extra_work["deleted_at"])
        extra_ed = conn.execute("SELECT * FROM editions WHERE edition_id = ?", (extra_eid,)).fetchone()
        self.assertEqual(extra_ed["edition_role"] or "spine", "spine")
        # 应用合并结果后注册整个书系，不绕过系列队列直接排主本 recap
        self.assertEqual(sched.calls, [])
        self.assertEqual(len(sched.series_calls), 1)
        self.assertEqual(sched.series_calls[0], [info["series_id"]])
        self.assertTrue(info["series_queued"])

    def test_ingest_entry_runs_four_steps_before_creating_works(self) -> None:
        llm = _FlowFakeLLM(
            adjudicate_builder=self._builder,
            authors_by_name={"www.xx.com@主本1-1180.txt": "测试作者"},
        )
        blobs = BlobStore(self.db, self.root / "数据")

        class _FakeScheduler:
            def __init__(self) -> None:
                self.calls: list[dict] = []
                self.series_calls: list[list[str]] = []

            def enqueue_task(self, work_id, stage_key, **kw):
                self.calls.append({"work_id": work_id, "stage_key": stage_key, **kw})
                return {"task_id": "task_recap_1", "deduplicated": False}

            def register_series_for_maintenance(self, series_ids, **kw):
                self.series_calls.append(list(series_ids))
                return {"registered": list(series_ids), "active_series_id": series_ids[0] if series_ids else "", "pending_series_ids": list(series_ids[1:])}

        sched = _FakeScheduler()
        raw_files = [(f["filename"], f["text"].encode("utf-8")) for f in self.files]
        res = ingest_files_with_flow_v2(
            self.db,
            blobs,
            llm,
            raw_files,
            root_dir=self.root,
            scheduler=sched,
            use_llm=True,
        )
        # 4 个原始文件 → 主本+重复版本合成 1 个作品，番外单独 1 个，另一本独立书 1 个
        self.assertEqual(len(res["items"]), 3)
        conn = self.db.read_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM works").fetchone()["c"], 3)
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM editions").fetchone()["c"], 3)
        works = conn.execute("SELECT * FROM works ORDER BY title").fetchall()
        by_title = {w["title"]: dict(w) for w in works}
        main_title = "主本"
        extra_title = "主本番外"
        self.assertIn(main_title, by_title)
        self.assertIn(extra_title, by_title)
        self.assertEqual(by_title[extra_title]["work_kind"], "extra")
        self.assertEqual(by_title[main_title]["series_order"], 100)
        self.assertEqual(by_title[extra_title]["series_order"], 101)
        self.assertEqual(by_title[main_title]["series_id"], by_title[extra_title]["series_id"])
        main_ed = conn.execute(
            "SELECT * FROM editions WHERE work_id = ?", (by_title[main_title]["work_id"],)
        ).fetchone()
        self.assertEqual(main_ed["original_filename"], "www.xx.com@主本1-1180.txt")
        merged_text = blobs.read_text(main_ed["clean_sha256"])
        self.assertIn("主本第8章正文", merged_text)
        self.assertNotIn("番外专属段落内容", merged_text)
        self.assertGreater(
            conn.execute("SELECT COUNT(*) c FROM chunks WHERE edition_id = ?", (main_ed["edition_id"],)).fetchone()["c"],
            0,
        )
        # 入库后注册整个书系，不再只把主本单本直接塞 recap。
        self.assertEqual(sched.calls, [])
        self.assertEqual(len(sched.series_calls), 1)
        self.assertIn(by_title[main_title]["series_id"], sched.series_calls[0])
        self.assertTrue(res["prerecap"]["series_queue"]["registered"])
        # 分组持久化在 work_groups / work_group_files，且记录了 applied 回写信息
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM work_groups").fetchone()["c"], 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM work_group_files").fetchone()["c"], 4)
        # 第一步从文件名识别出的作者直接写进作品；没写作者的留空，不再用正则写“佚名”
        authors_by_title = {w["title"]: (w["author"] or "") for w in conn.execute("SELECT title, author FROM works").fetchall()}
        self.assertEqual(authors_by_title[main_title], "测试作者")
        self.assertTrue(all(not authors_by_title[t] for t in authors_by_title if t != main_title))
        # 脉络前准备：标签已经补齐，作者缺失不阻断，总闸通过
        self.assertTrue(check_prerecap_readiness(self.db)["ready"])
        self.assertGreater(
            conn.execute(
                "SELECT COUNT(*) c FROM extension_values WHERE ext_key='work.tags' AND is_active=1"
            ).fetchone()["c"],
            0,
        )
        self.assertTrue(res["prerecap"]["gate"]["ready"])

    def test_fanwork_uses_independent_series_and_universe_relation(self) -> None:
        def fanwork_builder(payload):
            data = json.loads(self._builder(payload))
            fan_id = next(f["file_id"] for f in payload["files"] if f["source_name"] == "主本番外.txt")
            for f in data["files"]:
                if f["file_id"] == fan_id:
                    f["role"] = "fanwork"
            return json.dumps(data, ensure_ascii=False)

        blobs = BlobStore(self.db, self.root / "数据")
        res = ingest_files_with_flow_v2(
            self.db,
            blobs,
            _FlowFakeLLM(adjudicate_builder=fanwork_builder),
            [(f["filename"], f["text"].encode("utf-8")) for f in self.files],
            root_dir=self.root,
            use_llm=True,
        )
        self.assertEqual(len(res["items"]), 3)
        conn = self.db.read_conn()
        fan = conn.execute("SELECT * FROM works WHERE work_kind='fanwork'").fetchone()
        main = conn.execute("SELECT * FROM works WHERE title='主本'").fetchone()
        self.assertNotEqual(fan["series_id"], main["series_id"])
        rel = conn.execute("SELECT * FROM work_relations WHERE work_id=? AND relation_type='fanfic_of'", (fan["work_id"],)).fetchone()
        self.assertEqual(rel["related_work_id"], main["work_id"])

    def test_prerecap_gate_blocks_recap_until_review_and_metadata_resolved(self) -> None:
        llm = _FlowFakeLLM(adjudicate_builder=self._builder)
        blobs = BlobStore(self.db, self.root / "数据")
        exts = ExtensionManager(self.db)

        class _FakeScheduler:
            def enqueue_task(self, work_id, stage_key, **kw):
                return {"task_id": "task_recap_1"}

        res = ingest_files_with_flow_v2(
            self.db,
            blobs,
            llm,
            [(f["filename"], f["text"].encode("utf-8")) for f in self.files],
            root_dir=self.root,
            scheduler=_FakeScheduler(),
            exts=exts,
            use_llm=True,
        )
        conn = self.db.read_conn()
        main = next(it for it in res["items"] if it.get("role") == "main")
        main_wid = main["work_id"]
        self.assertTrue(check_prerecap_readiness(self.db)["ready"])

        llm.active_model = "test-model"
        llm.is_live_online = lambda: True
        sched = TaskScheduler(self.db, blobs, exts, llm, None, self.root)  # type: ignore[arg-type]
        # 1) 有 needs_review 组：只拦该组，其它独立书仍可排 recap
        with self.db.write() as wconn:
            wconn.execute("UPDATE work_groups SET status='needs_review', needs_review=1 WHERE group_id=?",
                          (next(g["group_id"] for g in res["title_grouping"]["groups"] if g["stats"]["files"] == 3),))
        gate = check_prerecap_readiness(self.db)
        self.assertFalse(gate["ready"])
        self.assertTrue(any("group_needs_review" in b["reasons"] for b in gate["blockers"]))
        with self.assertRaises(ApprovalRequiredError):
            sched.enqueue_task(main_wid, "recap", created_by="steward", auto_chain=True)
        solo_wid = next(it["work_id"] for it in res["items"] if it.get("filename") == "完全不同的书.txt")
        solo_task = sched.enqueue_task(solo_wid, "recap", created_by="steward", auto_chain=True)
        self.assertTrue(solo_task["task_id"])

        # 2) 待复核处理完后，缺标签仍然拦住；缺作者不阻断（留给脉络阶段附带识别回填）
        with self.db.write() as wconn:
            wconn.execute("UPDATE work_groups SET status='confirmed', needs_review=0")
        with self.db.write() as wconn:
            wconn.execute("UPDATE works SET author='' WHERE work_id=?", (main_wid,))
            wconn.execute(
                "DELETE FROM extension_values WHERE target_kind='work' AND target_id=? AND ext_key='work.tags'",
                (main_wid,),
            )
        gate2 = check_prerecap_readiness(self.db)
        self.assertFalse(gate2["ready"])
        reasons = {r for b in gate2["blockers"] if b["work_id"] == main_wid for r in b["reasons"]}
        self.assertNotIn("missing_author", reasons)
        self.assertIn("missing_tags", reasons)
        with self.assertRaises(ApprovalRequiredError):
            sched.enqueue_task(main_wid, "recap", created_by="steward", auto_chain=True)

    def test_needs_review_stops_merge(self) -> None:
        def builder(payload: dict) -> str:
            fid = payload["files"][0]["file_id"]
            return json.dumps({"files": [{"file_id": fid, "role": "main"}], "needs_review": True}, ensure_ascii=False)

        out = self.root / "out_review"
        res = run_flow_v2(self.files[:3], _FlowFakeLLM(adjudicate_builder=builder), output_dir=out, db=self.db, root_dir=self.root)
        group = next(g for g in res["groups"] if g["stats"]["files"] == 3)
        self.assertEqual(group["status"], "needs_review")
        self.assertTrue(group["needs_review"])
        self.assertEqual(group["merged_summary"], {})
        self.assertNotIn("merged_clean_path", group["paths"])


class _IngestPairLLM:
    def generate_text(self, messages, **kwargs):
        payload = json.loads(messages[1]["content"])
        purpose = kwargs.get("purpose")
        if purpose == "raw_title_grouping":
            ids = [x["id"] for x in payload["files"]]
            return json.dumps({"groups": [{"ids": ids, "reason": "同书分段"}] if len(ids) >= 2 else []}, ensure_ascii=False), {}
        if purpose == "group_content_adjudication":
            rows = payload["files"]
            base = next(f for f in rows if f["chapter_coverage"]["has_chapter_one"])
            files = []
            for f in rows:
                is_base = f["file_id"] == base["file_id"]
                files.append({"file_id": f["file_id"], "role": "main" if is_base else "duplicate", "keep": True, "reason": "同书分段合并"})
            return json.dumps({"canonical_file_id": base["file_id"], "files": files, "merge_plan": {"primary_file_id": base["file_id"], "append_files": [], "exclude_files": []}, "misplaced_files": [], "needs_review": False}, ensure_ascii=False), {}
        raise AssertionError(purpose)


class IngestHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)
        self.db = Db(self.root / "flow.db")
        self.blobs = BlobStore(self.db, self.root / "数据")

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_repeat_scan_is_idempotent(self) -> None:
        raw = _book_text("重复扫描", 3).encode("utf-8")
        first = ingest_files_with_flow_v2(self.db, self.blobs, None, [("重复扫描.txt", raw)], root_dir=self.root, use_llm=False)
        second = ingest_files_with_flow_v2(self.db, self.blobs, None, [("重复扫描.txt", raw)], root_dir=self.root, use_llm=False)
        self.assertEqual(len(first["items"]), 1)
        self.assertEqual(second["stats"]["skipped_existing"], 1)
        self.assertEqual(self.db.read_conn().execute("SELECT COUNT(*) c FROM works").fetchone()["c"], 1)

    def test_incremental_revision_with_conflicting_sentence_keeps_current_edition(self) -> None:
        base = _book_text("试验书", 3)
        incoming = base.replace("在旧城追查", "在新城追查", 1)
        name = "试验书1-3.txt"
        first = ingest_files_with_flow_v2(
            self.db, self.blobs, None, [(name, base.encode())], root_dir=self.root, use_llm=False,
        )
        item = first["items"][0]
        conn = self.db.read_conn()
        edition_id = item["edition_id"]
        original_sha = conn.execute("SELECT clean_sha256 FROM editions WHERE edition_id = ?", (edition_id,)).fetchone()[0]
        second = ingest_files_with_flow_v2(
            self.db, self.blobs, None, [(name, incoming.encode())], root_dir=self.root, use_llm=False,
        )
        self.assertEqual(second["items"][0]["status"], "needs_review")
        self.assertEqual(conn.execute("SELECT clean_sha256 FROM editions WHERE edition_id = ?", (edition_id,)).fetchone()[0], original_sha)
        group = conn.execute("SELECT needs_review, summary_json FROM work_groups WHERE group_id = ?", (second["items"][0]["group_id"],)).fetchone()
        self.assertEqual(group["needs_review"], 1)
        self.assertGreater(json.loads(group["summary_json"])["decision"]["merge_conflict_count"], 0)

    def test_fragment_waits_then_merges_when_base_arrives(self) -> None:
        fragment = "第2章 后文\n第二章独有正文，等待第一章底本。\n"
        waiting = ingest_files_with_flow_v2(
            self.db, self.blobs, None, [("残卷2-2.txt", fragment.encode("utf-8"))], root_dir=self.root, use_llm=False
        )
        self.assertEqual(waiting["title_grouping"]["stats"]["waiting_base_files"], 1)
        row = self.db.read_conn().execute("SELECT work_id, is_hidden, group_status FROM works").fetchone()
        self.assertEqual((row["is_hidden"], row["group_status"]), (1, "waiting_base"))
        old_work_id = row["work_id"]
        self.assertEqual(self.db.read_conn().execute("SELECT COUNT(*) c FROM alerts WHERE category='waiting_base' AND state='open'").fetchone()["c"], 1)

        full = _book_text("完整", 3)
        merged = ingest_files_with_flow_v2(
            self.db,
            self.blobs,
            _IngestPairLLM(),
            [("完整1-3.txt", full.encode("utf-8"))],
            root_dir=self.root,
            use_llm=True,
        )
        self.assertEqual(len(merged["items"]), 1, merged["title_grouping"])
        old = self.db.read_conn().execute("SELECT deleted_at, group_status FROM works WHERE work_id=?", (old_work_id,)).fetchone()
        self.assertTrue(old["deleted_at"])
        self.assertEqual(old["group_status"], "merged")
        active = self.db.read_conn().execute("SELECT COUNT(*) c FROM works WHERE deleted_at IS NULL").fetchone()["c"]
        self.assertEqual(active, 1)
        self.assertEqual(self.db.read_conn().execute("SELECT COUNT(*) c FROM alerts WHERE category='waiting_base' AND state='open'").fetchone()["c"], 0)

    def test_attached_extra_becomes_separate_work_in_same_series(self) -> None:
        text = _book_text("附带", 4) + "\n番外篇 后来的故事\n番外独立正文，不属于正传主线。\n"
        name = "www.xx.com@12. 附带番外测试 1-4 精校版.txt"
        res = ingest_files_with_flow_v2(
            self.db, self.blobs, None, [(name, text.encode("utf-8"))], root_dir=self.root, use_llm=False
        )
        self.assertEqual(len(res["items"]), 2)
        rows = self.db.read_conn().execute("SELECT * FROM works ORDER BY series_order").fetchall()
        self.assertEqual([r["work_kind"] for r in rows], ["main", "extra"])
        self.assertEqual(rows[0]["title"], "附带番外测试")
        self.assertEqual(rows[1]["title"], "附带番外测试·番外篇")
        self.assertEqual(rows[0]["series_id"], rows[1]["series_id"])
        rel = self.db.read_conn().execute("SELECT * FROM work_relations WHERE relation_type='extra_of'").fetchone()
        self.assertEqual(rel["work_id"], rows[1]["work_id"])
        self.assertEqual(rel["related_work_id"], rows[0]["work_id"])
        main_ed = self.db.read_conn().execute("SELECT * FROM editions WHERE work_id=?", (rows[0]["work_id"],)).fetchone()
        extra_ed = self.db.read_conn().execute("SELECT * FROM editions WHERE work_id=?", (rows[1]["work_id"],)).fetchone()
        self.assertEqual(main_ed["original_filename"], name)
        self.assertEqual(extra_ed["original_filename"], name)
        self.assertNotIn("番外独立正文", self.blobs.read_text(main_ed["clean_sha256"]))
        self.assertIn("番外独立正文", self.blobs.read_text(extra_ed["clean_sha256"]))

    def test_primary_and_crossover_universe_binding(self) -> None:
        files = [
            ("410. 四合院：开局手术果实.txt", _book_text("四合院", 3).encode("utf-8")),
            ("839. 木叶：重生宇智波的我，双穿海贼.txt", _book_text("双穿", 3).encode("utf-8")),
        ]
        ingest_files_with_flow_v2(self.db, self.blobs, None, files, root_dir=self.root, use_llm=False)
        conn = self.db.read_conn()
        four = conn.execute("SELECT * FROM works WHERE title='四合院：开局手术果实'").fetchone()
        dual = conn.execute("SELECT * FROM works WHERE title='木叶：重生宇智波的我，双穿海贼'").fetchone()
        self.assertEqual(conn.execute("SELECT name FROM universes WHERE universe_id=?", (four["universe_id"],)).fetchone()["name"], "四合院宇宙")
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM work_universes WHERE work_id=?", (four["work_id"],)).fetchone()["c"], 1)
        self.assertEqual(conn.execute("SELECT name FROM universes WHERE universe_id=?", (dual["universe_id"],)).fetchone()["name"], "火影忍者宇宙")
        cross = conn.execute("SELECT u.name FROM work_universes wu JOIN universes u ON u.universe_id=wu.universe_id WHERE wu.work_id=? AND wu.role='crossover'", (dual["work_id"],)).fetchall()
        self.assertEqual([r["name"] for r in cross], ["海贼宇宙"])

    def test_fanwork_cannot_take_canonical_slot_before_original_arrives(self) -> None:
        fan = ingest_files_with_flow_v2(
            self.db, self.blobs, None,
            [("穿越斗罗大陆当反派.txt", _book_text("同人", 3).encode("utf-8"))],
            root_dir=self.root, use_llm=False,
        )
        fan_id = fan["items"][0]["work_id"]
        fan_row = self.db.read_conn().execute("SELECT * FROM works WHERE work_id=?", (fan_id,)).fetchone()
        universe = self.db.read_conn().execute("SELECT * FROM universes WHERE universe_id=?", (fan_row["universe_id"],)).fetchone()
        self.assertEqual(universe["name"], "斗罗大陆宇宙")
        self.assertIsNone(universe["canonical_work_id"])

        original = ingest_files_with_flow_v2(
            self.db, self.blobs, None,
            [("斗罗大陆.txt", _book_text("原著", 3).encode("utf-8"))],
            root_dir=self.root, use_llm=False,
        )
        original_id = original["items"][0]["work_id"]
        universe = self.db.read_conn().execute("SELECT * FROM universes WHERE universe_id=?", (fan_row["universe_id"],)).fetchone()
        self.assertEqual(universe["canonical_work_id"], original_id)
        fan_after = self.db.read_conn().execute("SELECT universe_id FROM works WHERE work_id=?", (fan_id,)).fetchone()
        self.assertEqual(fan_after["universe_id"], universe["universe_id"])


if __name__ == "__main__":
    unittest.main()
