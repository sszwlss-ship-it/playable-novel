from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ToolSpec:
    name: str
    tier: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=dict)
    requires_confirmation: bool = False
    reversible: bool = False


class ToolRegistry:
    """Agent 工具的唯一合同。模型只能选择注册工具，参数由代码再次校验。"""

    def __init__(self) -> None:
        self._items: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._items:
            raise ValueError(f"重复工具名: {spec.name}")
        self._items[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._items.get(str(name or ""))

    def require(self, name: str, tier: str | None = None) -> ToolSpec:
        spec = self.get(name)
        if spec is None or (tier and spec.tier != tier):
            raise ValueError(f"未注册工具: {name}")
        return spec

    def catalog(self, tier: str | None = None) -> list[dict[str, Any]]:
        return [
            {"name": spec.name, "tier": spec.tier, "desc": spec.description, "params": spec.input_schema}
            for spec in self._items.values()
            if tier is None or spec.tier == tier
        ]

    def validate_args(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        spec = self.require(name)
        if args is None:
            data: dict[str, Any] = {}
        elif isinstance(args, dict):
            data = dict(args)
        else:
            raise ValueError(f"工具 {name} 参数必须是对象")
        schema = spec.input_schema or {}
        required = schema.get("required", [])
        props = schema.get("properties", {})
        # 可选参数显式传 None 等价于未填写（例如全馆补排 work_id=null），不要误报“必须是字符串”。
        for key in list(data):
            if data[key] is None and key not in required:
                data.pop(key)
        for key in required:
            if key not in data or data[key] in (None, ""):
                raise ValueError(f"工具 {name} 缺少参数: {key}")
        if schema.get("additionalProperties") is False:
            unknown = sorted(set(data) - set(props))
            if unknown:
                raise ValueError(f"工具 {name} 存在未登记参数: {', '.join(unknown)}")
        for key, value in data.items():
            rule = props.get(key, {})
            typ = rule.get("type")
            if typ == "string" and not isinstance(value, str):
                raise ValueError(f"工具 {name} 参数 {key} 必须是字符串")
            if typ == "integer" and (isinstance(value, bool) or not isinstance(value, int)):
                raise ValueError(f"工具 {name} 参数 {key} 必须是整数")
            if typ == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
                raise ValueError(f"工具 {name} 参数 {key} 必须是数字")
            if typ == "boolean" and not isinstance(value, bool):
                raise ValueError(f"工具 {name} 参数 {key} 必须是布尔值")
            if typ == "array" and not isinstance(value, list):
                raise ValueError(f"工具 {name} 参数 {key} 必须是数组")
            enum = rule.get("enum")
            if enum and value not in enum:
                raise ValueError(f"工具 {name} 参数 {key} 不在允许值内")
        return data


def _object(properties: dict[str, dict[str, Any]] | None = None, required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties or {},
        "required": list(required),
        "additionalProperties": False,
    }


def build_default_tool_registry() -> ToolRegistry:
    r = ToolRegistry()

    l1: list[tuple[str, str, dict[str, Any]]] = [
        ("library_summary", "统计全馆书数、各书七阶段进度与待拍板项", _object()),
        ("search_library_works", "按作者、流派标签、主角名或正文线索精准检索馆藏", _object({
            "query": {"type": "string"}, "author": {"type": "string"}, "tag": {"type": "string"}, "limit": {"type": "integer"},
        })),
        ("session_search", "查找同一馆员以往会话中的原话，或按消息 ID 查看前后文", _object({
            "query": {"type": "string"}, "session_id": {"type": "string"},
            "around_msg_id": {"type": "string"}, "char_offset": {"type": "integer"},
            "window": {"type": "integer"}, "limit": {"type": "integer"},
        })),
        ("read_chapter_window", "读取当前版本指定章节的一段正文，章号从 1 开始", _object({
            "work_id": {"type": "string"}, "chapter_number": {"type": "integer"},
            "char_offset": {"type": "integer"}, "window_chars": {"type": "integer"},
        }, ("work_id", "chapter_number"))),
        ("capture_chat_directive", "从明确对话中捕获馆规、偏好、改口和孤本保护", _object({"content": {"type": "string"}})),
        ("patrol_library_health", "执行全馆只读巡查并返回异常清单", _object()),
        ("get_boss_periodic_report", "读取最新馆长述职简报", _object()),
        ("get_scoped_memory_cards", "调阅当前作品关联的记忆档案", _object({"work_id": {"type": "string"}, "series_id": {"type": "string"}})),
        ("list_agent_mailbox", "查看馆长与馆员信箱和开放案件", _object()),
        ("diagnose_bottlenecks", "诊断当前馆务卡点", _object()),
        ("list_works", "按条件检索馆藏作品清单", _object({
            "query": {"type": "string"}, "tag": {"type": "string"},
            "limit": {"type": "integer"}, "offset": {"type": "integer"},
        })),
        ("find_missing", "查找尚未跑完或处于待重建阶段的作品", _object({
            "work_id": {"type": "string"}, "stage": {"type": "string", "enum": ["tag", "recap"]},
            "limit": {"type": "integer"}, "offset": {"type": "integer"},
        })),
        ("list_tasks", "查看任务队列", _object({
            "state": {"type": "string"}, "work_id": {"type": "string"}, "limit": {"type": "integer"},
        })),
        ("get_scheduler_status", "查看模型、队列、轮班和显存状态", _object()),
        ("get_work_detail", "查看单部作品阶段和切片详情", _object({"work_id": {"type": "string"}}, ("work_id",))),
        ("get_failed_chunks", "列出失败任务或切片及错误信息", _object({
            "work_id": {"type": "string"}, "limit": {"type": "integer"},
        })),
        ("run_doctor", "读取环境健康检查摘要", _object()),
        ("list_models", "列出本地模型档案和云端开关", _object()),
    ]
    for name, desc, schema in l1:
        r.register(ToolSpec(name, "L1", desc, schema))

    l2: list[tuple[str, str, dict[str, Any]]] = [
        ("run_autonomous_shift", "启动一轮单流馆长馆员轮班巡检", _object()),
        ("run_dream_cycle", "执行记忆整理和做梦周期", _object({"max_batch": {"type": "integer"}})),
        ("batch_approve_high_drafts", "批量放行符合策略的脉络草稿", _object({"work_ids": {"type": "array"}})),
        ("enqueue_task", "排入单项加工任务", _object({
            "work_id": {"type": "string"}, "stage_key": {"type": "string"}, "chunk_idx": {"type": "integer"},
        }, ("work_id",))),
        ("enqueue_missing_stages", "按阶段依赖补排缺失任务", _object({
            "work_id": {"type": "string"}, "stage_keys": {"type": "array"},
        })),
        ("dispatch_librarian_patrol_plan", "派发馆员巡查工单", _object({
            "work_id": {"type": "string"}, "auto_recluster": {"type": "boolean"},
        })),
        ("retry_failed", "重试失败任务", _object({"task_id": {"type": "string"}, "work_id": {"type": "string"}})),
        ("cancel_task", "取消排队任务", _object({"task_id": {"type": "string"}}, ("task_id",))),
        ("pause_or_resume_queue", "暂停或恢复任务队列", _object({"action": {"type": "string", "enum": ["pause", "resume"]}}, ("action",))),
        ("flush_comfy_wave", "切换到生图波次", _object()),
        ("switch_model", "切换本地主力模型", _object({"model_name": {"type": "string"}}, ("model_name",))),
        ("release_vram", "释放全部显存", _object()),
    ]
    for name, desc, schema in l2:
        r.register(ToolSpec(name, "L2", desc, schema, True, False))

    l3: list[tuple[str, str, dict[str, Any]]] = [
        ("edit_work", "修改书名、作者、导语或隐藏状态", _object({
            "work_id": {"type": "string"}, "title": {"type": "string"}, "author": {"type": "string"},
            "logline": {"type": "string"}, "is_hidden": {"type": "boolean"}, "lock_as_human": {"type": "boolean"},
        }, ("work_id",))),
        ("maintain_library_metadata", "批量维护作品元数据", _object({"items": {"type": "array"}}, ("items",))),
        ("relink_work_to_family", "将作品重新归入书系或轨道", _object({"items": {"type": "array"}}, ("items",))),
        ("batch_merge_aliases", "批量合并人物别名", _object({"items": {"type": "array"}}, ("items",))),
        ("promote_green_action", "提交绿灯权限晋升提案", _object({"action_name": {"type": "string"}}, ("action_name",))),
        ("edit_tags", "修改作品多维标签", _object({"work_id": {"type": "string"}, "tags": {"type": "array"}}, ("work_id", "tags"))),
        ("split_shelf", "新增专题书架", _object({"parent_tag": {"type": "string"}, "sub_shelves": {"type": "array"}})),
        ("merge_editions", "合并重复版本或子集版本", _object({
            "source_work_id": {"type": "string"}, "target_work_id": {"type": "string"},
            "source_edition_id": {"type": "string"}, "target_edition_id": {"type": "string"},
        })),
        ("consolidate_series", "整理同源作品并合并书系", _object({
            "duplicate_pairs": {"type": "array"}, "dirty_items": {"type": "array"},
        })),
        ("author_continuation", "基于已确认脉络续写章节或番外", _object({"work_id": {"type": "string"}, "prompt": {"type": "string"}}, ("work_id", "prompt"))),
        ("author_character_profile", "生成人物小传、资料档案和生图提示词", _object({
            "work_id": {"type": "string"}, "names": {"type": "array"},
        }, ("work_id",))),
        ("merge_aliases", "合并同一人物别名", _object({"canonical_entity_id": {"type": "string"}, "aliases": {"type": "array"}}, ("canonical_entity_id", "aliases"))),
        ("delete_work", "将作品软删除移入回收站", _object({"work_id": {"type": "string"}}, ("work_id",))),
        ("add_person", "增补角色进人物名册", _object({"work_id": {"type": "string"}, "names": {"type": "array"}}, ("work_id", "names"))),
        ("edit_recap", "修订某片故事脉络正文", _object({
            "chunk_id": {"type": "string"}, "recap_title": {"type": "string"}, "recap_markdown": {"type": "string"},
        }, ("chunk_id", "recap_markdown"))),
    ]
    for name, desc, schema in l3:
        r.register(ToolSpec(name, "L3", desc, schema, True, True))
    return r


DEFAULT_TOOL_REGISTRY = build_default_tool_registry()
ASSISTANT_ACTIONS_CATALOG = DEFAULT_TOOL_REGISTRY.catalog()
L2_ACTION_NAMES = {item["name"] for item in ASSISTANT_ACTIONS_CATALOG if item["tier"] == "L2"}
