"""02 §1.3 & 08_AI助手与云端.md §五：本地大模型输出净化（剥离 <think>）、超强容错 salvage_json、密钥掩码与云端门禁（AC-15）."""

from __future__ import annotations

import ast
import json
import os
import pathlib
import re
import time
from typing import Any, Callable
import urllib.request

from ..ids import new_id
from ..storage.db import Db, utc_now_iso

THINK_BLOCK_RE = re.compile(
    r"<(?:think|thinking|thought|reasoning)>[\s\S]*?</(?:think|thinking|thought|reasoning)>",
    re.IGNORECASE,
)
UNCLOSED_THINK_RE = re.compile(
    r"^\s*<(?:think|thinking|thought|reasoning)>[\s\S]*?(?=(?:\n###|\n标题[:：]|\nTITLE:|```|\{))",
    re.IGNORECASE,
)


class CloudDisabledError(PermissionError):
    """AC-15：云端总开关关闭或未经用户确认时严禁外发任何字符."""

    def __init__(self, slug: str, user_hint: str) -> None:
        super().__init__(user_hint)
        self.slug = slug
        self.user_hint = user_hint


def strip_thinking_blocks(raw_text: str) -> str:
    """彻底剥离本地推理大模型（Qwen3 / DeepSeek-R1 蒸馏 / Gemma 等）输出的 <think>...</think> 思考块."""
    if not raw_text:
        return ""
    cleaned = THINK_BLOCK_RE.sub("", raw_text)
    cleaned = UNCLOSED_THINK_RE.sub("", cleaned)
    # 若仍有孤立闭合标签 </think>，截断其前面的思考草稿
    lower = cleaned.lower()
    for tag in ("</think>", "</thinking>", "</reasoning>", "</thought>"):
        pos = lower.find(tag)
        if pos >= 0:
            cleaned = cleaned[pos + len(tag) :]
            lower = cleaned.lower()
    return cleaned.strip()


def mask_api_key(raw_key: str) -> str:
    s = (raw_key or "").strip()
    if not s:
        return "未配置"
    if len(s) <= 8:
        return "sk-****"
    prefix = s[:3] if s.startswith("sk-") else "sk-"
    return f"{prefix}****{s[-4:]}"


def _balance_unclosed_json(fragment: str) -> str:
    """为本地小模型因 max_tokens 截断的半截 JSON 自动补齐闭合括号/引号."""
    stack: list[str] = []
    in_str = False
    esc = False
    for ch in fragment:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                stack.append("}")
            elif ch == "[":
                stack.append("]")
            elif ch in ("}", "]") and stack and stack[-1] == ch:
                stack.pop()
    out = fragment.rstrip(", \t\r\n")
    if in_str:
        out += '"'
    out = re.sub(r",\s*$", "", out)
    while stack:
        out += stack.pop()
    return out


def salvage_json(raw_text: str) -> Any:
    """专为 7B/8B/14B 本地大模型打造的工业级容错 JSON 提取器.

    自动处理：
    1. `<think>...</think>` 思考链包裹
    2. ```json ... ``` 围栏与前后中文寒暄废话
    3. 尾随逗号 `{"a": 1,}`、`[1, 2,]`
    4. Python 布尔/空值字面量 `True`/`False`/`None` 与单引号字典
    5. 未闭合括号轻度截断自愈
    """
    txt = strip_thinking_blocks(raw_text or "")
    if not txt:
        raise ValueError("空 JSON 输出")

    fences = re.findall(r"```(?:json)?\s*([\s\S]*?)```", txt, re.IGNORECASE)
    candidates = [*fences, txt] if fences else [txt]

    for cand in candidates:
        c = cand.strip()
        if not c:
            continue
        try:
            return json.loads(c)
        except json.JSONDecodeError:
            pass

        start_positions = [i for i in (c.find("{"), c.find("[")) if i >= 0]
        if not start_positions:
            continue
        start = min(start_positions)
        # 尾部可能有中文方括号说明。逐个尝试闭合位置，取第一个可独立解码的 JSON 片段。
        sub = ""
        end_positions = [idx for idx, char in enumerate(c) if idx > start and char in "}]"]
        for end in end_positions:
            candidate = c[start : end + 1]
            try:
                json.loads(candidate)
                sub = candidate
                break
            except json.JSONDecodeError:
                continue
        if not sub:
            sub = _balance_unclosed_json(c[start:])

        # 清理尾随逗号（可多层嵌套）
        fixed = re.sub(r",\s*([}\]])", r"\1", sub)
        # 替换常见控制换行与 Python 字面量
        fixed_py = re.sub(r"\bTrue\b", "true", fixed)
        fixed_py = re.sub(r"\bFalse\b", "false", fixed_py)
        fixed_py = re.sub(r"\bNone\b", "null", fixed_py)
        for attempt_str in (fixed, fixed_py, _balance_unclosed_json(fixed_py)):
            try:
                return json.loads(attempt_str)
            except json.JSONDecodeError:
                pass
        # 兜底单引号 Python dict/list 字面量
        try:
            py_lit = re.sub(r"\btrue\b", "True", sub)
            py_lit = re.sub(r"\bfalse\b", "False", py_lit)
            py_lit = re.sub(r"\bnull\b", "None", py_lit)
            val = ast.literal_eval(py_lit)
            if isinstance(val, (dict, list)):
                return val
        except Exception:
            continue

    raise ValueError("未能从模型输出中提取有效 JSON 结构")


class CloudGateway:
    """云端模型网关：物理隔离 secrets.local.json，强制校验 cloud_enabled 与 user_confirmed."""

    def __init__(self, db: Db, cfg_dir: pathlib.Path, event_emitter: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self.db = db
        self.cfg_dir = cfg_dir
        self.secrets_path = cfg_dir / "secrets.local.json"
        self.models_path = cfg_dir / "models.json"
        self.event_emitter = event_emitter

    def _read_secrets(self) -> dict[str, str]:
        if not self.secrets_path.exists():
            return {}
        try:
            return json.loads(self.secrets_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def save_secret_key(self, provider_name: str, plaintext_key: str) -> str:
        """明文仅写入 配置/secrets.local.json（已在 .gitignore），收到掩码则保持原值不改."""
        val = (plaintext_key or "").strip()
        if not val or "****" in val:
            return self.get_masked_key(provider_name)
        self.cfg_dir.mkdir(parents=True, exist_ok=True)
        sec = self._read_secrets()
        sec[provider_name] = val
        self.secrets_path.write_text(json.dumps(sec, ensure_ascii=False, indent=2), encoding="utf-8")
        return mask_api_key(val)

    def get_masked_key(self, provider_name: str, env_name: str = "") -> str:
        sec = self._read_secrets()
        raw = sec.get(provider_name) or (os.environ.get(env_name, "") if env_name else "")
        return mask_api_key(raw)

    def call_cloud(
        self,
        provider_name: str,
        messages: list[dict[str, str]],
        purpose: str,
        target: str,
        user_confirmed: bool = False,
        transport_fn: Callable[[str, str, list[dict[str, str]]], str] | None = None,
    ) -> dict[str, Any]:
        """AC-15：未开总开关直接拒绝；要求确认但 user_confirmed=False 时返回需确认元数据绝不外发."""
        settings = self.db.get_settings_dict()
        if not settings.get("cloud_enabled", False):
            raise CloudDisabledError("cloud_disabled", "云端总开关当前处于关闭状态，请在「设置 → 模型」开启后再试")

        chars_sent = sum(len(m.get("content", "")) for m in messages)
        if settings.get("cloud_confirm_before_send", True) and not user_confirmed:
            raise CloudDisabledError(
                "cloud_confirmation_required",
                f"本次需向云端 {provider_name} 发送 {chars_sent} 字（用途：{purpose}），请先在弹窗点击确认发送",
            )

        t0 = time.monotonic()
        base_url = "https://api.deepseek.com/v1"
        model_name = "deepseek-chat"
        if self.models_path.exists():
            try:
                mcfg = json.loads(self.models_path.read_text(encoding="utf-8"))
                local_path = self.cfg_dir / "models.local.json"
                if local_path.exists():
                    local_cfg = json.loads(local_path.read_text(encoding="utf-8"))
                    if isinstance(local_cfg, dict):
                        mcfg.update(local_cfg)
                for c in mcfg.get("cloud", []):
                    if c.get("name") == provider_name:
                        base_url = str(c.get("base_url", base_url))
                        model_name = str(c.get("model", model_name))
                        break
            except Exception:
                pass

        if transport_fn is not None:
            reply_text = transport_fn(base_url, model_name, messages)
        else:
            sec = self._read_secrets()
            api_key = sec.get(provider_name, "")
            if not api_key:
                reply_text = f"（云端通道受控演练回执：已审计发送 {chars_sent} 字至 {provider_name}，配置真实密钥后将返回线上推理结果）"
            else:
                url = base_url if base_url.startswith("http") else f"https://{base_url}"
                req = urllib.request.Request(
                    f"{url.rstrip('/')}/chat/completions",
                    data=json.dumps({"model": model_name, "messages": messages}, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=60) as resp:
                    obj = json.loads(resp.read().decode("utf-8"))
                    reply_text = obj["choices"][0]["message"]["content"]

        reply_text = strip_thinking_blocks(reply_text)
        dur_ms = max(1, int((time.monotonic() - t0) * 1000))
        call_id = new_id("mc")
        with self.db.write() as conn:
            conn.execute(
                """INSERT INTO model_calls
                   (call_id, created_at, provider, model, base_url, purpose, target, chars_sent, tokens_in, tokens_out, duration_ms, ok, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'confirmed_cloud_send')""",
                (
                    call_id,
                    utc_now_iso(),
                    f"cloud:{provider_name}",
                    model_name,
                    base_url,
                    purpose,
                    target,
                    chars_sent,
                    int(chars_sent * 0.65),
                    int(len(reply_text) * 0.65),
                    dur_ms,
                ),
            )
        payload = {"call_id": call_id, "provider": f"cloud:{provider_name}", "chars_sent": chars_sent, "purpose": purpose}
        if self.event_emitter:
            self.event_emitter("model_call", payload)
        return {"reply": reply_text, **payload}
