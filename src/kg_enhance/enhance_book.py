#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
单本书籍 v3 图谱增强总控入口（串联：别名归一化 -> 多标签派生校准 -> 多角修罗场挖掘 -> 一致性校验报告）。
专为单槽 12B 本地推理（llama-server -np 1）设计：单本新增模型调用 <= 3 次，总额外耗时 <= 4.5 分钟。
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from .kg_check import check_graph_v3
from .alias_norm import run_alias_normalization_pipeline
from .extract_relations import strip_v3_fields, sync_phase_v3_to_legacy
from .llm_client import make_llama_server_caller
from .shura_miner import annotate_tensions_and_mine_shura
from .text_index import build_text_span_index


def main() -> None:
    parser = argparse.ArgumentParser(description="长篇小说人物关系图谱 v3 三合一增强管线")
    parser.add_argument("--graph", type=Path, required=True, help="输入 v2/v3 图谱 JSON 路径")
    parser.add_argument("--novel", type=Path, default=None, help="小说原文 TXT 路径（3MB 级别）")
    parser.add_argument("--out-dir", type=Path, required=True, help="输出目录（生成 graph.json / 别名合并.json / 校验报告.json）")
    parser.add_argument("--llama-url", type=str, default="", help="可选：llama-server 地址，如 http://127.0.0.1:8080/v1")
    parser.add_argument("--max-llm-calls", type=int, default=3, help="单本别名裁决最大模型调用次数（默认 3，硬上限 <=10）")
    parser.add_argument("--disable-alias-merge", action="store_true", help="跳过别名合并，仅跑多标签派生、修罗场挖掘与校验")
    parser.add_argument("--strip-v3-fields", action="store_true", help="最终导出时剥离 v3 新增字段，纯净回退为 schema_version=2")
    args = parser.parse_args()

    raw_graph = json.loads(args.graph.read_text(encoding="utf-8"))
    args.out_dir.mkdir(parents=True, exist_ok=True)

    # 1. 别名归一化
    if args.disable_alias_merge:
        working_graph = raw_graph
    else:
        caller = make_llama_server_caller(args.llama_url) if args.llama_url else None
        working_graph, _ = run_alias_normalization_pipeline(
            graph_data=raw_graph,
            novel_path=args.novel,
            output_dir=args.out_dir,
            llm_call=caller,
            batch_size=10,
            max_calls=min(args.max_llm_calls, 10),
        )

    # 2. 多标签向旧字段确定性派生同步
    node_map = {n["id"]: n for n in working_graph.get("nodes", [])}
    for lk in working_graph.get("links", []):
        sn = node_map.get(lk.get("source", ""))
        tn = node_map.get(lk.get("target", ""))
        for ph in lk.get("phases", []):
            if "tags" in ph and isinstance(ph["tags"], list):
                sync_phase_v3_to_legacy(ph, sn, tn)

    # 3. 多角修罗场与跨维背德张力零模型挖掘
    idx = build_text_span_index(working_graph.get("nodes", []), novel_path=args.novel) if args.novel else None
    working_graph["schema_version"] = 3
    shura_list = annotate_tensions_and_mine_shura(working_graph, idx=idx)

    # 4. 一致性校验（只读输出报告）
    issues = check_graph_v3(working_graph, idx=idx)
    problems = [i.format_line() for i in issues if i.severity == "error"]
    warnings = [i.format_line() for i in issues if i.severity == "warn"]

    report_path = args.out_dir / "校验报告.json"
    report_path.write_text(
        json.dumps(
            {
                "book_title": working_graph.get("book_title", ""),
                "error_count": len(problems),
                "warn_count": len(warnings),
                "shura_field_count": len(shura_list),
                "problems": problems,
                "warnings": warnings,
                "issues": [asdict(i) for i in issues],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    final_out = strip_v3_fields(working_graph) if args.strip_v3_fields else working_graph
    out_graph_path = args.out_dir / "graph.json"
    out_graph_path.write_text(json.dumps(final_out, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        f"[v3 增强完成] 节点:{len(final_out.get('nodes', []))} | 边:{len(final_out.get('links', []))} | "
        f"修罗场:{len(shura_list)} 处 | 校验错误:{len(problems)} | 警告:{len(warnings)} -> {out_graph_path}"
    )


if __name__ == "__main__":
    main()
