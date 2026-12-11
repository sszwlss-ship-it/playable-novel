#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
单槽本地大模型（llama-server -np 1）HTTP 客户端（纯 Python 3.11 标准库实现）。
特性：
- 优先使用 OpenAI 兼容端点 `/v1/chat/completions` 的 `response_format={"type": "json_schema", ...}` 语法强锁；
  若旧版 llama-server 返回 400/422，自动无缝回退到 `json_object` 模式。
- 自动剥离 `<think>...</think>` 思考块、Markdown 代码围栏与末尾多余逗号。
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any, Callable

LlmJsonCaller = Callable[[str, dict[str, Any]], dict[str, Any]]

THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL | re.IGNORECASE)
TRAILING_COMMA_RE = re.compile(r",\s*([\]}])")


def parse_json_robust(raw_text: str) -> dict[str, Any]:
    cleaned = THINK_RE.sub("", raw_text).strip()
    m = FENCE_RE.search(cleaned)
    if m:
        cleaned = m.group(1).strip()
    else:
        l_idx, r_idx = cleaned.find("{"), cleaned.rfind("}")
        if l_idx != -1 and r_idx > l_idx:
            cleaned = cleaned[l_idx : r_idx + 1]
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        return json.loads(TRAILING_COMMA_RE.sub(r"\1", cleaned))


def make_llama_server_caller(
    base_url: str = "http://127.0.0.1:8080/v1",
    model: str = "local-12b",
    temperature: float = 0.05,
    max_tokens: int = 600,
    timeout_sec: int = 120,
) -> LlmJsonCaller:
    """构造直连单槽 llama-server 的 JSON 裁决调用函数。"""
    return _make_caller(f"{base_url.rstrip('/')}/chat/completions", model,
                        temperature, max_tokens, timeout_sec)


def make_local_caller(temperature: float = 0.05, max_tokens: int = 800,
                      timeout_sec: int = 300) -> LlmJsonCaller:
    """接本项目自己的推理服务：config.BASE 已经是完整的 /v1/chat/completions 地址。"""
    import config

    return _make_caller(config.BASE, config.MODEL_NAME, temperature, max_tokens, timeout_sec)


def _make_caller(endpoint: str, model: str, temperature: float,
                 max_tokens: int, timeout_sec: int) -> LlmJsonCaller:
    state = {"strict_schema": True}

    def _post(payload: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            url=endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer EMPTY",
                "User-Agent": "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _call(prompt: str, json_schema: dict[str, Any]) -> dict[str, Any]:
        if state["strict_schema"]:
            payload = {
                "model": model,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "kg_structured_output",
                        "strict": True,
                        "schema": json_schema,
                    },
                },
            }
            try:
                resp = _post(payload)
                return parse_json_robust(resp["choices"][0]["message"]["content"])
            except urllib.error.HTTPError as exc:
                if exc.code in (400, 422):
                    state["strict_schema"] = False
                else:
                    raise

        fallback_payload = {
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
        }
        resp = _post(fallback_payload)
        return parse_json_robust(resp["choices"][0]["message"]["content"])

    return _call
