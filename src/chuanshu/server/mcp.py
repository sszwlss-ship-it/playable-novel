"""04_接口约定.md §十：对外只读 MCP 服务端（POST /mcp，JSON-RPC 2.0，6 个只读工具）."""

from __future__ import annotations

import json
from typing import Any

from ..pipelines.relations import RelationPipeline
from ..storage.db import Db
from ..storage.extensions import ExtensionManager

MCP_TOOLS = [
    {
        "name": "chuanshu_list_works",
        "description": "列出穿书图书馆内的全部有效作品与进度",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "chuanshu_get_work",
        "description": "查询单部作品详情与切片统计",
        "inputSchema": {"type": "object", "properties": {"work_id": {"type": "string"}}, "required": ["work_id"]},
    },
    {
        "name": "chuanshu_search_quotes",
        "description": "在 FTS5 原句索引中检索中文引文（自动支持 >=3 字 trigram 与 <3 字 LIKE）",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "work_id": {"type": "string"}},
            "required": ["query"],
        },
    },
    {
        "name": "chuanshu_get_relations",
        "description": "获取某部作品的多幕人物关系图与修罗场结构",
        "inputSchema": {"type": "object", "properties": {"work_id": {"type": "string"}}, "required": ["work_id"]},
    },
    {
        "name": "chuanshu_get_person",
        "description": "获取人物实体详情与时期档案",
        "inputSchema": {"type": "object", "properties": {"entity_id": {"type": "string"}}, "required": ["entity_id"]},
    },
    {
        "name": "chuanshu_get_recap",
        "description": "获取指定作品第 chunk_idx 片的故事脉络正文",
        "inputSchema": {
            "type": "object",
            "properties": {"work_id": {"type": "string"}, "chunk_idx": {"type": "integer"}},
            "required": ["work_id", "chunk_idx"],
        },
    },
]


def handle_mcp_jsonrpc(db: Db, exts: ExtensionManager, rel_pipe: RelationPipeline, rpc_body: dict[str, Any]) -> dict[str, Any]:
    req_id = rpc_body.get("id")
    method = rpc_body.get("method", "")
    params = rpc_body.get("params") or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "chuanshu-mcp-readonly", "version": "2.0.0"},
            },
        }

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

    if method == "tools/call":
        t_name = params.get("name", "")
        args = params.get("arguments") or {}
        conn = db.read_conn()
        try:
            if t_name == "chuanshu_list_works":
                rows = conn.execute(
                    "SELECT work_id, title, author, work_kind, continuity_lane, logline FROM works WHERE deleted_at IS NULL AND is_hidden = 0"
                ).fetchall()
                data = [dict(r) for r in rows]
            elif t_name == "chuanshu_get_work":
                w = conn.execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (args["work_id"],)).fetchone()
                data = dict(w) if w else None
            elif t_name == "chuanshu_search_quotes":
                kw = str(args.get("query", "")).strip()
                if len(kw) >= 3:
                    safe = kw.replace('"', "")
                    rows = conn.execute(
                        "SELECT quote_id, edition_id, chunk_idx, verbatim_text FROM fts_quotes WHERE verbatim_text MATCH ? LIMIT 20",
                        (f'"{safe}"',),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT quote_id, edition_id, chunk_idx, verbatim_text FROM quotes WHERE verbatim_text LIKE ? LIMIT 20",
                        (f"%{kw}%",),
                    ).fetchall()
                data = [dict(r) for r in rows]
            elif t_name == "chuanshu_get_relations":
                data = rel_pipe.get_relations_payload(args["work_id"])
            elif t_name == "chuanshu_get_person":
                ent = conn.execute("SELECT * FROM entities WHERE entity_id = ?", (args["entity_id"],)).fetchone()
                dossiers = exts.get_effective_values("entity", args["entity_id"], "entity.dossier") if ent else []
                data = {**(dict(ent) if ent else {}), "dossiers": dossiers}
            elif t_name == "chuanshu_get_recap":
                w = conn.execute("SELECT active_edition_id FROM works WHERE work_id = ?", (args["work_id"],)).fetchone()
                ck = (
                    conn.execute(
                        "SELECT chunk_id, chunk_idx, recap_title, recap_markdown, recap_state FROM chunks WHERE edition_id = ? AND chunk_idx = ?",
                        (w["active_edition_id"], int(args["chunk_idx"])),
                    ).fetchone()
                    if w
                    else None
                )
                data = dict(ck) if ck else None
            else:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"未知只读工具: {t_name}"}}

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]},
            }
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"不支持的 MCP 方法: {method}"}}
