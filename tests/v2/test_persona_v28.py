"""V2.8 人物双面档案、纯 CPU 动态爽感仪盘、防剧透时间轴与按需 12B 灵魂微剧场回归测试."""

from __future__ import annotations

from contextlib import contextmanager
import json
import pathlib
import tempfile
import unittest

from chuanshu.pipelines.dossier_art import DossierArtPipeline
from chuanshu.pipelines.persona_soul import generate_soul_pack_on_demand, run_micro_encounter_turn
from chuanshu.pipelines.recap_atoms import TwoTapRecapPipeline
from chuanshu.pipelines.relations import RelationPipeline
from chuanshu.server.handlers import ApiRouterContext
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager


class _MockV28LLM:
    def __init__(self, root: pathlib.Path) -> None:
        self.root_dir = root
        self.calls: list[dict] = []

    @contextmanager
    def two_tap_atomic_session(self):
        yield

    def is_live_online(self) -> bool:
        return True

    def generate_text(self, messages, purpose, target="", json_schema=None, fallback_fn=None, **kwargs):
        self.calls.append({"purpose": purpose, "target": target, "messages": [dict(m) for m in messages]})
        user_txt = messages[-1]["content"]
        if purpose == "recap_tap1":
            if "第 1 片" in user_txt:
                return (
                    "### 开局·入住书香雅苑\n"
                    "林辰以高三转校生身份租住进宋倩家中，宋倩立下十点门禁并当着乔英子的面严厉敲打林辰 [§1]。\n\n"
                    "### 中盘·物理卷子交锋\n"
                    "林辰满分答完压轴卷，令原本挑刺的宋倩一时语塞，乔英子在旁兴奋叫好 [§2]。\n\n"
                    "### 收束·初立严师规矩\n"
                    "宋倩表面维持名师威严收走试卷，却暗自对林辰刮目相看 [§3]。\n"
                    "TITLE: 入住雅苑与严师立威"
                ), {"duration_ms": 15, "kv_cache_hit": False}
            return (
                "### 开局·隔墙深夜补习\n"
                "入夜后乔英子回屋熟睡，宋倩在隔音书房外悄悄给林辰留了门并端出保温燕窝汤 [§1]。\n\n"
                "### 中盘·厨房防线失守\n"
                "林辰在料理台前点破宋倩偏心留门的隐情，宋倩心虚扶了扶细框眼镜，红着耳根低声警告别吵醒隔壁英子 [§2]。\n\n"
                "### 收束·一墙之隔的双面关系\n"
                "次日清晨早饭桌上宋倩恢复严师面孔训话，桌下却悄悄踢了林辰一脚示意收敛 [§3]。\n"
                "TITLE: 深夜留门与隔墙暗涌"
            ), {"duration_ms": 16, "kv_cache_hit": False}

        if purpose == "atoms_tap2":
            if "入住雅苑与严师立威" in messages[2]["content"]:
                payload = {
                    "lore": [
                        {
                            "cat": "person",
                            "name": "宋倩",
                            "aliases": ["宋老师", "小姨"],
                            "faction": "春风中学",
                            "pub": "立下十点门禁的严厉物理名师",
                            "sec": "",
                            "mood": "严师立威",
                            "prop": "红笔与细框眼镜",
                            "detail": "对新租客林辰立下严苛作息规矩，严防其影响乔英子复习。",
                            "basis": "fact",
                            "s": 1,
                            "quote_s": 1,
                        },
                        {
                            "cat": "person",
                            "name": "林辰",
                            "aliases": ["林同学"],
                            "faction": "春风中学",
                            "pub": "高三转校满分学神租客",
                            "sec": "",
                            "mood": "游刃有余",
                            "prop": "满分物理压轴卷",
                            "detail": "以满分物理卷轻松镇住宋倩的下马威。",
                            "basis": "fact",
                            "s": 2,
                            "quote_s": 2,
                        },
                    ],
                    "edges": [
                        {
                            "u": "林辰",
                            "v": "宋倩",
                            "kind": "master_disciple",
                            "label": "严苛师生与房东租客",
                            "pub_label": "物理老师与租客",
                            "sec_label": "",
                            "dom": "eq",
                            "tension": 0.45,
                            "s": 1,
                            "tags": [
                                {"dim": "social", "label": "师生", "dir": "t2s", "vis": "pub"},
                                {"dim": "social", "label": "房东房客", "dir": "t2s", "vis": "pub"},
                            ],
                        },
                        {
                            "u": "林辰",
                            "v": "乔英子",
                            "kind": "romance",
                            "label": "同班正牌恋人",
                            "pub_label": "同桌学霸情侣",
                            "sec_label": "",
                            "dom": "u",
                            "tension": 0.55,
                            "s": 2,
                            "tags": [
                                {"dim": "social", "label": "同桌", "dir": "sym", "vis": "pub"},
                                {"dim": "bond", "label": "正牌恋人", "dir": "sym", "vis": "pub"},
                            ],
                        },
                        {
                            "u": "宋倩",
                            "v": "乔英子",
                            "kind": "kinship",
                            "label": "严厉长辈管束晚辈",
                            "pub_label": "至亲小姨兼班主任",
                            "sec_label": "",
                            "dom": "u",
                            "tension": 0.50,
                            "s": 1,
                            "tags": [{"dim": "kin", "label": "姨甥", "dir": "s2t", "vis": "pub"}],
                        },
                    ],
                    "visuals": [{"person": "宋倩", "val": "三十余岁女性，戴细框眼镜，穿修身针织衫", "s": 1}],
                }
            else:
                payload = {
                    "lore": [
                        {
                            "cat": "person",
                            "name": "宋倩",
                            "aliases": ["宋老师", "小姨"],
                            "faction": "书香雅苑·春风中学",
                            "pub": "早饭桌上训话的金牌物理名师",
                            "sec": "一墙之隔深夜留门的屋檐下地下情人",
                            "mood": "口嫌体正·背德沦陷",
                            "prop": "备用黄铜钥匙与双份燕窝汤盅",
                            "detail": "白天维持严师长辈威严，入夜后背着乔英子在书房为林辰留门。",
                            "basis": "fact",
                            "s": 1,
                            "quote_s": 2,
                        }
                    ],
                    "edges": [
                        {
                            "u": "林辰",
                            "v": "宋倩",
                            "kind": "romance",
                            "label": "明严师小姨·暗地下情人",
                            "pub_label": "物理老师·女友小姨",
                            "sec_label": "屋檐下地下情人",
                            "dom": "u",
                            "tension": 0.96,
                            "s": 2,
                            "tags": [
                                {"dim": "social", "label": "师生", "dir": "t2s", "vis": "pub"},
                                {"dim": "kin", "label": "女友小姨", "dir": "t2s", "vis": "pub"},
                                {"dim": "bond", "label": "地下情人", "dir": "sym", "vis": "sec"},
                                {"dim": "thrill", "label": "师生禁忌", "dir": "sym", "vis": "sec"},
                                {"dim": "thrill", "label": "长辈背德", "dir": "sym", "vis": "sec"},
                            ],
                        },
                        {
                            "u": "林辰",
                            "v": "乔英子",
                            "kind": "romance",
                            "label": "正牌女友蒙在鼓里",
                            "pub_label": "同班正牌恋人",
                            "sec_label": "背着女友与长辈暗通",
                            "dom": "u",
                            "tension": 0.88,
                            "s": 3,
                            "tags": [
                                {"dim": "bond", "label": "正牌恋人", "dir": "sym", "vis": "pub"},
                                {"dim": "thrill", "label": "背着正宫", "dir": "s2t", "vis": "sec"},
                            ],
                        },
                    ],
                    "visuals": [],
                }
            return json.dumps(payload, ensure_ascii=False), {"duration_ms": 12, "kv_cache_hit": True}

        if purpose == "character_interaction":
            return (
                json.dumps(
                    {
                        "greeting": "（心虚地扶了扶细框眼镜，压低声音看了眼隔壁紧闭的房门）大白天的规矩点，别忘了在英子面前你还得叫我宋老师。",
                        "voice_print": {
                            "address_evolution": ["林辰同学 (第1幕)", "你这小冤家 (第2幕私下)"],
                            "catchphrase": "动辄拿高三纪律与长辈身份压人，句尾却底气发虚",
                            "micro_teller": "慌乱时会下意识推细框眼镜并反手确认门锁",
                            "soft_spot": "最怕隔壁背单词的乔英子半夜推开书房门撞破",
                        },
                        "canon_diff": {
                            "canon_baseline": "原剧高压紧绷、独自守着书香雅苑的单身严师",
                            "book_twist": "被租客林辰彻底破开心理防线，沦为一墙之隔偷偷留门的地下恋人",
                        },
                        "subjective_views": [
                            {
                                "partner_name": "林辰",
                                "first_person_view": "明明是住进家里备考的学生，偏偏每次被他堵在厨房料理台前，我连一句完整的训话都说不利索。",
                            },
                            {
                                "partner_name": "乔英子",
                                "first_person_view": "每次听见英子在早饭桌上夸林辰老实本分，我端着汤碗的手都在发烫，根本不敢接她的话。",
                            },
                        ],
                        "secret_diary": {
                            "carrier_title": "手机备忘录 · 凌晨 01:42（已移入最近删除）",
                            "content": "说好今晚一定把书房备用钥匙收回来的，可十一点半听见他在走廊放轻的脚步声，手还是鬼使神差地替他拨开了反锁扣……",
                        },
                        "micro_encounters": [
                            {
                                "key": "soup_probe",
                                "trigger_label": "在早饭桌上当着英子的面夸昨晚的燕窝汤甜",
                                "action_desc": "宋倩握着瓷勺的指尖猛地一颤，迅速在桌下轻踢了你一脚，耳根却一路红到了衣领。",
                                "spoken_line": "“吃你的早饭！高三学生哪来那么多废话，吃完把电磁感应卷子交上来！”",
                                "inner_os": "这小混蛋绝对是故意的！英子就坐在对面，他还敢提昨晚夜宵的事！",
                                "gauge_delta": {"defenses_broken": 8, "exposure_risk": 10},
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                {"duration_ms": 22, "kv_cache_hit": False},
            )

        if purpose == "companion_chat":
            return (
                json.dumps(
                    {
                        "action_desc": "宋倩慌忙后退半步抵在书柜边，抬手扶住差点滑落的细框眼镜。",
                        "spoken_line": "“别胡闹……隔壁灯还没灭呢，你先回自己屋去！”",
                        "inner_os": "嘴上撵他走，心口却跳得像要撞出嗓子眼了……",
                        "gauge_delta": {"defenses_broken": 7, "exposure_risk": 6},
                    },
                    ensure_ascii=False,
                ),
                {"duration_ms": 18, "kv_cache_hit": False},
            )

        return "{}", {"duration_ms": 5}


class PersonaV28Tests(unittest.TestCase):
    def _build_two_act_fixture(self, root: pathlib.Path):
        db = Db(root / "chuanshu.db")
        blobs = BlobStore(db, root / "数据")
        exts = ExtensionManager(db)
        llm = _MockV28LLM(root)

        novel_text = "\n".join(
            [
                "第一章 入住雅苑",
                "“住进书香雅苑就得守我的规矩，晚上十点后不许出屋！”宋倩扶着细框眼镜严厉立威。",
                "“宋老师放心，这套物理压轴卷我已经做完了。”林辰微笑递上满分答卷，乔英子在旁连声赞叹。",
                "宋倩看着工整无误的解题步骤暗自心惊，表面仍板着脸收起试卷。",
                "第二章 隔墙留门",
                "深夜十一点半乔英子熟睡后，宋倩悄悄端出保温燕窝汤，将隔音书房的黄铜锁扣留了一道缝。",
                "“你疯了……英子就在隔壁背单词，你先松手，门没反锁！”宋倩在厨房料理台前耳根通红地低声警告林辰。",
                "次日早饭桌上宋倩恢复金牌名师的冷肃面孔，桌下却心虚地避开乔英子的视线。",
            ]
        )
        sha = blobs.put_bytes(novel_text, "text/plain", "txt")
        lines = novel_text.split("\n")
        with db.write() as conn:
            conn.execute("INSERT INTO series(series_id, name) VALUES ('ser_0711', '欢喜影视书系')")
            conn.execute(
                """INSERT INTO works(work_id, series_id, title, work_kind, continuity_lane)
                   VALUES ('work_0711', 'ser_0711', '影视：邂逅王小米，成为宋倩房客', 'fanwork', 'parallel')"""
            )
            conn.execute(
                """INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, clean_sha256, char_count, line_count, chapter_count)
                   VALUES ('ed_0711', 'work_0711', '0711.txt', ?, ?, ?, ?, 2)""",
                (sha, sha, len(novel_text), len(lines)),
            )
            conn.execute("UPDATE works SET active_edition_id = 'ed_0711' WHERE work_id = 'work_0711'")
            conn.execute(
                """INSERT INTO chunks(chunk_id, edition_id, chunk_idx, act_no, line_start, line_end, char_count, slice_digest)
                   VALUES ('ck_0', 'ed_0711', 0, 1, 1, 4, 180, 'dig_0'),
                          ('ck_1', 'ed_0711', 1, 2, 5, 8, 200, 'dig_1')"""
            )

        recap_pipe = TwoTapRecapPipeline(db, blobs, exts, llm)
        recap_pipe.run_chunk_two_tap("ck_0")
        recap_pipe.run_chunk_two_tap("ck_1")
        with db.write() as conn:
            conn.execute("UPDATE chunks SET recap_state = 'approved' WHERE edition_id = 'ed_0711'")

        rel_pipe = RelationPipeline(db)
        rel_pipe.build_graph_from_approved_atoms("work_0711")

        calls_before_dossier = len(llm.calls)
        dossier_pipe = DossierArtPipeline(db, exts)
        dossier_pipe.build_dossiers_and_visual_specs("work_0711")
        # 铁律校验：跑批 dossier 阶段必须 0 次额外 LLM 调用（全馆跑批零额外耗时）
        self.assertEqual(len(llm.calls), calls_before_dossier, "dossier 批处理阶段不得触发任何额外 LLM 调用")
        return db, blobs, exts, llm, rel_pipe

    def test_anti_spoiler_mask_gauges_and_verbatim_quote_pointer(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db, _, _, _, _ = self._build_two_act_fixture(root)
            try:
                ctx = ApiRouterContext(root, db)

                # 1) 当读者仅读到第 1 片（chunk_idx=0，第 1 幕）时：严禁剧透第 2 幕的地下情人暗线！
                with db.write() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO reading_state(work_id, edition_id, last_chunk_idx) VALUES ('work_0711', 'ed_0711', 0)"
                    )
                persons_act1 = ctx.build_persons_for_work("work_0711")
                sq_act1 = next(p for p in persons_act1 if p["name"] == "宋倩")

                self.assertEqual(sq_act1["faction"], "春风中学", "faction 不得再误取 aliases[0]（宋老师）")
                self.assertFalse(sq_act1["mask"]["has_secret"], "第 1 幕尚未发生偷情，has_secret 必须为 False（防剧透）")
                self.assertEqual(sq_act1["mask"]["secret_persona"], "")
                self.assertEqual(len(sq_act1["act_timeline"]), 2)
                self.assertTrue(sq_act1["act_timeline"][1]["locked"], "第 2 幕时间轴在 chunk=0 时必须处于防剧透锁定态")
                self.assertTrue(any("十点后不许出屋" in q["verbatim"] for q in sq_act1["signature_quotes"]))
                self.assertFalse(any("英子就在隔壁" in q["verbatim"] for q in sq_act1["signature_quotes"]))

                # 2) 当阅读进度推进至第 2 片（chunk_idx=1，第 2 幕）时：自动解锁双面撕裂卡、破防值跃升与跨幕反转！
                persons_act2 = ctx.build_persons_for_work("work_0711", spoiler_chunk_cap=1, preview_all=True)
                sq_act2 = next(p for p in persons_act2 if p["name"] == "宋倩")

                self.assertEqual(sq_act2["faction"], "书香雅苑·春风中学")
                self.assertTrue(sq_act2["mask"]["has_secret"])
                self.assertIn("地下情人", sq_act2["mask"]["secret_persona"])
                self.assertFalse(sq_act2["act_timeline"][1]["locked"])
                self.assertTrue(any("英子就在隔壁背单词" in q["verbatim"] for q in sq_act2["signature_quotes"]))

                broken_act1 = next(g["pct"] for g in sq_act1["thrill_gauges"] if g["key"] == "defenses_broken")
                broken_act2 = next(g["pct"] for g in sq_act2["thrill_gauges"] if g["key"] == "defenses_broken")
                self.assertGreater(broken_act2, broken_act1 + 25, "进入第 2 幕背德沦陷后，心理防线破防值应显著跃升")

                mc_orbit = next(o for o in sq_act2["orbit_views"] if o["partner_name"] == "林辰")
                self.assertEqual(mc_orbit["secret_rel"], "屋檐下地下情人")
                self.assertTrue(bool(mc_orbit["flipped_from"]), "跨幕关系应识别出从严苛师生到地下情人的反转")
            finally:
                db.close()

    def test_on_demand_soul_pack_caching_and_micro_theater_turn(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db, _, exts, llm, rel_pipe = self._build_two_act_fixture(root)
            try:
                conn = db.read_conn()
                sq_ent = conn.execute("SELECT * FROM entities WHERE work_id = 'work_0711' AND name = '宋倩'").fetchone()
                rel_payload = rel_pipe.get_relations_payload("work_0711")

                # 首次点开角色：按需调用 1 次 author_character_profile (12B) 并落库缓存
                before_cnt = len(llm.calls)
                res1 = generate_soul_pack_on_demand(
                    root,
                    db,
                    exts,
                    llm,
                    rel_payload,
                    work_id="work_0711",
                    entity_id=sq_ent["entity_id"],
                    spoiler_chunk_cap=1,
                    preview_all=True,
                    force=False,
                )
                self.assertTrue(res1["ok"])
                self.assertFalse(res1["cached"])
                self.assertTrue(res1["llm_called"])
                self.assertEqual(len(llm.calls), before_cnt + 1)
                self.assertEqual(llm.calls[-1]["purpose"], "character_interaction")

                # 二次点开同一角色同一幕：直接命中 SQLite 缓存，0 次 LLM 调用！
                res2 = generate_soul_pack_on_demand(
                    root,
                    db,
                    exts,
                    llm,
                    rel_payload,
                    work_id="work_0711",
                    entity_id=sq_ent["entity_id"],
                    spoiler_chunk_cap=1,
                    preview_all=True,
                    force=False,
                )
                self.assertTrue(res2["cached"])
                self.assertFalse(res2["llm_called"])
                self.assertEqual(len(llm.calls), before_cnt + 1)

                # 验证序列化后角色页获得完整 12B 灵魂包（手札 + 第一人称锐评 + 情境试探）
                ctx = ApiRouterContext(root, db)
                sq_full = next(p for p in ctx.build_persons_for_work("work_0711", spoiler_chunk_cap=1, preview_all=True) if p["name"] == "宋倩")
                self.assertEqual(sq_full["soul_state"], "ready")
                self.assertIn("宋老师", sq_full["greeting"])
                self.assertTrue(any("最近删除" in d.get("carrier_title", "") for d in sq_full["secret_diaries"] if not d.get("locked")))
                self.assertEqual(sq_full["micro_encounters"][0]["key"], "soup_probe")
                yingzi_view = next(o for o in sq_full["orbit_views"] if o["partner_name"] == "乔英子")
                self.assertIn("端着汤碗的手都在发烫", yingzi_view["first_person_view"])

                # 验证内嵌式小说风自由追问微剧场
                turn_res = run_micro_encounter_turn(
                    root,
                    db,
                    exts,
                    llm,
                    rel_payload,
                    work_id="work_0711",
                    entity_id=sq_ent["entity_id"],
                    user_action="伸手替她扶正滑落的细框眼镜",
                    spoiler_chunk_cap=1,
                    preview_all=True,
                )
                self.assertTrue(turn_res["ok"])
                self.assertIn("细框眼镜", turn_res["reaction"]["action_desc"])
                self.assertIn("隔壁灯还没灭", turn_res["reaction"]["spoken_line"])
                self.assertGreater(turn_res["reaction"]["gauge_delta"]["defenses_broken"], 0)
            finally:
                db.close()


    def test_http_dispatch_persons_soul_pack_and_micro_turn_endpoints(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db, _, _, llm, _ = self._build_two_act_fixture(root)
            try:
                ctx = ApiRouterContext(root, db)
                ctx.llm = llm
                res_act1 = ctx.dispatch_json("GET", "/api/v2/works/work_0711/persons", {"spoiler_chunk_cap": ["0"]}, {})
                sq1 = next(x for x in res_act1["items"] if x["name"] == "宋倩")
                self.assertFalse(sq1["mask"]["has_secret"])
                with db.write() as conn:
                    conn.execute("UPDATE reading_state SET last_chunk_idx = 0 WHERE work_id = 'work_0711'")
                standard = ctx.dispatch_json("GET", "/api/v2/works/work_0711/persons", {"spoiler_chunk_cap": ["99"]}, {})
                limited = next(x for x in standard["items"] if x["name"] == "宋倩")
                self.assertEqual(limited["spoiler_cap_chunk"], 0)
                self.assertFalse(limited["mask"]["has_secret"])

                res_act2 = ctx.dispatch_json("GET", "/api/v2/works/work_0711/persons", {"spoiler_chunk_cap": ["99"], "preview_all": ["1"]}, {})
                sq2 = next(x for x in res_act2["items"] if x["name"] == "宋倩")
                self.assertTrue(sq2["mask"]["has_secret"])
                eid = sq2["entity_id"]

                sp_res = ctx.dispatch_json(
                    "POST",
                    f"/api/v2/works/work_0711/persons/{eid}/soul-pack",
                    {},
                    {"spoiler_chunk_cap": 1, "preview_all": True, "force": False},
                )
                self.assertTrue(sp_res["ok"])
                self.assertEqual(sp_res["person"]["soul_state"], "ready")

                mt_res = ctx.dispatch_json(
                    "POST",
                    f"/api/v2/works/work_0711/persons/{eid}/micro-turn",
                    {},
                    {"spoiler_chunk_cap": 1, "preview_all": True, "action": "敲门交物理压轴卷", "history": []},
                )
                self.assertTrue(mt_res["ok"])
                self.assertIn("spoken_line", mt_res["reaction"])
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
