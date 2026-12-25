"""01_数据底座.md §四 & 07_扩展机制.md 声明式扩展校验、三层覆盖与防剧透读取引擎."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..ids import new_id
from .db import Db, utc_now_iso
from .oplog import write_with_snapshot

LAYER_RANK = {"human": 3, "assistant": 2, "pipeline": 1}


def validate_json_schema_subset(instance: Any, schema: dict[str, Any]) -> None:
    """标准库轻量 JSON Schema 子集校验（type / required / properties / enum / items / minimum / minLength）."""
    if not schema or not isinstance(schema, dict):
        return
    expected_type = schema.get("type")
    if expected_type == "object":
        if not isinstance(instance, dict):
            raise ValueError("payload 必须是 JSON object")
        for req in schema.get("required", []):
            if req not in instance:
                raise ValueError(f"payload 缺少必填字段: {req}")
        props = schema.get("properties", {})
        for k, sub_schema in props.items():
            if k in instance:
                validate_json_schema_subset(instance[k], sub_schema)
    elif expected_type == "array":
        if not isinstance(instance, list):
            raise ValueError("payload 必须是 JSON array")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for elem in instance:
                validate_json_schema_subset(elem, item_schema)
    elif expected_type == "string":
        if not isinstance(instance, str):
            raise ValueError("字段必须是 string")
        min_len = schema.get("minLength")
        if isinstance(min_len, int) and len(instance) < min_len:
            raise ValueError(f"字符串长度不足 {min_len}")
    elif expected_type == "number":
        if not isinstance(instance, (int, float)) or isinstance(instance, bool):
            raise ValueError("字段必须是 number")
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and instance < minimum:
            raise ValueError(f"数值不得小于 {minimum}")
    elif expected_type == "integer":
        if not isinstance(instance, int) or isinstance(instance, bool):
            raise ValueError("字段必须是 integer")
    elif expected_type == "boolean":
        if not isinstance(instance, bool):
            raise ValueError("字段必须是 boolean")

    if "enum" in schema and instance not in schema["enum"]:
        raise ValueError(f"值 {instance!r} 不在允许枚举 {schema['enum']} 内")


class ExtensionManager:
    def __init__(self, db: Db) -> None:
        self.db = db

    def list_definitions(self, include_disabled: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM extension_definitions"
        if not include_disabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY is_builtin DESC, ext_key ASC"
        rows = self.db.read_conn().execute(sql).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["json_schema"] = json.loads(d["json_schema"] or "{}")
            d["is_builtin"] = bool(d["is_builtin"])
            d["enabled"] = bool(d["enabled"])
            out.append(d)
        return out

    def register_definition(
        self,
        ext_key: str,
        display_name: str,
        target_kind: str,
        json_schema: dict[str, Any] | None = None,
        ui_slot: str = "reader.margin.widgets",
        ui_renderer: str = "key_value_cards",
    ) -> dict[str, Any]:
        """AC-10：动态注册新扩展类型，无需改表或改前端源码."""
        if "." not in ext_key:
            raise ValueError("ext_key 必须采用 '<命名空间>.<名称>' 格式，如 chunk.reading_music")
        schema_obj = json_schema if isinstance(json_schema, dict) else {"type": "object"}
        with self.db.write() as conn:
            exists = conn.execute("SELECT 1 FROM extension_definitions WHERE ext_key = ?", (ext_key,)).fetchone()
            if exists:
                raise ValueError(f"扩展键 {ext_key} 已存在")
            conn.execute(
                """INSERT INTO extension_definitions
                   (ext_key, display_name, target_kind, schema_version, json_schema, ui_slot, ui_renderer, is_builtin, enabled)
                   VALUES (?, ?, ?, 1, ?, ?, ?, 0, 1)""",
                (
                    ext_key,
                    display_name,
                    target_kind,
                    json.dumps(schema_obj, ensure_ascii=False),
                    ui_slot,
                    ui_renderer,
                ),
            )
        return {
            "ext_key": ext_key,
            "display_name": display_name,
            "target_kind": target_kind,
            "schema_version": 1,
            "json_schema": schema_obj,
            "ui_slot": ui_slot,
            "ui_renderer": ui_renderer,
            "is_builtin": False,
            "enabled": True,
        }

    def put_value(
        self,
        target_kind: str,
        target_id: str,
        ext_key: str,
        payload: Any,
        sub_key: str = "default",
        time_slice: str = "all",
        valid_from_chunk: int = 0,
        origin_type: str = "fact",
        source_layer: str = "assistant",
        quote_ids: list[str] | None = None,
        blob_sha256: str | None = None,
        input_digest: str = "",
        actor: str = "user",
        record_oplog: bool = True,
    ) -> dict[str, Any] | None:
        """写入扩展值并严格执行 human > assistant > pipeline 保护（AC-04）."""
        q_list = list(quote_ids or [])
        with self.db.write() as conn:
            defn = conn.execute(
                "SELECT json_schema FROM extension_definitions WHERE ext_key = ?",
                (ext_key,),
            ).fetchone()
            if defn is None:
                raise ValueError(f"未注册的扩展键: {ext_key}")
            validate_json_schema_subset(payload, json.loads(defn["json_schema"] or "{}"))

            if origin_type == "fact" and source_layer != "human" and q_list:
                # 校验 quote_id 存在于 quotes 表
                q_marks = ",".join("?" for _ in q_list)
                found_cnt = conn.execute(
                    f"SELECT COUNT(*) AS c FROM quotes WHERE quote_id IN ({q_marks})",
                    q_list,
                ).fetchone()["c"]
                if found_cnt < len(set(q_list)):
                    raise ValueError("fact 类型的扩展值引用了不存在的 quote_id")

            # AC-04：检查是否已有更高优先级的激活行（如 human 行保护）
            active_rows = conn.execute(
                """SELECT value_id, source_layer, payload_json FROM extension_values
                   WHERE target_kind = ? AND target_id = ? AND ext_key = ? AND sub_key = ? AND time_slice = ? AND is_active = 1""",
                (target_kind, target_id, ext_key, sub_key, time_slice),
            ).fetchall()

            incoming_rank = LAYER_RANK.get(source_layer, 1)
            for ar in active_rows:
                existing_rank = LAYER_RANK.get(ar["source_layer"], 1)
                if existing_rank > incoming_rank:
                    # 已有人工最高优先行，流水线/助手不得覆盖，只记提醒
                    conn.execute(
                        """INSERT INTO alerts(alert_id, level, category, work_id, title, detail, state, created_at)
                           VALUES (?, 'info', 'human_protected', NULL, ?, ?, 'handled', ?)""",
                        (
                            new_id("alrt"),
                            f"已保护人工修改的 {ext_key}",
                            f"目标 {target_id} ({sub_key}) 已有人工层数据，自动层写入已跳过",
                            utc_now_iso(),
                        ),
                    )
                    return None

            max_row = conn.execute(
                """SELECT MAX(version_no) AS mv FROM extension_values
                   WHERE target_kind = ? AND target_id = ? AND ext_key = ? AND sub_key = ? AND time_slice = ?""",
                (target_kind, target_id, ext_key, sub_key, time_slice),
            ).fetchone()
            next_ver = int(max_row["mv"] or 0) + 1
            val_id = new_id("extv")
            now = utc_now_iso()

            changes: list[dict[str, Any]] = []
            for ar in active_rows:
                if ar["source_layer"] == source_layer:
                    changes.append(
                        {
                            "table": "extension_values",
                            "op": "update",
                            "pk": {"value_id": ar["value_id"]},
                            "values": {"is_active": 0},
                        }
                    )
            row_values = {
                "target_kind": target_kind,
                "target_id": target_id,
                "ext_key": ext_key,
                "sub_key": sub_key,
                "time_slice": time_slice,
                "valid_from_chunk": int(valid_from_chunk),
                "origin_type": origin_type,
                "source_layer": source_layer,
                "payload_json": json.dumps(payload, ensure_ascii=False),
                "quote_ids_json": json.dumps(q_list, ensure_ascii=False),
                "blob_sha256": blob_sha256,
                "input_digest": input_digest,
                "version_no": next_ver,
                "is_active": 1,
                "created_at": now,
            }
            changes.append(
                {
                    "table": "extension_values",
                    "op": "insert",
                    "pk": {"value_id": val_id},
                    "values": row_values,
                }
            )
            if record_oplog:
                op_id = write_with_snapshot(
                    conn,
                    actor=actor,
                    action_type="write_extension",
                    summary=f"写入扩展 {ext_key} ({sub_key}) v{next_ver}",
                    changes=changes,
                )
            else:
                for ch in changes:
                    if ch["op"] == "update":
                        conn.execute(
                            "UPDATE extension_values SET is_active = 0 WHERE value_id = ?",
                            (ch["pk"]["value_id"],),
                        )
                    else:
                        cols = ["value_id"] + list(row_values.keys())
                        conn.execute(
                            f"INSERT INTO extension_values ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                            [val_id] + [row_values[c] for c in row_values],
                        )
                op_id = ""

        return {"value_id": val_id, "version_no": next_ver, "op_id": op_id}

    def put_values_with_snapshot(
        self,
        items: list[dict[str, Any]],
        actor: str = "user",
        action_type: str = "write_extensions",
        summary: str = "批量写入扩展资料",
    ) -> dict[str, Any]:
        """在一个事务中写入多个扩展值，并生成一条可撤销操作记录。

        该接口用于同一份人物资料同时更新 dossier、visual_spec 和 art.slot，
        避免多个扩展值分别落账后只能撤销其中一项。
        """
        if not items:
            raise ValueError("批量扩展写入不能为空")

        with self.db.write() as conn:
            changes: list[dict[str, Any]] = []
            results: list[dict[str, Any]] = []
            for item in items:
                target_kind = str(item["target_kind"])
                target_id = str(item["target_id"])
                ext_key = str(item["ext_key"])
                payload = item.get("payload")
                sub_key = str(item.get("sub_key", "default"))
                time_slice = str(item.get("time_slice", "all"))
                valid_from_chunk = int(item.get("valid_from_chunk", 0))
                origin_type = str(item.get("origin_type", "authored"))
                source_layer = str(item.get("source_layer", "assistant"))
                quote_ids = list(item.get("quote_ids") or [])
                blob_sha256 = item.get("blob_sha256")
                input_digest = str(item.get("input_digest", ""))

                defn = conn.execute(
                    "SELECT json_schema FROM extension_definitions WHERE ext_key = ? AND enabled = 1",
                    (ext_key,),
                ).fetchone()
                if defn is None:
                    raise ValueError(f"未注册或已停用的扩展键: {ext_key}")
                validate_json_schema_subset(payload, json.loads(defn["json_schema"] or "{}"))

                active_rows = conn.execute(
                    """SELECT value_id, source_layer FROM extension_values
                       WHERE target_kind = ? AND target_id = ? AND ext_key = ?
                         AND sub_key = ? AND time_slice = ? AND is_active = 1""",
                    (target_kind, target_id, ext_key, sub_key, time_slice),
                ).fetchall()
                incoming_rank = LAYER_RANK.get(source_layer, 1)
                for active in active_rows:
                    if LAYER_RANK.get(active["source_layer"], 1) > incoming_rank:
                        raise ValueError(f"目标 {target_id} 的 {ext_key} 已被更高优先级资料保护")

                max_row = conn.execute(
                    """SELECT MAX(version_no) AS mv FROM extension_values
                       WHERE target_kind = ? AND target_id = ? AND ext_key = ?
                         AND sub_key = ? AND time_slice = ?""",
                    (target_kind, target_id, ext_key, sub_key, time_slice),
                ).fetchone()
                next_ver = int(max_row["mv"] or 0) + 1
                value_id = new_id("extv")
                now = utc_now_iso()
                for active in active_rows:
                    if active["source_layer"] == source_layer:
                        changes.append(
                            {
                                "table": "extension_values",
                                "op": "update",
                                "pk": {"value_id": active["value_id"]},
                                "values": {"is_active": 0},
                            }
                        )
                row_values = {
                    "target_kind": target_kind,
                    "target_id": target_id,
                    "ext_key": ext_key,
                    "sub_key": sub_key,
                    "time_slice": time_slice,
                    "valid_from_chunk": valid_from_chunk,
                    "origin_type": origin_type,
                    "source_layer": source_layer,
                    "payload_json": json.dumps(payload, ensure_ascii=False),
                    "quote_ids_json": json.dumps(quote_ids, ensure_ascii=False),
                    "blob_sha256": blob_sha256,
                    "input_digest": input_digest,
                    "version_no": next_ver,
                    "is_active": 1,
                    "created_at": now,
                }
                changes.append(
                    {
                        "table": "extension_values",
                        "op": "insert",
                        "pk": {"value_id": value_id},
                        "values": row_values,
                    }
                )
                results.append({"value_id": value_id, "ext_key": ext_key, "sub_key": sub_key, "version_no": next_ver})

            op_id = write_with_snapshot(
                conn,
                actor=actor,
                action_type=action_type,
                summary=summary,
                changes=changes,
            )
            return {"op_id": op_id, "items": results}

    def get_effective_values(
        self,
        target_kind: str | None = None,
        target_id: str | None = None,
        ext_key: str | None = None,
        spoiler_chunk_cap: int | None = None,
        *,
        target_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """按 human > assistant > pipeline 选出每组 (target, ext_key, sub_key, time_slice) 的唯一当前生效值."""
        clauses = ["ev.is_active = 1", "ed.enabled = 1"]
        args: list[Any] = []
        if target_kind:
            clauses.append("ev.target_kind = ?")
            args.append(target_kind)
        if target_id:
            clauses.append("ev.target_id = ?")
            args.append(target_id)
        if target_ids is not None:
            clauses.append("ev.target_id IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(target_ids))
        if ext_key:
            clauses.append("ev.ext_key = ?")
            args.append(ext_key)
        if spoiler_chunk_cap is not None:
            clauses.append("ev.valid_from_chunk <= ?")
            args.append(int(spoiler_chunk_cap))

        sql = f"""
            SELECT ev.* FROM extension_values ev
            JOIN extension_definitions ed ON ed.ext_key = ev.ext_key
            WHERE {' AND '.join(clauses)}
            ORDER BY ev.version_no DESC
        """
        rows = self.db.read_conn().execute(sql, args).fetchall()
        best: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        for r in rows:
            key = (r["target_kind"], r["target_id"], r["ext_key"], r["sub_key"], r["time_slice"])
            cand_rank = LAYER_RANK.get(r["source_layer"], 1)
            cur = best.get(key)
            if cur is None or cand_rank > LAYER_RANK.get(cur["source_layer"], 1):
                item = dict(r)
                item["payload"] = json.loads(item.pop("payload_json") or "{}")
                item["quote_ids"] = json.loads(item.pop("quote_ids_json") or "[]")
                item["is_active"] = bool(item["is_active"])
                best[key] = item
        out_items: list[dict[str, Any]] = []
        for key, item in best.items():
            if key[2] == "work.tags":
                tax_item = best.get((*key[:3], "taxonomy", key[4]))
                if key[3] == "sniffed" and tax_item is not None:
                    continue
                if key[3] == "relation_thrill" and tax_item is not None and tax_item.get("source_layer") == "human":
                    continue
            out_items.append(item)
        return out_items
