"""角色策略：四角色专属工具箱、老板亲自操作红线与老板最高权限保护.

新规则（取代原 L1/L2/L3 逐级审批）：
- 角色在自己的专属工具箱内可以自主执行，不再逐条弹确认卡或审批提案；
- 「删除作品」「续写」是老板亲自操作的红线，任何角色都不得执行，只能向老板报告；
- 老板亲手锁定或确认过的内容属于最高权限，角色不得覆盖，发现冲突只报告不改动。
"""

from __future__ import annotations

import json
from typing import Any

from ..ids import new_id
from ..storage.db import Db, utc_now_iso

ROLE_LABELS: dict[str, str] = {
    "steward": "馆长",
    "classifier": "分类馆员",
    "writer": "写作馆员",
    "companion": "伴读馆员",
}

# 必须由老板亲自操作的工具：角色不能执行、也不能生成可执行提案
USER_ONLY_TOOLS: dict[str, str] = {
    "delete_work": "删除作品",
    "author_continuation": "续写正文",
}

# 每个角色可以自主使用的专属工具箱（按职责收窄，避免拿到不该拿的工具）
ROLE_TOOLBOX: dict[str, frozenset[str]] = {
    "steward": frozenset({
        "session_search",
        "read_chapter_window",
        # 只读：全馆总览、任务、模型、健康与记忆
        "library_summary",
        "search_library_works",
        "capture_chat_directive",
        "patrol_library_health",
        "get_boss_periodic_report",
        "get_scoped_memory_cards",
        "list_agent_mailbox",
        "diagnose_bottlenecks",
        "list_works",
        "find_missing",
        "list_tasks",
        "get_scheduler_status",
        "get_work_detail",
        "get_failed_chunks",
        "run_doctor",
        "list_models",
        # 运维：巡检、排程、队列、模型、做梦
        "run_autonomous_shift",
        "run_dream_cycle",
        "batch_approve_high_drafts",
        "enqueue_task",
        "enqueue_missing_stages",
        "dispatch_librarian_patrol_plan",
        "retry_failed",
        "cancel_task",
        "pause_or_resume_queue",
        "flush_comfy_wave",
        "switch_model",
        "release_vram",
        # 馆务编排：馆长可牵头收纳、维护与人物档案
        "edit_work",
        "maintain_library_metadata",
        "relink_work_to_family",
        "batch_merge_aliases",
        "edit_tags",
        "split_shelf",
        "merge_editions",
        "consolidate_series",
        "merge_aliases",
        "add_person",
        "edit_recap",
        "author_character_profile",
    }),
    "classifier": frozenset({
        "session_search",
        "read_chapter_window",
        "search_library_works",
        "list_works",
        "get_work_detail",
        "get_scoped_memory_cards",
        "diagnose_bottlenecks",
        "maintain_library_metadata",
        "relink_work_to_family",
        "batch_merge_aliases",
        "merge_editions",
        "consolidate_series",
        "edit_tags",
        "split_shelf",
        "merge_aliases",
        "edit_work",
        "add_person",
    }),
    "writer": frozenset({
        "session_search",
        "read_chapter_window",
        "search_library_works",
        "list_works",
        "get_work_detail",
        "get_scoped_memory_cards",
        "author_character_profile",
        "edit_recap",
        "add_person",
        "merge_aliases",
    }),
    "companion": frozenset(),
}


def role_label(role: str) -> str:
    return ROLE_LABELS.get(str(role or ""), "馆员")


def is_user_only_tool(tool_name: str) -> bool:
    return str(tool_name or "") in USER_ONLY_TOOLS


def tool_allowed_for_role(role: str, tool_name: str) -> bool:
    name = str(tool_name or "")
    if not name or name in USER_ONLY_TOOLS:
        return False
    if role == "companion":
        return False
    return name in ROLE_TOOLBOX.get(str(role or "steward"), frozenset())


def toolbox_summary(role: str) -> str:
    """给认知层提示词用的一行角色工具箱说明."""
    names = sorted(ROLE_TOOLBOX.get(role, frozenset()))
    pretty = "、".join(names) if names else "无写库工具（只读防剧透）"
    return f"{role_label(role)}专属工具箱：{pretty}。老板亲自操作红线：删除作品、续写正文（不得执行，只能报告）。"


def _locked_fields(memory: Any, work_id: str | None) -> set[str]:
    if not work_id or memory is None:
        return set()
    try:
        return set(memory.get_human_locked_work_fields(str(work_id)))
    except Exception:
        return set()


def _orphan_protected(memory: Any, work_id: str | None) -> bool:
    if not work_id or memory is None:
        return False
    try:
        return bool(memory.is_orphan_protected(str(work_id)))
    except Exception:
        return False


def check_user_protection(
    db: Db,
    memory: Any,
    tool_name: str,
    args: dict[str, Any] | None,
) -> str:
    """校验动作是否会覆盖老板最高权限；返回空串表示允许，否则返回拒绝原因."""
    act = str(tool_name or "")
    a = dict(args or {})

    if act in USER_ONLY_TOOLS:
        return f"「{USER_ONLY_TOOLS[act]}」是老板亲自操作的红线，角色不能执行"

    if act == "edit_work":
        wid = str(a.get("work_id") or "")
        if not wid:
            return ""
        locked = _locked_fields(memory, wid)
        target_fields = {k for k in ("title", "author", "logline", "tags") if k in a}
        hit = sorted(locked & target_fields)
        if hit:
            return f"《{wid}》的字段 {', '.join(hit)} 是老板亲手锁定的最高权限内容，角色不能覆盖"
        if _orphan_protected(memory, wid) and target_fields:
            return f"《{wid}》是老板锁定的绝版孤本，角色不能修改其核心字段"
        return ""

    if act == "edit_tags":
        wid = str(a.get("work_id") or "")
        if wid and memory is not None:
            if "tags" in _locked_fields(memory, wid):
                return f"《{wid}》的标签由老板亲手确定并锁定，角色不能覆盖"
        if wid:
            row = db.read_conn().execute(
                """SELECT 1 FROM extension_values
                   WHERE target_kind = 'work' AND target_id = ? AND ext_key = 'work.tags'
                     AND sub_key = 'taxonomy' AND time_slice = 'all' AND is_active = 1 AND source_layer = 'human'
                   LIMIT 1""",
                (wid,),
            ).fetchone()
            if row:
                return f"《{wid}》的标签属于老板人工录入，角色不能覆盖"
        return ""

    if act == "edit_recap":
        cid = str(a.get("chunk_id") or "")
        if cid:
            row = db.read_conn().execute(
                "SELECT review_source, recap_state, edition_id, chunk_idx FROM chunks WHERE chunk_id = ?",
                (cid,),
            ).fetchone()
            if row is not None:
                if str(row["review_source"] or "") == "human_approved":
                    return "该片脉络是老板亲自确认的版本，角色不能改写"
                human_rev = db.read_conn().execute(
                    "SELECT 1 FROM chunk_revisions WHERE chunk_id = ? AND created_by = 'human' LIMIT 1",
                    (cid,),
                ).fetchone()
                if human_rev:
                    return "该片脉络存在老板人工修订稿，角色不能覆盖"
                w_row = db.read_conn().execute(
                    "SELECT work_id FROM editions WHERE edition_id = ?",
                    (row["edition_id"],),
                ).fetchone()
                wid = str(w_row["work_id"]) if w_row else ""
                if wid and _orphan_protected(memory, wid):
                    return f"《{wid}》是老板锁定的绝版孤本，角色不能改写其已确认脉络"
        return ""

    if act == "add_person":
        wid = str(a.get("work_id") or "")
        if wid and _orphan_protected(memory, wid):
            return f"《{wid}》是老板锁定的绝版孤本，角色不能改动其人物名册"
        return ""

    if act in ("merge_aliases", "batch_merge_aliases"):
        eids: list[str] = []
        if act == "merge_aliases":
            eids.append(str(a.get("canonical_entity_id") or ""))
        else:
            for it in a.get("items") or []:
                if isinstance(it, dict):
                    eids.append(str(it.get("canonical_entity_id") or ""))
                    eids.append(str(it.get("duplicate_entity_id") or ""))
        eids = [e for e in eids if e]
        if eids:
            q_marks = ",".join("?" for _ in eids)
            rows = db.read_conn().execute(
                f"SELECT entity_id, source_layer FROM entities WHERE entity_id IN ({q_marks})",
                eids,
            ).fetchall()
            human_ent = [str(r["entity_id"]) for r in rows if str(r["source_layer"] or "") == "human"]
            if human_ent:
                return f"人物 {', '.join(human_ent[:3])} 是老板人工建档内容，角色不能合并或覆盖"
        return ""

    if act == "merge_editions":
        wids = [w for w in (str(a.get("source_work_id") or ""), str(a.get("target_work_id") or "")) if w]
        for wid in dict.fromkeys(wids):
            if _locked_fields(memory, wid):
                return f"《{wid}》存在老板最高权限锁定字段，角色不能把它作为版本合并的源或目标"
        return ""

    if act == "consolidate_series":
        # 批量收纳时由执行层逐项跳过老板锁定字段与孤本，不因个别受保护作品阻断整批
        return ""

    if act == "relink_work_to_family":
        wids = []
        for it in a.get("items") or []:
            if isinstance(it, dict):
                wids.append(str(it.get("work_id") or ""))
        for wid in wids:
            if wid and (_locked_fields(memory, wid) or _orphan_protected(memory, wid)):
                return f"《{wid}》受老板最高权限保护，角色不能重新归入其他书系"
        return ""

    if act == "maintain_library_metadata":
        # resolve 执行时会逐字段跳过老板锁定；这里仅拦截孤本整本修改
        for it in a.get("items") or []:
            if not isinstance(it, dict):
                continue
            wid = str(it.get("work_id") or "")
            if wid and _orphan_protected(memory, wid) and any(
                it.get(k) for k in ("fix_title", "fix_author", "fix_logline", "fix_tags")
            ):
                return f"《{wid}》是老板锁定的绝版孤本，角色不能批量修改其元数据"
        return ""

    return ""


def report_to_boss(
    db: Db,
    role: str,
    title: str,
    detail: str,
    *,
    work_id: str | None = None,
    level: str = "warning",
    category: str = "role_report",
) -> str:
    """角色向老板报告问题：写入 alerts 表，随馆长认知层「未处理提醒」和待办提醒展示."""
    lvl = level if level in ("info", "warning", "critical") else "warning"
    safe_work_id = work_id or None
    if safe_work_id:
        exists = db.read_conn().execute("SELECT 1 FROM works WHERE work_id = ?", (safe_work_id,)).fetchone()
        if not exists:
            safe_work_id = None
    alert_id = new_id("alert")
    with db.write() as conn:
        conn.execute(
            """INSERT INTO alerts(alert_id, level, category, work_id, title, detail, state, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 'open', ?)""",
            (alert_id, lvl, category, safe_work_id, str(title)[:160], str(detail)[:1200], utc_now_iso()),
        )
    return alert_id


_FRIENDLY_ACTION_DONE: dict[str, str] = {
    "run_autonomous_shift": "已完成一轮馆长巡检并生成述职简报",
    "run_dream_cycle": "已完成一轮记忆整理",
    "switch_model": "已切换本地模型",
    "pause_or_resume_queue": "已更新任务队列状态",
    "release_vram": "已释放显存",
    "retry_failed": "已重试失败任务并重新排队",
    "cancel_task": "已取消指定排队任务",
    "flush_comfy_wave": "已切换到生图波次",
    "enqueue_task": "已排入任务",
    "enqueue_missing_stages": "已按阶段依赖补排缺失任务",
    "dispatch_librarian_patrol_plan": "已派发馆员巡检工单",
    "batch_approve_high_drafts": "已批量放行符合条件的脉络草稿",
    "split_shelf": "已更新专题书架配置",
    "author_character_profile": "已写入人物小传、资料档案与生图提示词",
}


def summarize_action_result(action_name: str, result: dict[str, Any]) -> str:
    """把工具执行结果整理成一段可靠、不夸张的中文回执."""
    try:
        data = json.dumps(result, ensure_ascii=False, default=str)
    except Exception:
        data = str(result)
    if not isinstance(result, dict):
        return f"动作 {action_name} 返回：{str(result)[:200]}"
    if result.get("blocked"):
        return str(result.get("reason") or "该操作被角色权限或保护规则拦住。")
    if result.get("ok") is False:
        return f"没有执行成功：{str(result.get('error') or result.get('reason') or data)[:220]}"
    keys = (
        "enqueued_count",
        "skipped_waiting_for_person",
        "retried_count",
        "approved_chunks",
        "active_model",
        "reclustered_works",
        "action",
        "approved_chunks_count",
    )
    bits = [f"{k}={result[k]}" for k in keys if k in result and result[k] not in (None, "", [], {})]
    if bits:
        return "已完成，结果：" + "；".join(bits)
    if result.get("status") == "executed":
        return "已经落库执行并留下可撤销记录。"
    if result.get("data"):
        return "已读取数据并整理完毕。"
    friendly = _FRIENDLY_ACTION_DONE.get(str(action_name or ""))
    if friendly:
        return friendly
    return f"已完成（{data[:160]}）"
