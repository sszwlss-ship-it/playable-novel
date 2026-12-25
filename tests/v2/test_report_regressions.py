"""回归测试：2026-12-20 图书馆真人测试报告涉及的后端修复."""

from __future__ import annotations

import pathlib
import tempfile
import unittest

from chuanshu.assistant.schemas import ChatTurnPlan
from chuanshu.assistant.shift_coordinator import _format_batch_proposal_reason
from chuanshu.server.handlers import ApiRouterContext
from chuanshu.server.security import ApiProblem
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.text.chapter_split import detect_adjacent_chapter_duplication, parse_chapter_number, split_chapters_zero_llm
from chuanshu.text.decode import IntakeGateError, decode_novel_bytes, decode_novel_bytes_traced
from chuanshu.text.sketch import collapse_repeated_blocks, detect_and_clean_ads


class EncodingAndDedupeRegressionTests(unittest.TestCase):
    def test_plain_ascii_not_misdecoded_as_utf16_garbled(self):
        raw = ("hello world " * 200).encode("ascii")
        with self.assertRaises(IntakeGateError) as ctx:
            decode_novel_bytes(raw, filename="english.txt")
        self.assertEqual(ctx.exception.slug, "not_chinese_novel")

    def test_utf16_bom_and_no_bom_chinese_decode(self):
        cn = "这是一个测试小说正文，主人公走进房间，看见桌上放着一封信，信中写着明天的约定。" * 80
        for payload in (cn.encode("utf-16"), cn.encode("utf-16-le"), cn.encode("utf-8"), cn.encode("gb18030")):
            text, enc = decode_novel_bytes(payload, filename="测试.txt")
            self.assertEqual(text, cn)
            self.assertTrue(enc)

    def test_repeated_block_collapsed(self):
        para = "女贞路四号的德思礼夫妇总是骄傲地宣称自己是完全正常的人。哈利·波特躺在楼梯下的碗橱里。" * 2
        sample = "第一章 密室开启\n引子\n" + ("第一章 大难不死的男孩\n" + para + "\n") * 17
        collapsed, info = collapse_repeated_blocks(sample)
        self.assertGreaterEqual(info["collapsed_groups"], 1)
        self.assertEqual(collapsed.count("女贞路四号"), para.count("女贞路四号"))
        cleaned, rules = detect_and_clean_ads(sample)
        self.assertEqual(cleaned.count("女贞路四号"), para.count("女贞路四号"))
        self.assertIn("collapsed_duplicate_blocks", rules)

    def test_dominant_duplicate_paragraph_removed(self):
        para = "这是一段被重复粘贴在章节前后的异常长正文，用来验证占据全书大篇幅的重复段落会被折叠为一份。"
        sample = f"第一章\n导语\n{para}\n第一章 标题\n{para}\n"
        collapsed, _ = collapse_repeated_blocks(sample)
        self.assertEqual(collapsed.count(para), 1)

    def test_batch_proposal_reason_dedupes_and_lists_pairs(self):
        items = [
            {"source_title": "火影忍者前篇", "target_title": "火影忍者", "similarity": 0.922, "reason": "首尾与章节结构高度一致（指纹重合 92.2%），确认属于同书不同版本。"},
            {"source_title": "火影忍者前篇", "target_title": "火影忍者_手机阅读纯净版", "similarity": 0.922, "reason": "首尾与章节结构高度一致（指纹重合 92.2%），确认属于同书不同版本。"},
            {"source_title": "斗罗大陆圣魂村卷", "target_title": "斗罗大陆", "similarity": 0.938, "reason": "首尾与章节结构高度一致（指纹重合 93.8%），确认属于同书不同版本。"},
        ]
        reason = _format_batch_proposal_reason("merge", items)
        self.assertIn("共 3 项", reason)
        self.assertEqual(reason.count("首尾与章节结构高度一致"), 1)  # 长句只保留一条判定依据，不再整句重复 3 遍
        self.assertIn("火影忍者前篇", reason)
        self.assertIn("斗罗大陆圣魂村卷", reason)
        self.assertIn("93.8%", reason)

    def test_chat_turn_plan_accepts_character_profile_and_tag_intents(self):
        for intent in ("author_character_profile", "enqueue_missing_tags"):
            plan = ChatTurnPlan(primary_intent=intent)
            self.assertEqual(plan.primary_intent, intent)

    def test_decode_trace_and_plain_chinese_not_misdetected_as_utf16(self):
        cn = "这是一个测试小说正文，主人公走进房间，看见桌上放着一封信，信中写着明天的约定。" * 80
        text, enc, trace = decode_novel_bytes_traced(cn.encode("utf-16-le"), filename="无BOM.txt")
        self.assertEqual(text, cn)
        self.assertEqual(enc, "utf-16-le")
        self.assertIn("utf16_probe:utf-16-le", trace["rules"])
        self.assertIn("chosen", trace)
        for payload, expected_encs in (
            (cn.encode("utf-8"), ("utf-8", "utf-8-sig")),
            (cn.encode("gb18030"), ("gb18030", "gbk")),
        ):
            _text, got_enc = decode_novel_bytes(payload, filename="中文.txt")
            self.assertIn(got_enc, expected_encs)

    def test_chapter_scanner_handles_numbered_headings_and_dialogue(self):
        self.assertEqual(parse_chapter_number("第十二卷第594章 大战"), 594)
        body = "这里是每一章的正文。它由数句话组成，读者可以用它验证章号识别与正文保留。"
        for title in (lambda i: f"第{i}章 标题", lambda i: f"{i:03d}", lambda i: f"({i})"):
            sample = "\n".join(f"{title(i)}\n第{i}章你看了吗？\n{body * 3}" for i in range(1, 10))
            chapters, info = split_chapters_zero_llm(sample)
            self.assertTrue(info["zero_llm_matched"])
            self.assertEqual([ch["chapter_no"] for ch in chapters], list(range(1, 10)))

    def test_chapter_coverage_follows_real_headings_and_ignores_outliers(self):
        from chuanshu.pipelines.content_dedup_manifest import clean_content_and_build_manifest

        sample = "\n".join([
            "＝" * 60 + "第一章 全图视野", "他看见地图上的视野亮了。",
            "第一章、第二章已经放出来了，感兴趣的读者可以看下。",
            "第二章 训练", "他回到了训练室。", "第738章 书稿原有错号", "这里的正文仍须保留。",
            "第三章 赛场", "队友在赛场大门口等他。",
        ])
        result = clean_content_and_build_manifest(sample, source_name="冠军打野1-3.txt")
        self.assertEqual(result["manifest"]["chapter_coverage"]["last_chapter_no"], 3)
        self.assertTrue(result["manifest"]["chapter_coverage"]["has_chapter_one"])
        self.assertIn("这里的正文仍须保留。", result["cleaned_text"])
        fragment = clean_content_and_build_manifest("第274章 残卷\n这是遗失开头的小说原稿。")
        self.assertEqual(fragment["manifest"]["chapter_coverage"]["missing_range"], "1-273")

    def test_ad_header_is_not_published_as_book_intro(self):
        from chuanshu.text.sketch import detect_and_clean_ads
        from chuanshu.text.tag_sniffer import sanitize_logline_text, synthesize_logline_from_text

        ad = "分享废卢，刺猬猫等全网小说，欢迎进群交流"
        narrative = "她捡起路边的纸箱，发现里面住着一只名叫刺猬猫的小动物。"
        manuscript = f"{ad}\n【FFF】中转群：123456789\n{narrative}\n" + "这是保留的小说正文。" * 180
        self.assertEqual(sanitize_logline_text(f"【现代都市 · 同人衍生】{ad}"), "")
        self.assertIn(narrative, synthesize_logline_from_text("测试书", "", manuscript))
        cleaned, _ = detect_and_clean_ads(manuscript)
        self.assertNotIn(ad, cleaned)
        self.assertIn(narrative, cleaned)

    def test_adjacent_chapter_duplication_gate(self):
        para = "女贞路四号的德思礼夫妇总是骄傲地宣称自己是完全正常的人。哈利·波特躺在楼梯下的碗橱里，听着姨妈一家在客厅里谈论今天收到的信件。" * 6
        polluted = "\n".join(f"第{i + 1}章 标题\n{para}" for i in range(10))
        chapters, _ = split_chapters_zero_llm(polluted)
        guard = detect_adjacent_chapter_duplication(polluted, chapters)
        self.assertTrue(guard["blocked"])
        self.assertGreaterEqual(guard["pairs"][0]["overlap"], 0.9)
        normal = "\n".join(
            f"第{i + 1}章 标题\n" + "".join(f"这是第{i + 1}章第{j}段完全不同的正常剧情推进，主角走进新的场景见到新的人物并做出新的选择。" for j in range(20))
            for i in range(10)
        )
        n_chapters, _ = split_chapters_zero_llm(normal)
        self.assertFalse(detect_adjacent_chapter_duplication(normal, n_chapters)["blocked"])

    def test_reprocess_endpoint_rebuilds_chapters_and_resets_reading_state(self):
        para = "女贞路四号的德思礼夫妇总是骄傲地宣称自己是完全正常的人。哈利·波特躺在楼梯下的碗橱里。" * 2
        polluted = "第一章 密室开启\n引子\n" + ("第一章 大难不死的男孩\n" + para + "\n") * 17
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                blobs = BlobStore(db, root / "数据")
                context = object.__new__(ApiRouterContext)
                context.db, context.blobs = db, blobs
                raw_sha = blobs.put_bytes(polluted.encode("utf-8"), media_type="text/plain", ext="txt")
                old_clean_sha = blobs.put_bytes(polluted.encode("utf-8"), media_type="text/plain", ext="txt")
                with db.write() as conn:
                    conn.execute("INSERT INTO series(series_id, name, main_work_id) VALUES ('s1', '测试书系', 'w1')")
                    conn.execute(
                        "INSERT INTO works(work_id, series_id, title, active_edition_id) VALUES ('w1', 's1', '测试书', 'ed1')"
                    )
                    conn.execute(
                        """INSERT INTO editions(edition_id, work_id, original_filename, encoding, raw_sha256, clean_sha256,
                               clean_rules_json, char_count, line_count, chapter_count)
                           VALUES ('ed1', 'w1', '测试书.txt', 'utf-8', ?, ?, '{}', ?, ?, 18)""",
                        (raw_sha, old_clean_sha, len(polluted), polluted.count("\n") + 1),
                    )
                    conn.execute("INSERT INTO reading_state(work_id, edition_id, last_chunk_idx, last_chapter_idx) VALUES ('w1', 'ed1', 5, 3)")
                    for i in range(18):
                        conn.execute(
                            "INSERT INTO chapters(chapter_id, edition_id, chapter_idx, chapter_title, line_start, line_end, char_count) VALUES (?, 'ed1', ?, ?, ?, ?, ?)",
                            (f"ch{i}", i, "旧章", 0, 0, 1),
                        )
                res = context.dispatch_json("POST", "/api/v2/works/w1/reprocess", {}, {"mode": "reclean"})
                self.assertTrue(res["ok"])
                self.assertTrue(res["cleanup_review_reason"])
                self.assertEqual(res["collapsed_duplicate_blocks"], 0)
                self.assertEqual(res["char_count"], len(polluted))
                conn = db.read_conn()
                row = conn.execute("SELECT char_count, chapter_count, clean_rules_json FROM editions WHERE edition_id = 'ed1'").fetchone()
                self.assertEqual(row["char_count"], res["char_count"])
                self.assertEqual(row["chapter_count"], res["chapter_count"])
                self.assertIn("collapsed_duplicate_blocks", row["clean_rules_json"])
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM chapters WHERE edition_id = 'ed1'").fetchone()["c"], res["chapter_count"])
                self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM chunks WHERE edition_id = 'ed1'").fetchone()["c"], res["chunk_count"])
                rs = conn.execute("SELECT last_chunk_idx, last_chapter_idx FROM reading_state WHERE work_id = 'w1'").fetchone()
                self.assertEqual((int(rs["last_chunk_idx"]), int(rs["last_chapter_idx"])), (0, 0))
                original = "第一章 重识别原稿\n" + para * 13
                legacy_sha = blobs.put_bytes(original.encode("gb18030"), "text/plain", "txt")
                with db.write() as conn:
                    conn.execute("UPDATE editions SET raw_sha256 = ? WHERE edition_id = 'ed1'", (legacy_sha,))
                res = context.dispatch_json("POST", "/api/v2/works/w1/reprocess", {}, {"mode": "redecode"})
                self.assertTrue(res["ok"])
                edition = db.read_conn().execute("SELECT encoding, clean_sha256 FROM editions WHERE edition_id = 'ed1'").fetchone()
                self.assertEqual(edition["encoding"], "gb18030")
                self.assertIn("重识别原稿", blobs.read_text(edition["clean_sha256"]))
                with db.write() as conn:
                    conn.execute(
                        """INSERT INTO editions (edition_id, work_id, original_filename, raw_sha256, absorbed_into_id)
                           VALUES ('ed2', 'w1', '补充原稿.txt', ?, 'ed1')""",
                        (raw_sha,),
                    )
                with self.assertRaisesRegex(ApiProblem, "重跑切片失败"):
                    context.dispatch_json("POST", "/api/v2/works/w1/reprocess", {}, {"mode": "redecode"})
                self.assertEqual(
                    db.read_conn().execute("SELECT clean_sha256 FROM editions WHERE edition_id = 'ed1'").fetchone()[0],
                    edition["clean_sha256"],
                )
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
