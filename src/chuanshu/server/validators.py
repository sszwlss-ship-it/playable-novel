"""全栈输入净化、数值边界锁与文件大小防呆护栏（防熊孩子捣蛋断根层）."""

from __future__ import annotations

import re
from typing import Any

from .security import ApiProblem

# 控制字符过滤（保留 \n \t，剔除 \x00 等不可见破坏字符）
CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

MAX_UPLOAD_TOTAL_BYTES = 0  # 0 表示不设置人为总大小上限，由操作系统与可用磁盘负责承载
MAX_SINGLE_FILE_BYTES = 0  # 0 表示不设置单文件大小上限，导入过程按流式请求承载

# 设置项硬边界字典：(min_val, max_val, is_float)
SETTINGS_NUMERIC_BOUNDS: dict[str, tuple[float, float, bool]] = {
    "temperature": (0.0, 1.5, True),
    "target_chunk_chars": (2000, 24000, False),
    "chunk_target_chars": (2000, 24000, False),
    "max_chunk_chars": (4000, 32000, False),
    "llm_timeout_sec": (5, 600, False),
    "timeout_sec": (5, 600, False),
    "max_retries": (0, 5, False),
    "max_chunks_per_wave": (1, 100, False),
    "autopilot_series_cooldown_sec": (0, 86400, False),
    "autopilot_series_batch_size": (1, 20, False),
    "recap_auto_approve_threshold": (0, 100, False),
    "reader_font_size": (12, 28, False),
    "reader_line_width": (48, 100, False),
}


def clean_str(val: Any, max_len: int = 200, *, allow_multiline: bool = False, field_label: str = "输入项", required: bool = False) -> str:
    """统一清洗字符串：去控制字符、首尾空白、硬截断长度；若 required 且为空则抛友好 ApiProblem."""
    s = "" if val is None else str(val)
    s = CTRL_CHARS_RE.sub("", s)
    if not allow_multiline:
        s = re.sub(r"[\r\n\t]+", " ", s)
        s = re.sub(r" {2,}", " ", s)
    s = s.strip()
    if len(s) > max_len:
        s = s[:max_len].strip()
    if required and not s:
        raise ApiProblem(400, 2401, "empty_field", f"{field_label}不能为空", f"请填写有效的{field_label}")
    return s


def clean_person_name(raw: Any) -> str:
    """人物姓名专用净化：剔除 HTML 尖括号/脚本碎片与过长乱码，限制 1~24 字."""
    s = clean_str(raw, max_len=64, allow_multiline=False)
    # 剥离类似 <script>...</script> 或任何 <tag> 恶搞标记
    s = re.sub(r"<[^>]{0,80}>", "", s)
    s = re.sub(r"[<>\"'`\\/;{}[\]|]+", "", s).strip()
    if len(s) > 24:
        s = s[:24].strip()
    return s


def clean_tag_name(raw: Any) -> str:
    """标签名专用净化：剥离尖括号与控制符，限制 1~18 字."""
    s = clean_str(raw, max_len=36, allow_multiline=False)
    s = re.sub(r"<[^>]{0,60}>", "", s)
    s = re.sub(r"[<>\"'`\\/;{}[\]|,，、]+", "", s).strip()
    if len(s) > 18:
        s = s[:18].strip()
    return s


def clamp_settings_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """对 PUT/PATCH /api/v2/settings 的所有数值、列表和字典字段做断根式边界钳制."""
    if not isinstance(payload, dict):
        raise ApiProblem(400, 2402, "invalid_settings", "设置格式无效", "请提交合法的 JSON 对象")
    cleaned: dict[str, Any] = {}
    for k, v in payload.items():
        key = clean_str(k, max_len=64)
        if not key or key == "data_dir":
            continue
        if key in SETTINGS_NUMERIC_BOUNDS:
            lo, hi, is_float = SETTINGS_NUMERIC_BOUNDS[key]
            try:
                num = float(v)
            except (TypeError, ValueError):
                raise ApiProblem(400, 2403, "invalid_number", f"参数 {key} 必须是数字", f"请将 {key} 设为 {lo} ~ {hi} 之间的数值")
            if num != num:  # NaN check
                num = lo
            clamped = max(lo, min(hi, num))
            cleaned[key] = round(clamped, 3) if is_float else int(round(clamped))
        elif key == "catalog_rules":
            from ..pipelines.catalog_rules import validate_catalog_rules

            try:
                cleaned[key] = validate_catalog_rules(v)
            except ValueError as exc:
                raise ApiProblem(400, 2402, "invalid_catalog_rules", "编目规则无效", str(exc)) from exc
        elif key == "shelf_rows" and isinstance(v, list):
            rows = [clean_tag_name(x) for x in v[:16]]
            cleaned[key] = [x for x in dict.fromkeys(rows) if x] or ["殿堂封神榜"]
        elif key == "assistant_names" and isinstance(v, dict):
            names = {}
            for rk in ("steward", "classifier", "writer", "companion"):
                if rk in v:
                    nm = clean_person_name(v[rk])[:12]
                    if nm:
                        names[rk] = nm
            if names:
                cleaned[key] = names
        elif isinstance(v, str):
            cleaned[key] = clean_str(v, max_len=2000, allow_multiline=True)
        elif isinstance(v, (bool, int, float)):
            cleaned[key] = v
        elif isinstance(v, (list, dict)):
            cleaned[key] = v
    return cleaned
