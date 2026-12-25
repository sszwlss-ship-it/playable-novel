from __future__ import annotations

from typing import Any

from .memory_store import HierarchicalMemoryStore
from .tool_registry import ToolRegistry


class EvolutionAdvisor:
    """安全的 Agent 进化评估器。

    它只回放历史裁决、比较规则并生成建议，不直接修改权限、工具代码或调度策略。
    任何需要改变运行行为的结果都必须进入现有 L3 提案审批链。
    """

    def __init__(self, memory: HierarchicalMemoryStore, registry: ToolRegistry) -> None:
        self.memory = memory
        self.registry = registry

    def _replay_cases(self, cases: list[dict[str, Any]]) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        matched = 0
        for case in cases:
            action = str(case.get("action_name") or "")
            spec = self.registry.get(action)
            expected = case.get("approved")
            if spec is None:
                prediction = "unregistered"
                consistent = False
            elif spec.tier == "L1":
                prediction = "direct_read"
                consistent = expected is not False
            elif spec.tier == "L2":
                prediction = "confirmation_card"
                consistent = expected is not None
            else:
                prediction = "pending_proposal"
                consistent = expected is not True or bool(case.get("feedback"))
            matched += int(consistent)
            rows.append({
                "action_name": action,
                "title": str(case.get("title") or "")[:120],
                "recorded_approved": expected,
                "current_route": prediction,
                "consistent": consistent,
            })
        return {
            "sample_count": len(rows),
            "consistent_count": matched,
            "consistency_rate": round(matched / len(rows), 4) if rows else None,
            "items": rows[:80],
        }

    def _threshold_suggestions(self, metrics: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        suggestions: list[dict[str, Any]] = []
        for name, metric in metrics.items():
            calls = int(metric.get("calls") or 0)
            if calls < 20:
                continue
            success = float(metric.get("success_rate") or 0)
            approval = metric.get("approval_rate")
            reverted = int(metric.get("reverted") or 0)
            corrections = int(metric.get("manual_corrections") or 0)
            if success >= 0.98 and (approval is None or float(approval) >= 0.98) and reverted == 0 and corrections == 0:
                suggestions.append({
                    "tool_name": name,
                    "suggestion": "可进入灰度观察",
                    "reason": f"{calls} 次调用，成功率 {success:.1%}，没有撤销或人工修正",
                    "requires_human_approval": True,
                })
            elif success < 0.85 or reverted > 0 or corrections > 0:
                suggestions.append({
                    "tool_name": name,
                    "suggestion": "保持确认卡并增加失败采样",
                    "reason": f"成功率 {success:.1%}，撤销 {reverted} 次，人工修正 {corrections} 次",
                    "requires_human_approval": True,
                })
        return suggestions

    def assess(self, limit: int = 500) -> dict[str, Any]:
        cases = self.memory.get_recent_decision_cases(limit=max(1, min(500, int(limit))))
        metrics = self.memory.get_tool_metrics(limit=max(1, min(2000, int(limit))))
        replay = self._replay_cases(cases)
        threshold_suggestions = self._threshold_suggestions(metrics)
        return {
            "mode": "offline_advisor",
            "generated_from": {"decision_cases": len(cases), "tool_metrics": len(metrics)},
            "replay": replay,
            "strategy_comparison": {
                "baseline": "L1 直接读取，L2 确认卡，L3 待审批提案",
                "current": "统一 ToolRegistry 分层与参数校验",
                "difference": "当前规则只比较路由一致性，不代表模型回答质量提升",
                "safe_to_auto_apply": False,
            },
            "threshold_suggestions": threshold_suggestions,
            "tool_combination": {
                "status": "insufficient_sequence_data",
                "reason": "当前账本记录单次结果，没有完整的同一轮工具序列，因此只生成组合建议，不能自动改规划器",
                "suggestions": [
                    ["list_tasks", "get_failed_chunks", "retry_failed"],
                    ["list_works", "find_missing", "enqueue_missing_stages"],
                    ["get_work_detail", "get_scoped_memory_cards", "author_character_profile"],
                ],
            },
            "permission_change": {
                "status": "proposal_only",
                "reason": "权限变化必须走 L3 提案，不能由历史成功率直接放权",
            },
            "gray_release": {
                "status": "plan_only",
                "default_percent": 0,
                "rollback_condition": "任一批次出现失败率 >= 15%、撤销或人工修正，立即停止灰度",
            },
            "rollback": {
                "status": "available_for_approved_data_changes",
                "detail": "L3 数据变更沿用 operation_log 撤销。工具代码、Schema 和调度器策略尚无自动回滚器",
            },
        }

    def render(self, limit: int = 500) -> str:
        report = self.assess(limit)
        replay = report["replay"]
        rate = replay["consistency_rate"]
        rate_text = "暂无样本" if rate is None else f"{rate:.1%}"
        return (
            f"历史裁决 {replay['sample_count']} 条，当前分层路由一致率 {rate_text}。"
            f"阈值建议 {len(report['threshold_suggestions'])} 条。"
            "权限、灰度和工具组合只生成建议，不直接生效。"
        )
