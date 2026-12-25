"""V2.7 网文与严肃文学三级漏斗受控打标模块完整回归测试（100% 防造词 + L0秒过 + 书系继承 + L1 Micro-Batch + L2 关系回写 + 跨维 AND/NOT 筛选）."""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from chuanshu.llm.driver import LocalLLMDriver
from chuanshu.pipelines.flow_v2_pipeline import ingest_files_with_flow_v2
from chuanshu.pipelines.prerecap_prepare import prepare_prerecap_metadata
from chuanshu.pipelines.relations import RelationPipeline
from chuanshu.pipelines.tag_prototype import predict_prototype_tags
from chuanshu.pipelines.tagging import (
    audit_library_tags,
    backflow_relation_thrill_tags,
    batch_retag_library,
    get_existing_work_tags,
    get_work_tag_meta,
    run_micro_batch_tagging,
    run_work_tagging,
)
from chuanshu.server.handlers import ApiRouterContext
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager
from chuanshu.tasks.scheduler import EventHub, TaskScheduler
from chuanshu.text.tag_sniffer import TaxonomyGate, evaluate_l0_tagging, sanitize_and_repair_tags


def _repo_root() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parents[2]


class _ComfyStub:
    def is_online(self) -> bool:
        return False

    def free_vram(self) -> bool:
        return True


class _CountingBatchLLM:
    """模拟常驻 gemma12b 模型：故意掺入生造野词与同义词，验证 TaxonomyGate 硬拦截与打包调用次数."""

    def __init__(self, root_dir: pathlib.Path) -> None:
        self.root_dir = root_dir
        self.calls: list[dict] = []

    def is_live_online(self) -> bool:
        return True

    def resolve_route(self, purpose: str) -> dict:
        return {"purpose": purpose, "model": "gemma12b", "context": 16384, "max_tokens": 1600}

    def generate_text(self, messages, purpose, target="", fallback_fn=None, **kwargs):
        self.calls.append({"purpose": purpose, "messages": messages, "target": target})
        user_txt = messages[-1]["content"]
        if purpose == "work_tagging_batch":
            # 解析输入 batch_cards 并返回混有同义词("华娱")与生造词("宇宙超级无敌爽炸天")的模拟输出
            json_part = user_txt.split("：\n", 1)[-1]
            cards = json.loads(json_part)
            items = []
            for c in cards:
                items.append(
                    {
                        "id": c["id"],
                        "tags": ["破镜重圆", "救赎治愈", "华娱", "宇宙超级无敌爽炸天"],
                        "reasons": {"破镜重圆": "机场久别重逢", "救赎治愈": "雨夜双向救赎"},
                        "universe_name": "",
                    }
                )
            return json.dumps({"items": items}, ensure_ascii=False), {"duration_ms": 15}
        return json.dumps(
            {
                "tags": ["救赎治愈", "双向奔赴", "大明王朝", "随便乱造的新标签词"],
                "reasons": {"救赎治愈": "正文雨夜救赎意象"},
                "universe_name": "",
            },
            ensure_ascii=False,
        ), {"duration_ms": 10}


class TestTaggingFunnelV27(unittest.TestCase):
    def test_single_source_of_truth_and_closed_vocabulary_gate(self) -> None:
        root = _repo_root()
        gate = TaxonomyGate.load(root / "配置")
        self.assertGreaterEqual(len(gate.active_tags), 115)

        # 同义词与非标词必须自动对齐到官方标准词
        self.assertEqual(gate.normalize_one("大明王朝")[0], "大明风华")
        self.assertEqual(gate.normalize_one("三国争霸")[0], "秦汉三国")
        self.assertEqual(gate.normalize_one("华娱")[0], "文娱明星")
        self.assertEqual(gate.normalize_one("女装大佬")[0], "变身性转")
        self.assertEqual(gate.normalize_one("后宫流")[0], "多女主日常")
        self.assertEqual(gate.normalize_one("无敌爽文流")[0], "无敌爽文")

        # 词表外自由生造词必须 100% 被拦截
        canon, reason = gate.normalize_one("宇宙无敌第一热血爽炸天")
        self.assertIsNone(canon)
        self.assertEqual(reason, "out_of_taxonomy")

        clean, mapped, rejected = gate.normalize_list(["华娱", "大明王朝", "胡编乱造标签词", "12345"])
        self.assertIn("文娱明星", clean)
        self.assertIn("大明风华", clean)
        self.assertNotIn("胡编乱造标签词", clean)
        self.assertIn("胡编乱造标签词", rejected)
        self.assertTrue(len(mapped) >= 2)

    def test_1686_false_positives_and_blindspots_eliminated(self) -> None:
        root = _repo_root()
        cfg = root / "配置"
        gate = TaxonomyGate.load(cfg)

        # 1. 杜绝零命中硬塞“穿越重生”假阳性
        r_love = evaluate_l0_tagging("101.表白你不同意，变心你哭什么 作者：小龙的笔", "", cfg_dir=cfg)
        self.assertIn("反舔狗", r_love["tags"])
        self.assertIn("追夫火葬场", r_love["tags"])
        self.assertNotIn("穿越重生", r_love["tags"])
        self.assertTrue(r_love["fast_pass"])

        # 2. 《鬼吹灯》原著精准识别为盗墓探险而非穿越重生
        r_gcd = evaluate_l0_tagging("《鬼吹灯Ⅰ01精绝古城》", "", cfg_dir=cfg)
        self.assertIn("盗墓探险", r_gcd["tags"])
        self.assertNotIn("穿越重生", r_gcd["tags"])

        # 3. 仙侠“师尊”不再误判“耽美纯爱”；男频“强娶女帝”不再误判“大女主搞事业”；西幻“世界树精灵”不再误判“精灵宝可梦”
        r_sz = evaluate_l0_tagging("115.不会有人觉着师尊才十岁吧？ 作者：那时烟尘", "宗门大殿之上，弟子们看着仙门师尊凝结金丹渡劫飞升。", cfg_dir=cfg)
        self.assertNotIn("耽美纯爱", r_sz["tags"])
        self.assertIn("古典仙侠", r_sz["tags"])

        r_nd = evaluate_l0_tagging("人在玄幻：开局强娶狠人女帝！！ 作者：小火两把", "", cfg_dir=cfg)
        self.assertNotIn("大女主搞事业", r_nd["tags"])
        self.assertIn("玄幻武魂", r_nd["tags"])

        r_elf = evaluate_l0_tagging("洪荒：世界树，我为精灵老祖1-214", "", cfg_dir=cfg)
        self.assertNotIn("精灵宝可梦", r_elf["tags"])
        self.assertIn("洪荒封神", r_elf["tags"])

        # 4. 华娱黑话、大国军工、变身性转排雷全部精准命中且 100% 在受控词表内
        r_ent = evaluate_l0_tagging("娱乐：买下嘉荇，让杨蜜做老板娘 作者：卢一天", "", cfg_dir=cfg)
        self.assertIn("文娱明星", r_ent["tags"])

        r_mil = evaluate_l0_tagging("122.不朽国士：从逆向工程到为国铸剑 作者：花十八朵", "", cfg_dir=cfg)
        self.assertIn("大国军工", r_mil["tags"])

        r_ts = evaluate_l0_tagging("开局扮校花：竟然变成女孩子1-430", "", cfg_dir=cfg)
        self.assertIn("变身性转", r_ts["tags"])

        for res in (r_love, r_gcd, r_sz, r_nd, r_elf, r_ent, r_mil, r_ts):
            for t in res["tags"]:
                self.assertIn(t, gate.active_tags)

    def test_l0_fast_pass_skips_llm_and_l1_micro_batch_packs_gray_books(self) -> None:
        root = _repo_root()
        with tempfile.TemporaryDirectory() as td:
            tpath = pathlib.Path(td)
            (tpath / "数据").mkdir()
            db = Db(tpath / "test.db")
            blobs = BlobStore(db, tpath / "数据")
            exts = ExtensionManager(db)
            fake_llm = _CountingBatchLLM(root)
            try:
                files = [
                    ("四合院：截胡娄晓娥，让傻柱绝后1-171.txt", ("第1章 回到四合院\n何雨柱与秦淮茹在院里争执，许大茂冷眼旁观。\n" * 20).encode("utf-8")),
                    ("大明：帮朱棣逃婚，徐妙云怒选我1-325.txt", ("第1章 洪武赐婚\n朱元璋看着朱棣与徐妙云的婚书勃然大怒。\n" * 20).encode("utf-8")),
                    ("[附带番外]独白（今雾）.txt", ("第1章 久别\n分手第五年，林雾在机场再次遇见前任陈倦，眼眶泛红。\n").encode("utf-8")),
                    ("[附带番外]当骤雨初至（荒野之春）.txt", ("第1章 雨夜\n潮湿的雨夜里，孤僻少年在深渊中抓住了唯一温柔的光亮与救赎。\n").encode("utf-8")),
                ]
                ingest_files_with_flow_v2(db, blobs, None, files, root_dir=tpath, exts=exts, use_llm=False)
                prepare_prerecap_metadata(db, blobs, exts, root_dir=tpath)

                wrows = db.read_conn().execute(
                    "SELECT work_id, title FROM works WHERE deleted_at IS NULL AND COALESCE(is_hidden, 0) = 0 ORDER BY created_at ASC"
                ).fetchall()
                self.assertEqual(len(wrows), 4)
                wids = [str(r["work_id"]) for r in wrows]

                # 批量执行三级漏斗：2 本强特征书应 L0 秒过，2 本晋江文艺书应合并为 1 次 Micro-Batch 调用！
                batch_res = run_micro_batch_tagging(
                    db, blobs, exts, fake_llm, wids, root / "配置", batch_size=10, allow_llm=True
                )
                self.assertEqual(batch_res["l0_fast_passed"], 2)
                self.assertEqual(batch_res["l1_llm_tagged"], 2)
                self.assertEqual(batch_res["llm_batch_calls"], 1, f"Expected 1 packed LLM call, got {fake_llm.calls}")
                self.assertGreaterEqual(batch_res["rejected_neologisms_total"], 2)

                gate = TaxonomyGate.load(root / "配置")
                for wid in wids:
                    tags = get_existing_work_tags(exts, wid)
                    self.assertTrue(len(tags) >= 2)
                    # 生造词“宇宙超级无敌爽炸天”必须被彻底拦截，同义词“华娱”被归一为“文娱明星”
                    self.assertNotIn("宇宙超级无敌爽炸天", tags)
                    for t in tags:
                        self.assertIn(t, gate.active_tags)
                    meta = get_work_tag_meta(db.read_conn(), wid)
                    self.assertTrue(len(meta.get("evidence") or {}) >= 1)
            finally:
                db.close()

    def test_scheduler_completes_only_eligible_peers_with_a_result(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            folder = pathlib.Path(td)
            db = Db(folder / "test.db")
            try:
                blobs = BlobStore(db, folder / "数据")
                exts = ExtensionManager(db)
                scheduler = TaskScheduler(db, blobs, exts, _CountingBatchLLM(folder), _ComfyStub(), folder)
                sha = blobs.put_bytes("第一章 示例")
                with db.write() as conn:
                    conn.execute("INSERT INTO series(series_id,name) VALUES ('s','书系')")
                    for wid in ("current", "done", "missing", "held"):
                        conn.execute("INSERT INTO works(work_id,series_id,title) VALUES (?,'s',?)", (wid, wid))
                        conn.execute(
                            "INSERT INTO editions(edition_id,work_id,original_filename,raw_sha256,clean_sha256) VALUES (?,?,?,?,?)",
                            (wid, wid, wid + ".txt", sha, sha),
                        )
                        conn.execute("UPDATE works SET active_edition_id=? WHERE work_id=?", (wid, wid))
                        if wid != "current":
                            conn.execute(
                                """INSERT INTO tasks(task_id,work_id,edition_id,stage_key,resource,state,waits_for_person)
                                   VALUES (?,?,?,'tag','llm','queued',?)""",
                                (wid, wid, wid, int(wid == "held")),
                            )
                result = {"items": [{"work_id": "current", "tags": ["历史"]}, {"work_id": "done", "tags": ["历史"]}]}
                with patch("chuanshu.tasks.scheduler.run_micro_batch_tagging", return_value=result) as batch:
                    output = scheduler._execute_task_body({
                        "task_id": "active", "work_id": "current", "edition_id": "current", "stage_key": "tag",
                        "chunk_idx": None, "input_json": "{}",
                    })
                self.assertEqual(output["work_id"], "current")
                self.assertNotIn("held", batch.call_args.args[4])
                rows = {row["task_id"]: row for row in db.read_conn().execute("SELECT * FROM tasks")}
                self.assertEqual(rows["done"]["state"], "completed")
                self.assertEqual(json.loads(rows["done"]["result_json"])["tags"], ["历史"])
                self.assertEqual(rows["missing"]["state"], "queued")
                self.assertEqual(rows["held"]["state"], "queued")
            finally:
                db.close()

    def test_series_o1_inheritance_and_l2_relation_thrill_backflow_and_facet_and_not_filter(self) -> None:
        root = _repo_root()
        with tempfile.TemporaryDirectory() as td:
            tpath = pathlib.Path(td)
            (tpath / "数据").mkdir()
            db = Db(tpath / "test.db")
            blobs = BlobStore(db, tpath / "数据")
            exts = ExtensionManager(db)
            fake_llm = _CountingBatchLLM(root)
            try:
                sha = blobs.put_bytes("第1章 正文\n宋倩与乔英子在同一屋檐下暗流涌动。" * 30, "text/plain", "txt")
                with db.write() as conn:
                    conn.execute("INSERT INTO series(series_id, name, channel) VALUES ('ser_1', '小欢喜书系', 'webnovel')")
                    conn.execute("INSERT INTO series(series_id, name, channel) VALUES ('ser_2', '半岛书系', 'webnovel')")
                    conn.execute(
                        "INSERT INTO works(work_id, series_id, title, author, work_kind, series_order) VALUES ('w_main', 'ser_1', '影视：邂逅宋倩房客', '测试', 'main', 100)"
                    )
                    conn.execute(
                        "INSERT INTO works(work_id, series_id, title, author, work_kind, series_order) VALUES ('w_extra', 'ser_1', '[附带番外]邂逅宋倩番外篇', '测试', 'extra', 101)"
                    )
                    conn.execute(
                        "INSERT INTO works(work_id, series_id, title, author, work_kind, series_order) VALUES ('w_ts', 'ser_2', '变身半岛女神，大明截胡记', '测试', 'main', 100)"
                    )
                    conn.execute("UPDATE series SET main_work_id = 'w_main' WHERE series_id = 'ser_1'")
                    conn.execute("UPDATE series SET main_work_id = 'w_ts' WHERE series_id = 'ser_2'")
                    for eid, wid in (("ed_1", "w_main"), ("ed_2", "w_extra"), ("ed_3", "w_ts")):
                        conn.execute(
                            "INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, clean_sha256, char_count, line_count) VALUES (?,?,?,?,?,600,20)",
                            (eid, wid, f"{wid}.txt", sha, sha),
                        )
                        conn.execute("UPDATE works SET active_edition_id = ? WHERE work_id = ?", (eid, wid))

                # 1. 主卷 L0 秒过，番外卷 O(1) 继承主卷标签并自动追加「番外特典」，全程 0 次 LLM 调用
                r_main = run_work_tagging(db, blobs, exts, fake_llm, "w_main", root / "配置")
                self.assertEqual(r_main["tier"], "L0_fast_pass")
                self.assertFalse(r_main["llm_called"])

                r_extra = run_work_tagging(db, blobs, exts, fake_llm, "w_extra", root / "配置")
                self.assertEqual(r_extra["tier"], "L0_series_inherit")
                self.assertIn("番外特典", r_extra["tags"])
                self.assertIn("影视诸天", r_extra["tags"])
                self.assertEqual(len(fake_llm.calls), 0)

                run_work_tagging(db, blobs, exts, fake_llm, "w_ts", root / "配置")

                # 2. L2 V2.6 人物关系爽点自动回写（检出双重背德三角 -> 自动增补 背德拉扯 + 修罗场）
                bf = backflow_relation_thrill_tags(
                    db,
                    "w_main",
                    {
                        "protagonist_id": "e_mc",
                        "shura": [{"motif": "double_taboo_triangle", "one_line_hook": "老师×母亲×女友屋檐下双重背德修罗场"}],
                        "active_thrill_filters": [{"key": "截胡夺爱", "label": "截胡夺爱", "count": 2}],
                        "edges": [],
                    },
                    exts=exts,
                    cfg_dir=root / "配置",
                )
                self.assertIn("背德拉扯", bf["added"])
                self.assertIn("修罗场", bf["added"])
                self.assertIn("截胡流", bf["added"])
                merged_main_tags = get_existing_work_tags(exts, "w_main")
                self.assertIn("影视诸天", merged_main_tags)
                self.assertIn("背德拉扯", merged_main_tags)
                self.assertIn("截胡流", merged_main_tags)

                # 3. 验证书架跨维 AND + 一键排雷 NOT 查询与标签体检 API
                ctx = ApiRouterContext(root, db, port=8766)

                # 跨维 AND：影视诸天 (world_setting) AND 截胡流 (core_tags) -> 只命中 w_main，不命中 w_ts（大明截胡）
                res_and = ctx.dispatch_json("GET", "/api/v2/shelf", {"tag": ["影视诸天", "截胡流"], "tag_mode": ["facet_and"]}, {})
                self.assertEqual([it["work_id"] for it in res_and["items"]], ["w_main"])

                # 排雷 NOT：筛 截胡流 但排雷 变身性转 -> w_ts 被剔除，只剩 w_main
                res_not = ctx.dispatch_json("GET", "/api/v2/shelf", {"tag": ["截胡流"], "exclude_tag": ["变身性转"]}, {})
                self.assertEqual([it["work_id"] for it in res_not["items"]], ["w_main"])

                # 4. 人工优先锁（human）一旦落盘，L2 回写与批量洗标均不得覆盖，包括人工主动删掉某个标签
                ctx.dispatch_json("PATCH", "/api/v2/works/w_main", {}, {"tags": ["影视诸天", "单女主"], "strict_taxonomy": True})
                after_human = get_existing_work_tags(exts, "w_main")
                self.assertEqual(after_human, ["影视诸天", "单女主"])
                bf_blocked = backflow_relation_thrill_tags(
                    db, "w_main", {"shura": [{"motif": "double_taboo_triangle"}]}, exts=exts, cfg_dir=root / "配置"
                )
                self.assertTrue(bf_blocked["human_protected"])
                self.assertEqual(get_existing_work_tags(exts, "w_main"), ["影视诸天", "单女主"])

                aud = ctx.dispatch_json("GET", "/api/v2/tags/audit", {}, {})
                self.assertEqual(aud["human_locked_count"], 1)
                self.assertEqual(aud["dirty_works_count"], 0)
            finally:
                db.close()

    def test_pure_cpu_semantic_prototype_handles_poetic_titles_offline(self) -> None:
        root = _repo_root()
        protos = predict_prototype_tags(
            "逢青",
            "潮湿雨夜里，她抱紧满身创伤的孤僻少年，像在深渊里渡他上岸的唯一救赎与温柔光亮。",
            cfg_dir=root / "配置",
            top_k=2,
        )
        self.assertTrue(len(protos) >= 1)
        self.assertEqual(protos[0]["tag"], "救赎治愈")
        self.assertNotIn("耽美纯爱", [p["tag"] for p in protos])


if __name__ == "__main__":
    unittest.main()
