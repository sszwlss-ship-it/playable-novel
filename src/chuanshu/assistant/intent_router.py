"""自然语言「对话叮嘱捕捉器」与语义查库意图路由器（彻底解决 2.5 关键词分流听不懂人话的短板）.

核心能力：
1. 老板随便怎么唠嗑（一话多嘱咐、立书架规矩、交代近期口味忌口、要求简介标预警、前后改口、钦定孤本保护），
   均能在一次 GBNF 结构化推理（或离线高精度中文句法槽位提取器）中精准拆出多条 `CapturedDirectiveItem`；
2. 同时规划是否需要调用真实只读探针（`search_works` / `check_author_works` / `inspect_work_evidence` / `query_memory_fts`），
   把查到的真书、真作者、真原句喂给大模型，让大模型真正动手干活而不是只会报全馆有多少本书！
"""

from __future__ import annotations

import re
from typing import Any

from .memory_store import HierarchicalMemoryStore
from .schemas import (
    CHAT_TURN_PLAN_JSON_SCHEMA,
    CapturedDirectiveItem,
    ChatTurnPlan,
)
from .structured_llm import GroundedWorkspaceBriefBuilder, StructuredLLMClient

# 常见网文/文学流派词根，辅助离线/混合提取
GENRE_PATTERNS = re.compile(
    r"(系统流|凡人苟道流|凡人流|苟道流|无限流|古典仙侠|仙侠|奇幻魔法|玄幻|虐主文|虐主|虐文|刀子文|爽文|无敌流|签到流|重生文|同人文|家族史诗|群像文|都市职场)"
)

# 只有明确在“立长期规矩/偏好/避雷/专架/孤本保护”时，才允许进入叮嘱记忆入库。
RULE_MARKER_RE = re.compile(
    r"(记住|记牢|立个?规矩|定个?规矩|以后|今后|往后|一律|凡是|馆规|口味|偏好|爱吃|爱看|喜欢看|"
    r"看腻|看腻了|不想看|不爱看|别推|少推|避雷|忌口|雷点|孤本|绝版|特藏|预警|标出来|标一下|标注|"
    r"单独排|单开|专架|专区)"
)
# 明确的当场执行口令：同时出现时必须先干活，不能被“记规矩”吞掉。
EXEC_CUE_RE = re.compile(
    r"(现在|立刻|立即|马上|开始|执行|动手|去办|帮我|给我|做一[轮次遍下]|run_[a-z_]+|"
    r"不要只|别只|直接|先给我|排上|排入|启动|开跑|干起来|拉起来|跑起来)"
)

# 明确祈使动作：出现这些词时才允许把带问号的句子判成写操作；只读咨询一律走认知层。
STRONG_IMPERATIVE_RE = re.compile(
    r"(?:帮我(?!看看|看下|看一下|分析|判断|想想|参谋|查查|查一下)|帮忙(?!看看|查查)|请(?:你)?(?:把|将|帮|给)|"
    r"立刻|马上|直接执行|执行(?:一下)?|现在开始|开始(?:全馆|一轮|巡检|值班|轮班|自检|诊断|跑|归并|合并|整理|生成|执行)|把《|将《|给《|"
    r"重跑|重新跑|重新生成|重试|暂停|恢复队列|切换|删掉|删除|移入回收站|改为|改成|排入|排上|补排|"
    r"拆分为|新增|新建|导入|扫描)"
)
# 只读咨询问句：含“有哪些/进度/怎么样/吗？”等，且没有明确祈使动作时，禁止路由到写工具。
CONSULTATION_QUESTION_RE = re.compile(
    r"(?:[?？]\s*$|[吗呢]\s*[。.!！]?$|^(?:为什么|为啥|怎么|如何|什么|啥|哪|谁|现在|目前|图书馆|馆长|"
    r"下一步|接下来|能|可以|是不是|有没有|有哪些|哪本|哪几|多少|几本|是否|告诉我)|"
    r"(?:有哪些|哪些|有多少|几本|几部|怎么样|为什么|为啥|在跑什么|在做什么|什么情况|进度|"
    r"讲了什么|讲的什么|讲什么|是什么|有什么|有没有|是否|能不能|可不可以|在哪里|在哪))"
)


def is_readonly_consultation(msg: str) -> bool:
    """确定性判断“只读咨询/问进度/问有哪些”类问句，避免被关键词误判成执行写操作."""
    text = str(msg or "").strip()
    if not text:
        return False
    if STRONG_IMPERATIVE_RE.search(text):
        return False
    return bool(CONSULTATION_QUESTION_RE.search(text))


class ConversationalDirectiveCatcher:
    """日常对话叮嘱捕捉与语义意图规划器（在线 35B GBNF 结构化 + 离线中文多子句槽位解析双保险）."""

    def __init__(
        self,
        *,
        memory: HierarchicalMemoryStore,
        structured_llm: StructuredLLMClient,
        brief_builder: GroundedWorkspaceBriefBuilder,
        shared_system_prefix: str,
    ) -> None:
        self.memory = memory
        self.sllm = structured_llm
        self.brief_builder = brief_builder
        self.shared_prefix = shared_system_prefix

    # ==================== 高精度中文多子句叮嘱解析器（既做离线引擎，也做 35B 漏提兜底合并器） ====================

    def extract_directives_deterministic(
        self,
        msg: str,
        focus_work_id: str | None = None,
        focus_work_title: str = "",
    ) -> list[CapturedDirectiveItem]:
        text = (msg or "").strip()
        if not text:
            return []

        directives: list[CapturedDirectiveItem] = []

        # 1. 作者专属书架规矩（例如：「记住以后凡是辰东的书都单独排一列」「把猫腻的作品单开一排书架」）
        for m_au in re.finditer(
            r"(?:凡是|以后|把|将)?\s*([\u4e00-\u9fffA-Za-z·]{2,10}?)\s*(?:写的|的书|的作品|的小说)[^，。；\n]{0,14}?(?:单独排|单开一?[排列排架]|单独建架|单列一排|专设一列)",
            text,
        ):
            author_name = re.sub(r"^(?:记住|以后|凡是|所有|全部)+", "", m_au.group(1)).strip()
            if len(author_name) >= 2:
                directives.append(
                    CapturedDirectiveItem(
                        kind="shelf_rule",
                        scope="global",
                        summary=f"凡是作者「{author_name}」的藏书一律单独排入「{author_name}专区」书架列",
                        importance_score=10,
                        pin_golden=True,
                        dedicated_author_shelf=author_name,
                    )
                )

        # 2. 孤本/残卷最高保护锁（例如：「这本残卷是绝版孤本，千万别拿网上的精校版覆盖它」）
        if re.search(r"(?:孤本|绝版|特藏|手校本)", text) or (
            re.search(r"(?:千万别|不准|禁止|不要|别拿)", text) and re.search(r"(?:覆盖|替换|吞掉|合并掉)", text)
        ):
            book_label = f"《{focus_work_title}》" if focus_work_title else "当前指定藏书"
            directives.append(
                CapturedDirectiveItem(
                    kind="book_protection",
                    scope="work" if focus_work_id else "global",
                    target_work_id=focus_work_id or "",
                    summary=f"{book_label}列为绝版孤本最高保护：严禁被任何精校版/外部版本覆盖或吸收",
                    importance_score=10,
                    pin_golden=True,
                    lock_orphan_edition=True,
                )
            )

        # 3. 简介/导语排雷标注规矩（例如：「遇到虐文在简介里给我标出来」「有刀子的书在导语标一下」）
        m_warn = re.search(
            r"(?:遇到|碰到|发现|若有)\s*([\u4e00-\u9fff]{0,6}?(?:虐主文|虐文|虐主|刀子|悲剧|毒点|后宫|太监)[\u4e00-\u9fff]{0,3})[^，。；\n]{0,16}?(?:简介|导语|摘要|卡片)[^，。；\n]{0,12}?(?:标出来|标注|注明|写明|提醒|标一下)",
            text,
        )
        if m_warn:
            w_kw = m_warn.group(1).strip()
            core_kw = "虐主" if "虐" in w_kw else w_kw.rstrip("文的书")
            badge = f"【{core_kw}预警】"
            directives.append(
                CapturedDirectiveItem(
                    kind="dislike_or_warning",
                    scope="global",
                    summary=f"馆员维护简介（导语）时若检出「{w_kw}」情节倾向，必须在导语开头醒目标注{badge}",
                    importance_score=9,
                    pin_golden=True,
                    disliked_genre_add=w_kw if any(x in text for x in ("不想看", "不爱看", "避雷", "少推")) else "",
                    logline_warning_keyword=core_kw,
                    logline_warning_badge=badge,
                )
            )

        # 4. 前后改口与口味反转（例如：「以前爱看系统流，现在系统流看腻了少推，改看凡人苟道流」）
        clauses = [c.strip() for c in re.split(r"[，。；！？,\n]+", text) if c.strip()]
        already_warned_kw = {d.logline_warning_keyword for d in directives if d.logline_warning_keyword}

        for cl in clauses:
            # 识别看腻/不想看/少推
            m_tired = re.search(
                r"(?:最近|现在|以后)?(?:不想看|不爱看|别推|少推|看腻了|腻了|讨厌)\s*([\u4e00-\u9fff]{2,8}?(?:流|文))|"
                r"([\u4e00-\u9fff]{2,8}?(?:流|文))\s*(?:看腻了|腻了|少推|别推|不想看了?)",
                cl,
            )
            if m_tired:
                g_old = (m_tired.group(1) or m_tired.group(2) or "").strip()
                g_old = re.sub(r"^(?:最近|现在|以后|我)+", "", g_old)
                if g_old and g_old.rstrip("文") not in already_warned_kw:
                    is_reversal = bool(re.search(r"(?:看腻|腻了|以前|过去|原来|改口|不再)", text)) or (
                        g_old in self.memory.get_boss_policy().preferred_genres
                    )
                    directives.append(
                        CapturedDirectiveItem(
                            kind="preference_reversal" if is_reversal else "dislike_or_warning",
                            scope="global",
                            summary=f"近期忌口/少推「{g_old}」（{'口味已改口，作废旧偏好' if is_reversal else '记入避雷清单'}）",
                            importance_score=9,
                            pin_golden=is_reversal,
                            disliked_genre_add=g_old,
                            supersede_old_genre=g_old if is_reversal else "",
                        )
                    )
                elif g_old and directives:
                    # 补充进刚识别到的简介预警条目的 disliked_genre_add
                    for d in directives:
                        if d.logline_warning_keyword and not d.disliked_genre_add:
                            d.disliked_genre_add = g_old

            # 识别正面喜爱口味（排除「以前爱看XX」这类回忆旧口味的子句！）
            if not re.search(r"(?:以前|过去|早年|原来|曾经|不想|不爱|腻了|少推|别推)", cl):
                m_like = re.search(
                    r"(?:最近|现在|平时|一直)?(?:爱看|喜欢看|想看|偏爱|改看|多推点?)\s*([\u4e00-\u9fff]{2,8}?(?:流|文|仙侠|史诗|奇幻|群像))",
                    cl,
                )
                if m_like:
                    g_new = m_like.group(1).strip()
                    directives.append(
                        CapturedDirectiveItem(
                            kind="taste_preference",
                            scope="global",
                            summary=f"老板近期偏爱「{g_new}」，推荐与排架优先照顾",
                            importance_score=8,
                            pin_golden=False,
                            preferred_genre_add=g_new,
                        )
                    )

        # 5. 通用显式立规矩兜底（例如：「馆长记住：以后所有番外标题都保留原作者后缀」）
        if not directives and re.search(r"(?:记住|立个规矩|定个规矩|以后凡是|以后一律|交代你|嘱咐你|千万记住)", text):
            clean_rule = re.sub(r"^(?:馆长|馆员)?[，,:\s]*(?:你给我)?(?:千万)?(?:记住|听好)[：:，,\s]*", "", text).strip()
            if len(clean_rule) >= 4:
                directives.append(
                    CapturedDirectiveItem(
                        kind="general_rule",
                        scope="global",
                        summary=clean_rule[:64],
                        importance_score=9,
                        pin_golden=True,
                    )
                )

        return directives

    # ==================== 传统明确运维指令识别 + 开放语义问答识别 ====================

    def _match_operational_intent(self, role: str, msg: str) -> tuple[str, str, str] | None:
        """明确的可执行馆务口令；先于“记规矩”判断，避免执行类请求被写进记忆还谎称已办。"""
        q = msg.lower()
        if any(k in msg for k in ("做梦", "梦境筛选", "筛记忆", "清理流水账", "整理梦境", "夜间整理")):
            return "run_dream_consolidation", "none", ""
        if any(k in msg for k in ("述职", "老板简报", "定时报告", "轮班", "值班", "跑一班", "交报告", "run_autonomous_shift")):
            return "run_shift_and_report", "none", ""
        if any(k in msg for k in ("巡查", "巡检", "派任务", "派单", "派给馆员", "全面检查", "运转")) or (
            role == "steward"
            and "馆员" in msg
            and any(k in msg for k in ("派", "巡", "排上", "找活", "干活"))
        ):
            return "patrol_and_dispatch", "none", ""
        if any(k in msg for k in ("路障", "拦着", "卡点", "什么影响", "求援", "瓶颈", "环境自检", "自检", "体检", "健康检查", "诊断", "医生", "doctor")):
            return "diagnose_bottlenecks", "none", ""
        if any(k in msg for k in ("记忆卡", "户口本", "病历卡", "馆规", "记了什么", "永久金句")):
            return "inspect_memories", "query_memory_fts", msg[:24]
        if any(k in msg for k in ("信箱", "公文", "馆员回信", "交流记录")):
            return "inspect_mailbox", "none", ""
        if any(k in msg for k in ("合并别名", "外号合并", "角色分身", "人物消歧")):
            return "merge_aliases_scan", "none", ""
        if any(k in msg for k in ("增补核心出场角色", "添加角色", "增补角色", "加入名册")):
            return "add_person", "none", ""
        if re.search(r"(?:人物小传|人物档案|人物资料|生图提示词|立绘提示词|角色档案)", msg):
            return "author_character_profile", "none", ""
        if re.search(r"(?:所有|全部|全馆|没标签|无标签|缺标签).*(?:标签|打标|补标签)", msg):
            return "enqueue_missing_tags", "none", ""
        if any(k in msg for k in ("续写", "写书", "写一段", "写一章", "新章", "创作", "番外创作", "编一段")):
            return "author_continuation", "none", ""
        if any(k in msg for k in ("合并", "归并", "收纳", "重编组", "整理书系", "散书", "重复版本", "吸收")):
            return "merge_and_organize", "none", ""
        if any(k in msg for k in ("维护", "清洗书名", "补全导语", "修复数据", "修正元数据", "整理数据", "补齐作者")):
            return "maintain_metadata", "none", ""
        if any(k in msg for k in ("裂变", "拆分子分区", "臃肿", "动态书架")):
            return "split_shelf", "none", ""
        if any(k in msg for k in ("推荐", "意犹未尽", "同风味", "类似", "书单")):
            return "cross_book_recommend", "search_works", msg[:30]
        if any(k in msg for k in ("标签", "打标")):
            return "edit_tags", "none", ""
        if any(k in msg for k in ("改名", "修改书名", "改标题", "标题改为", "标题改成", "书名改为", "书名改成", "重命名为")):
            return "edit_work", "none", ""
        if any(k in msg for k in ("软删", "移入回收站", "删除这本")):
            return "delete_work", "none", ""
        if any(k in q for k in ("切模型", "切换模型", "换成", "gemma12b", "qwen35_9b", "qwen4_35b")) and any(
            k in q for k in ("模型", "切", "换", "gemma", "qwen")
        ):
            return "switch_model", "none", ""
        if any(k in msg for k in ("重试失败", "重试那几片", "重试任务")):
            return "retry_failed", "none", ""
        if "队列" in msg and any(k in msg for k in ("暂停", "恢复", "继续")):
            return "pause_or_resume", "none", ""
        if any(k in msg for k in ("释放显存", "玩游戏")):
            return "release_vram", "none", ""
        if any(k in msg for k in ("排上", "排入", "跑完", "补缺", "排任务", "开始跑", "补上", "找活")):
            return "enqueue_missing", "none", ""
        return None

    def classify_action_intent_deterministic(self, role: str, msg: str, has_directives: bool) -> tuple[str, str, str]:
        """返回 (primary_intent, probe_tool, probe_query)."""
        # 只读咨询优先于关键词动作匹配：如“有哪些重复版本？”“后台在跑什么进度？”绝不能落到写工具。
        if not has_directives and is_readonly_consultation(msg):
            if "《" in msg or any(k in msg for k in ("有没有", "有哪些", "哪本", "找书", "查书")):
                probe = "inspect_work_evidence" if "《" in msg and any(k in msg for k in ("讲了什么", "内容", "缺章")) else "search_works"
                return "search_or_qa_library", probe, msg[:40]
            return "library_summary", "none", ""
        op = self._match_operational_intent(role, msg)
        hard_rule = bool(RULE_MARKER_RE.search(msg))
        exec_cue = bool(EXEC_CUE_RE.search(msg))
        # 执行口令（尤其带“现在/开始/立刻/帮我/run_xxx/不要只记录规则”）优先于误触发的叮嘱捕捉。
        if op is not None and not (has_directives and hard_rule and not exec_cue):
            return op
        if has_directives:
            # 若包含作者专属书架叮嘱，顺带调 check_author_works 探针看看馆里有没有该作者的书！
            m_au = re.search(r"(?:凡是|把)([\u4e00-\u9fffA-Za-z·]{2,8}?)(?:的书|的作品)", msg)
            if m_au:
                return "directive_or_memory_chat", "check_author_works", m_au.group(1).strip()
            return "directive_or_memory_chat", "none", ""

        # 新增：自然语言找书/查角色/问某本书细节 -> 调 search_works 或 inspect_work_evidence 真查库！
        if any(
            k in msg
            for k in ("有没有", "有哪些", "哪本", "找一下", "查查", "查一下", "谁写的", "主角是", "讲了什么", "什么内容", "缺不缺章")
        ):
            probe = "inspect_work_evidence" if ("缺章" in msg or "讲了什么" in msg or "这本" in msg) else "search_works"
            return "search_or_qa_library", probe, msg[:40]

        return "library_summary", "none", ""

    # ==================== 主规划入口（融合 35B 结构化语义路由与确定性护栏） ====================

    ACTION_HINT_RE = re.compile(
        r"(?:帮我|帮忙|给我|把|将|执行|开始|启动|暂停|恢复|重试|切换|换成|改成|改为|删除|删掉|移入|"
        r"合并|归并|整理|清洗|修复|补齐|补全|补上|排入|排上|排队|巡检|巡查|自检|诊断|生成|续写|"
        r"创建|新建|添加|增补|拆|清理|归档|上传|导入|扫描|检查|回执|交报告|简报)"
    )

    def _looks_like_action(self, msg: str) -> bool:
        return bool(self.ACTION_HINT_RE.search(msg or ""))

    def plan_turn(
        self,
        *,
        role: str,
        msg: str,
        focus_work_id: str | None = None,
        focus_work_title: str = "",
        recent_history: list[dict[str, str]] | None = None,
    ) -> tuple[ChatTurnPlan, dict[str, Any]]:
        brief = self.brief_builder.build_brief(user_message=msg, focus_work_id=focus_work_id)
        det_directives = self.extract_directives_deterministic(msg, focus_work_id=focus_work_id, focus_work_title=focus_work_title)
        det_intent, det_probe, det_q = self.classify_action_intent_deterministic(role, msg, has_directives=bool(det_directives))

        def build_deterministic_plan() -> ChatTurnPlan:
            confirm = ""
            if det_directives:
                joined = "；".join(f"({i}) {d.summary}" for i, d in enumerate(det_directives, 1))
                confirm = f"明白，已将你的吩咐记入记忆档案并立即照办：{joined}。"
            return ChatTurnPlan(
                primary_intent=det_intent,  # type: ignore[arg-type]
                probe_tool=det_probe,  # type: ignore[arg-type]
                probe_query=det_q,
                target_work_id=focus_work_id or "",
                captured_directives=det_directives,
                paraphrase_confirmation=confirm,
            )

        # 对于非常明确的运维短指令且不含任何老板立规矩/口味描述时，无需额外消耗一次 LLM 路由，零延迟直达
        explicit_fast_intents = {
            "run_shift_and_report", "run_dream_consolidation", "diagnose_bottlenecks",
            "inspect_memories", "inspect_mailbox", "merge_aliases_scan", "patrol_and_dispatch",
            "split_shelf", "merge_and_organize", "author_continuation", "maintain_metadata",
            "edit_tags", "edit_work", "add_person", "delete_work", "switch_model",
            "retry_failed", "pause_or_resume", "release_vram", "enqueue_missing",
            "cross_book_recommend", "search_or_qa_library", "author_character_profile", "enqueue_missing_tags",
        }
        if not det_directives and det_intent in explicit_fast_intents:
            return build_deterministic_plan(), brief
        # 只读咨询（问进度/问有哪些可归并等）直接走确定性只读计划，不让模型规划写动作。
        if not det_directives and is_readonly_consultation(msg):
            return build_deterministic_plan(), brief
        # 闲聊/开放对话：没有动作用词就不为“判断意图”单独调一次模型，直接进 L1 汇总对话（一次生成完成）
        if not det_directives and det_intent == "library_summary" and not self._looks_like_action(msg):
            return build_deterministic_plan(), brief

        # 当本地 35B 模型在线时，把真实馆藏快照 + 现行记忆喂给模型做深度语义意图与叮嘱抽取
        policy = self.memory.get_boss_policy()
        cases = self.memory.get_recent_decision_cases(limit=2)
        case_text = "\n".join(f"- {'批准' if c.get('approved') else '驳回'}：{str(c.get('title') or '')[:40]}，依据：{str(c.get('feedback') or '')[:56]}" for c in cases)
        history_lines = "\n".join(
            f"- {item.get('role', 'user')}: {str(item.get('content') or '')[:220]}"
            for item in (recent_history or [])[-4:]
            if str(item.get('content') or '').strip()
        )
        plan_prompt = (
            f"{brief['prompt_block']}\n"
            f"{policy.render_compact_card(max_chars=220)}\n"
            f"【裁决参考】{case_text or '无'}\n"
            f"【最近对话】{history_lines or '无'}\n"
            f"【老板当前原话】{msg}\n\n"
            "【对话叮嘱捕捉与路由工牌】请分析老板这句话并严格输出 JSON：\n"
            "1. 若老板在随口交代规矩、书架排法、口味偏好、避雷预警（如遇到虐文在简介标出）、前后改口（如看腻某流派）、或保护孤本，必须设 primary_intent='directive_or_memory_chat'，将每项叮嘱逐条拆入 captured_directives，并在 paraphrase_confirmation 用得体简明的馆长口吻复述确认；\n"
            "2. 若老板在询问馆藏某类书/某作者/某角色，设 primary_intent='search_or_qa_library' 并选择 probe_tool（search_works / check_author_works / inspect_work_evidence）；\n"
            "3. target_work_id 只能从上方【关联候选藏书】真实 ID 中选填，若无匹配填 ''。"
            "4. 若需要查库或执行动作，填写 requested_tools，最多 3 项，每项为 {name,args}。只能使用这些工具名：library_summary、search_library_works、list_works、find_missing、list_tasks、get_scheduler_status、get_work_detail、get_failed_chunks、run_doctor、list_models、patrol_library_health、enqueue_task、enqueue_missing_stages、retry_failed、pause_or_resume_queue、run_autonomous_shift、run_dream_cycle、switch_model、release_vram。"
            "5. L1 只读工具可以连续调用，L2 只能生成确认卡，禁止把 L3 写库动作放入 requested_tools。"
        )

        valid_wids = brief["valid_work_ids"]

        def _validate_plan(p: ChatTurnPlan) -> str | None:
            if p.target_work_id and p.target_work_id not in valid_wids:
                return f"target_work_id '{p.target_work_id}' 不在真实馆藏候选列表中，请填真实 work_id 或空字符串 ''"
            for cd in p.captured_directives:
                if cd.target_work_id and cd.target_work_id not in valid_wids:
                    return f"captured_directives.target_work_id '{cd.target_work_id}' 非真实馆藏 ID"
            return None

        llm_plan, _ = self.sllm.generate_structured(
            system_prompt=self.shared_prefix,
            user_prompt=plan_prompt,
            response_model=ChatTurnPlan,
            json_schema=CHAT_TURN_PLAN_JSON_SCHEMA,
            purpose="chat_intent_and_directive_catcher",
            target=role,
            temperature=0.1,
            max_tokens=560,
            validator_fn=_validate_plan,
            fallback_fn=build_deterministic_plan,
            max_reasks=1,
        )

        # 防呆护栏：模型容易把“帮我巡检/自主值班/写小传”这类执行请求误抽成老板规矩。
        # 只有消息本身带明确长期规矩/偏好/孤本标记（或确定性句法器抓到槽位）才允许写入记忆；
        # 明确执行口令且无规矩标记时，清空模型臆造的 captured_directives。
        hard_rule = bool(RULE_MARKER_RE.search(msg)) or bool(det_directives)
        exec_cue = bool(EXEC_CUE_RE.search(msg))
        if not hard_rule or (exec_cue and not RULE_MARKER_RE.search(msg)):
            if llm_plan.captured_directives:
                llm_plan.captured_directives = []
                llm_plan.paraphrase_confirmation = ""
                if llm_plan.primary_intent == "directive_or_memory_chat":
                    llm_plan.primary_intent = det_intent  # type: ignore[assignment]

        # 确定性找书/问内容意图优先，避免被模型改写成泛泛汇总。
        if det_intent == "search_or_qa_library":
            llm_plan.primary_intent = "search_or_qa_library"
            if det_probe and det_probe != "none":
                llm_plan.probe_tool = det_probe  # type: ignore[assignment]
                llm_plan.probe_query = det_q

        # 融合保障：若确定性句法器抓到了明确的结构化槽位（如作者专属架、简介预警徽章、孤本锁），补齐本地模型可能漏填的槽位字段
        if det_directives:
            existing_kinds = {d.kind for d in llm_plan.captured_directives}
            for dd in det_directives:
                if dd.kind not in existing_kinds:
                    llm_plan.captured_directives.append(dd)
                else:
                    for ld in llm_plan.captured_directives:
                        if ld.kind == dd.kind:
                            if dd.dedicated_author_shelf and not ld.dedicated_author_shelf:
                                ld.dedicated_author_shelf = dd.dedicated_author_shelf
                            if dd.logline_warning_keyword and not ld.logline_warning_keyword:
                                ld.logline_warning_keyword = dd.logline_warning_keyword
                                ld.logline_warning_badge = dd.logline_warning_badge
                            if dd.supersede_old_genre and not ld.supersede_old_genre:
                                ld.supersede_old_genre = dd.supersede_old_genre
                            if dd.lock_orphan_edition:
                                ld.lock_orphan_edition = True
            if llm_plan.primary_intent == "library_summary":
                llm_plan.primary_intent = "directive_or_memory_chat"
            if not llm_plan.paraphrase_confirmation.strip():
                joined = "；".join(f"({i}) {d.summary}" for i, d in enumerate(llm_plan.captured_directives, 1))
                llm_plan.paraphrase_confirmation = f"明白，已将你的嘱咐收进记忆筐并置顶生效：{joined}。"

        return llm_plan, brief
