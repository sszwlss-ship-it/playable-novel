"""配置的读写与校验（设置页唯一的数据源）。

为什么单独一个文件：
    设置页要改的是"看法"，不是"口径"（`设置页-数据与交互规范` §一）。
    口径（片号基准、130 字、标记格式）在本文件里是**常量**，不接受写入；
    看法落在两份人写配置里：`配置/ui.json`、`配置/pipeline.json`。
    这两份文件不存在时返回默认值、**不写盘**，第一次 PUT 才落盘。

三类数据不混（同规范 §四）：
    配置 = ui / pipeline / taxonomy / art，人写，导出配置会带走
    状态 = 状态/state.json，由 user_state.py 写，不带走
    探测 = state.machine，每次启动现算，不带走

默认值的真身：
    pipeline 里的 450 / 700 / 75 / 50 / 闸门两个开关取自 `config.py`；
    temperature / requestTimeoutSec / maxTokens 取自 `run_novel.py` 的
    TEMPERATURE、call(timeout=1200)、call(max_tokens=700)。
    改那边的常量时，这里的默认值要跟着改，否则设置页会显示一个假数。

跑法：
    只被 library_server 调用，没有命令行入口。
"""
from __future__ import annotations

import json
import threading
from functools import wraps
from pathlib import Path
from typing import Any

import config

# ------------------------------------------------------------------ 路径

CONFIG_DIR = config.PROJECT_DIR / "配置"
UI_PATH = CONFIG_DIR / "ui.json"
PIPELINE_PATH = CONFIG_DIR / "pipeline.json"
ART_PATH = CONFIG_DIR / "art.json"
SERVICE_PATH = CONFIG_DIR / "service.json"
TAXONOMY_PATH = config.TAXONOMY_JSON
TAG_CACHE_FILES = ("打标结果明细.jsonl", "打标结果汇总.csv")

SCHEMA_VERSION = 1
_lock = threading.RLock()


def _serialized(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)
    return call


# ------------------------------------------------------------------ 默认值

def default_ui() -> dict:
    """界面偏好默认值。不含 updatedAt，落盘时才加。"""
    return {
        "schemaVersion": SCHEMA_VERSION,
        "theme": "gold",
        "gridCols": 3,
        "showHiddenDirs": False,
        "heroAutoplay": True,
        "fontSize": "中",
        "pollRunningMs": 2000,
        "pollIdleMs": 15000,
        "dimColors": {},      # 维度 id → #rrggbb；缺的由前端按调色板轮转
        "filterDims": None,   # None = 全部维度都进筛选栏
    }


def default_pipeline() -> dict:
    """生成参数默认值。注意这里写的是**现在代码里的真值**，不是文档里的样稿。"""
    return {
        "schemaVersion": SCHEMA_VERSION,
        "targetWordsMin": config.LEN_MIN,              # config.py
        "targetWordsMax": config.LEN_MAX,              # config.py
        "rewriteThreshold": config.QUALITY_THRESHOLD,  # config.py
        "qualityFloor": config.QUALITY_FLOOR,          # config.py
        "temperature": 0.3,                            # run_novel.TEMPERATURE
        "requestTimeoutSec": 1200,                     # run_novel.call(timeout=)
        "maxTokens": 1200,                             # 叙事模式原有生成预算
        "lengthGate": config.LEN_GATE,
        "enforceLengthGate": config.ENFORCE_LENGTH_GATE,
        "stages": default_stages(),
    }


# 七阶段：这里只列任务执行器真正认的 action。
# 封面由生图位置 `theme` 产出，沉浸页是共享页面，不再伪装成可开关阶段。
STAGE_ORDER = (
    ("raw", "原始", "读入 txt、识别编码与页头"),
    ("split", "切章", "生成 plan.json（片号基准，丢了不能重算）"),
    ("tag", "打标", "按词表出 CSV 与明细 jsonl"),
    ("recap", "解说", "逐片生成解说正文，追加写 md"),
    ("graph", "关系", "抽取人物节点与多幕关系"),
    ("dossier", "人物档案", "从关系与原文证据生成人物档案"),
    ("art", "生图", "按画面设定生成定妆、六槽与场景图"),
)
STAGE_IDS = tuple(s[0] for s in STAGE_ORDER)


def default_stages() -> dict:
    """默认全部启用；关掉某一项后任务执行器会在入队时拒绝。"""
    return {sid: True for sid in STAGE_IDS}


# 只读口径五项：只在页面上显示，PUT 一律拒绝（错误码 2009 config_readonly）
READONLY_ITEMS = (
    {"key": "chunkBase", "label": "片号基准", "value": "0 基",
     "note": "耗时质量.jsonl 的 chunk 从 0 起；md 标记与失败片日志从 1 起"},
    {"key": "progressRule", "label": "进度算法", "value": "read_progress ÷ chunks_total",
     "note": "正文 ≥130 字的片才算读过"},
    {"key": "bodyThreshold", "label": "正文有效阈值", "value": "≥130 字",
     "note": "低于它的片算空片，不计进度"},
    {"key": "markerFormat", "label": "标记格式", "value": "<!-- chunk N -->",
     "note": "写正文靠它定位，改了旧产物全部对不上"},
    {"key": "bookId", "label": "书 ID", "value": "取输入文件名",
     "note": "《北岸来信》带书名号，山口邮局不带，因为文件名如此"},
)


# ------------------------------------------------------------------ 底层读写

def load_json(path: Path) -> dict | None:
    """读 JSON；不存在或解析失败一律返回 None（损坏不抛，交给调用方用默认值）。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_json_atomic(path: Path, data: dict) -> None:
    """先写 .tmp 再替换，中途断电不会留下半个文件。"""
    from process_utils import replace_file

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_bytes(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
    replace_file(tmp, path)


def now_iso() -> str:
    from datetime import datetime
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _stamp(data: dict) -> dict:
    """落盘前补 schemaVersion 与 updatedAt。"""
    data["schemaVersion"] = SCHEMA_VERSION
    data["updatedAt"] = now_iso()
    return data


# ------------------------------------------------------------------ 合并视图

def effective_ui() -> dict:
    """默认值 ← 文件覆盖。只认默认值里出现过的键，脏键丢弃。"""
    ui = default_ui()
    stored = load_json(UI_PATH) or {}
    for key in ui:
        if key in stored:
            ui[key] = stored[key]
    if not isinstance(ui.get("dimColors"), dict):
        ui["dimColors"] = {}
    if ui.get("filterDims") is not None and not isinstance(ui["filterDims"], list):
        ui["filterDims"] = None
    return ui


def effective_pipeline() -> dict:
    pipe = default_pipeline()
    stored = load_json(PIPELINE_PATH) or {}
    for key in pipe:
        if key in stored:
            pipe[key] = stored[key]
    stages = default_stages()
    if isinstance(pipe.get("stages"), dict):
        for sid in STAGE_IDS:
            if isinstance(pipe["stages"].get(sid), bool):
                stages[sid] = pipe["stages"][sid]
    pipe["stages"] = stages
    return pipe


def read_taxonomy() -> dict:
    return load_json(TAXONOMY_PATH) or {}


def art_summary() -> dict:
    """生图档案只给摘要：设置页不编辑它，只显示有几个可用档案。"""
    art = load_json(ART_PATH) or {}
    models = art.get("models") or []
    if not isinstance(models, list):
        models = []
    visible = [m for m in models if isinstance(m, dict) and m.get("visible", True)]
    default = art.get("default_profile")
    ids = {m.get("id") for m in visible}
    if default not in ids:
        preferred = next((pid for pid in ("moss_image", "qwen21_edit") if pid in ids), None)
        if preferred:
            default = preferred
        else:
            pool = [m for m in visible if m.get("enabled")] or visible
            default = pool[0].get("id") if pool else default
    return {
        "exists": bool(art),
        "defaultProfile": default,
        "count": len(visible),
        "profiles": [
            {"id": m.get("id"), "display": m.get("display"),
             "enabled": bool(m.get("enabled", True))}
            for m in visible
        ],
    }


def stages_view() -> list:
    """七阶段视图。task_runner 在入队时读这些开关，所以 wired 为真。"""
    enabled = effective_pipeline()["stages"]
    return [
        {"id": sid, "label": label, "desc": desc,
         "enabled": bool(enabled.get(sid)), "wired": True,
         "toggleable": sid in ("tag", "recap", "graph", "dossier", "art")}
        for sid, label, desc in STAGE_ORDER
    ]


def model_summary() -> dict:
    """默认文本模型：service.json 的 model 优先，没写就跟 config.ACTIVE_MODEL。"""
    saved = (load_json(SERVICE_PATH) or {}).get("model")
    active = saved if saved in config.MODEL_PROFILES else config.ACTIVE_MODEL
    return {
        "active": active,
        "label": config.MODEL_PROFILES.get(active, {}).get("label", ""),
        "profiles": [{"id": key, "label": row.get("label", key)}
                     for key, row in config.MODEL_PROFILES.items()],
    }


def get_config() -> dict:
    """GET /api/config 的完整返回体。"""
    return {
        "schemaVersion": SCHEMA_VERSION,
        "taxonomy": read_taxonomy(),
        "ui": effective_ui(),
        "pipeline": effective_pipeline(),
        "stages": stages_view(),
        "art": art_summary(),
        "readonly": [dict(item) for item in READONLY_ITEMS],
        "model": model_summary(),
        "files": {
            "taxonomy": {"path": "配置/taxonomy.json", "exists": TAXONOMY_PATH.exists()},
            "ui": {"path": "配置/ui.json", "exists": UI_PATH.exists()},
            "pipeline": {"path": "配置/pipeline.json", "exists": PIPELINE_PATH.exists()},
            "art": {"path": "配置/art.json", "exists": ART_PATH.exists()},
        },
        # 生成参数已经落盘，但流水线还读 config.py 常量——页面照实提示
        "pipelineWired": True,
    }


# ------------------------------------------------------------------ 校验

class ConfigError(ValueError):
    """校验没过。problems 是给人看的短句，readonly 表示撞了只读口径。"""

    def __init__(self, problems: list, readonly: bool = False):
        super().__init__("；".join(problems))
        self.problems = problems
        self.readonly = readonly


def _is_hex_color(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 7 or not value.startswith("#"):
        return False
    return all(c in "0123456789abcdefABCDEF" for c in value[1:])


def validate_ui(data: Any, taxonomy: dict = None) -> list:
    problems = []
    if not isinstance(data, dict):
        return ["ui 必须是一个对象"]
    allowed = set(default_ui()) | {"updatedAt"}
    for key in data:
        if key not in allowed:
            problems.append(f"ui 里没有这个键：{key}")

    if "gridCols" in data and not (
            isinstance(data["gridCols"], int) and not isinstance(data["gridCols"], bool)
            and 1 <= data["gridCols"] <= 4):
        problems.append("gridCols 必须是 1–4 的整数")
    if "fontSize" in data and data["fontSize"] not in ("小", "中", "大"):
        problems.append("fontSize 只能是 小 / 中 / 大")
    for key in ("showHiddenDirs", "heroAutoplay"):
        if key in data and not isinstance(data[key], bool):
            problems.append(f"{key} 必须是 true / false")
    for key in ("pollRunningMs", "pollIdleMs"):
        if key in data and not (
                isinstance(data[key], int) and not isinstance(data[key], bool)
                and 500 <= data[key] <= 60000):
            problems.append(f"{key} 必须是 500–60000 的整数毫秒")
    if "theme" in data and not (isinstance(data["theme"], str) and data["theme"].strip()):
        problems.append("theme 不能为空")
    if "dimColors" in data:
        colors = data["dimColors"]
        if not isinstance(colors, dict):
            problems.append("dimColors 必须是 维度id → #rrggbb 的对象")
        else:
            for dim_id, color in colors.items():
                if not _is_hex_color(color):
                    problems.append(f"dimColors.{dim_id} 不是 #rrggbb 颜色")
    if "filterDims" in data and data["filterDims"] is not None:
        dims = data["filterDims"]
        if not isinstance(dims, list) or not all(isinstance(d, str) for d in dims):
            problems.append("filterDims 必须是维度 id 数组或 null")
        elif taxonomy:
            known = set((taxonomy.get("dimensions") or {}).keys())
            unknown = [d for d in dims if d not in known]
            if unknown:
                problems.append(f"filterDims 里有词表里没有的维度：{', '.join(unknown)}")
    return problems


def validate_pipeline(data: Any) -> list:
    problems = []
    if not isinstance(data, dict):
        return ["pipeline 必须是一个对象"]
    allowed = set(default_pipeline()) | {"updatedAt"}
    for key in data:
        if key not in allowed:
            problems.append(f"pipeline 里没有这个键：{key}")

    def num(key, lo, hi, integer=False):
        if key not in data:
            return
        val = data[key]
        ok_type = isinstance(val, int) if integer else isinstance(val, (int, float))
        if isinstance(val, bool) or not ok_type or not (lo <= val <= hi):
            problems.append(f"{key} 必须在 {lo}–{hi} 之间")

    num("targetWordsMin", 100, 1200, integer=True)
    num("targetWordsMax", 200, 1500, integer=True)
    if isinstance(data.get("targetWordsMin"), int) and isinstance(data.get("targetWordsMax"), int):
        if data["targetWordsMin"] >= data["targetWordsMax"]:
            problems.append("targetWordsMin 必须小于 targetWordsMax")
    num("rewriteThreshold", 0, 100, integer=True)
    num("qualityFloor", 0, 100, integer=True)
    if isinstance(data.get("qualityFloor"), int) and isinstance(data.get("rewriteThreshold"), int):
        if data["qualityFloor"] > data["rewriteThreshold"]:
            problems.append("qualityFloor 不能高于 rewriteThreshold，否则低分片一律拒收")
    num("temperature", 0, 2)
    num("requestTimeoutSec", 30, 3600, integer=True)
    num("maxTokens", 100, 8000, integer=True)
    for key in ("lengthGate", "enforceLengthGate"):
        if key in data and not isinstance(data[key], bool):
            problems.append(f"{key} 必须是 true / false")
    if "stages" in data:
        stages = data["stages"]
        if not isinstance(stages, dict):
            problems.append("stages 必须是 阶段id → true/false 的对象")
        else:
            for sid, val in stages.items():
                if sid not in STAGE_IDS:
                    problems.append(f"不认识的阶段：{sid}")
                elif not isinstance(val, bool):
                    problems.append(f"stages.{sid} 必须是 true / false")
    return problems


def validate_taxonomy(data: Any) -> list:
    """四条：dimensions 非空；options 非空且无重复；disabled_options ⊆ options；
    rule_hint 非空（空 hint 会让打标全靠语义猜）。分流维度按 pools 逐个查。"""
    problems = []
    if not isinstance(data, dict):
        return ["taxonomy 必须是一个对象"]
    dims = data.get("dimensions")
    if not isinstance(dims, dict) or not dims:
        return ["dimensions 不能为空"]

    for dim_id, dim in dims.items():
        if not isinstance(dim, dict):
            problems.append(f"{dim_id} 不是一个对象")
            continue
        hint = dim.get("rule_hint")
        if not isinstance(hint, str) or not hint.strip():
            problems.append(f"{dim_id} 缺 rule_hint")

        options = dim.get("options")
        pools = dim.get("pools")
        if options is None and pools is None:
            # 布尔维度本来就没有候选词（如「中后期跨界换地图」）
            if dim.get("type") == "boolean":
                if dim.get("disabled_options"):
                    problems.append(f"{dim_id} 是布尔维度，不该有 disabled_options")
                continue
            problems.append(f"{dim_id} 既没有 options 也没有 pools")
            continue

        all_values = []
        if options is not None:
            if not isinstance(options, list) or not options:
                problems.append(f"{dim_id}.options 不能为空")
                options = []
            elif len(set(options)) != len(options):
                problems.append(f"{dim_id}.options 有重复项")
            all_values.extend(options)
        if pools is not None:
            if not isinstance(pools, dict) or not pools:
                problems.append(f"{dim_id}.pools 不能为空")
                pools = {}
            for pool_name, values in pools.items():
                if not isinstance(values, list) or not values:
                    problems.append(f"{dim_id}.pools[{pool_name}] 不能为空")
                    continue
                if len(set(values)) != len(values):
                    problems.append(f"{dim_id}.pools[{pool_name}] 有重复项")
                all_values.extend(values)

        disabled = dim.get("disabled_options")
        if disabled is not None:
            if not isinstance(disabled, list):
                problems.append(f"{dim_id}.disabled_options 必须是数组")
            else:
                extra = [v for v in disabled if v not in all_values]
                if extra:
                    problems.append(
                        f"{dim_id}.disabled_options 里有不存在的选项：{', '.join(map(str, extra))}")
    return problems


# ------------------------------------------------------------------ 写入

@_serialized
def update_section(section: str, data: Any) -> dict:
    """按 section 校验并原子写。返回给客户端的收尾信息。

    raises ConfigError：校验失败或撞只读口径。校验失败**不落盘**。
    """
    section = str(section or "").strip()

    if section == "taxonomy":
        problems = validate_taxonomy(data)
        if problems:
            raise ConfigError(problems)
        payload = dict(data)
        write_json_atomic(TAXONOMY_PATH, payload)
        # 词表改了，旧 CSV 不会被断点跳过 → 必须重跑打标并先删缓存
        return {"ok": True, "section": section, "needsRetag": True,
                "updatedAt": now_iso()}

    if section == "ui":
        if isinstance(data, dict) and isinstance(data.get("fontSize"), str):
            data = dict(data, fontSize={"sm": "小", "base": "中", "lg": "大"}.get(data["fontSize"], data["fontSize"]))
        problems = validate_ui(data, read_taxonomy())
        if problems:
            raise ConfigError(problems)
        merged = effective_ui()
        merged.update({k: v for k, v in data.items() if k != "updatedAt"})
        write_json_atomic(UI_PATH, _stamp(merged))
        return {"ok": True, "section": section, "updatedAt": merged["updatedAt"]}

    if section in ("pipeline", "stages"):
        patch = data if section == "pipeline" else {"stages": data}
        problems = validate_pipeline(patch)
        if problems:
            raise ConfigError(problems)
        merged = effective_pipeline()
        for key, val in patch.items():
            if key == "stages":
                merged["stages"].update(val)
            else:
                merged[key] = val
        problems = validate_pipeline(merged)
        if problems:
            raise ConfigError(problems)
        write_json_atomic(PIPELINE_PATH, _stamp(merged))
        return {"ok": True, "section": section, "updatedAt": merged["updatedAt"]}

    if section == "readonly":
        raise ConfigError(["这些是口径项，只能在代码里改"], readonly=True)

    if section == "model":
        name = data.get("active") if isinstance(data, dict) else data
        if not isinstance(name, str) or name not in config.MODEL_PROFILES:
            raise ConfigError(["未知模型档案"])
        payload = load_json(SERVICE_PATH) or {}
        payload["model"] = name
        write_json_atomic(SERVICE_PATH, payload)
        return {"ok": True, "section": section, "active": name, "updatedAt": now_iso()}

    if section in ("art",):
        raise ConfigError([f"本期不通过接口写 {section}"])

    raise ConfigError([f"不认识的配置段：{section or '(空)'}"])


@_serialized
def reset_section(section: str) -> dict:
    """恢复默认。

    ui / pipeline / all  —— 重写默认值文件
    taxonomy             —— **不重置词表**，只删打标缓存（旧 CSV 不删就永远读不到新词表）
    """
    section = str(section or "").strip()

    if section == "ui":
        write_json_atomic(UI_PATH, _stamp(default_ui()))
        return {"ok": True, "section": "ui", "restored": True}

    if section == "pipeline":
        write_json_atomic(PIPELINE_PATH, _stamp(default_pipeline()))
        return {"ok": True, "section": "pipeline", "restored": True}

    if section == "all":
        write_json_atomic(UI_PATH, _stamp(default_ui()))
        write_json_atomic(PIPELINE_PATH, _stamp(default_pipeline()))
        return {"ok": True, "section": "all", "restored": True}

    if section == "taxonomy":
        removed = clear_tag_cache()
        return {"ok": True, "section": "taxonomy", "restored": False,
                "cleared": removed, "files": list(TAG_CACHE_FILES)}

    raise ConfigError([f"这一段不支持恢复默认：{section or '(空)'}"])


def clear_tag_cache() -> int:
    """删 标签/ 下的打标缓存，返回删掉的文件数。文件不存在不算错。"""
    removed = 0
    for name in TAG_CACHE_FILES:
        target = Path(config.TAGS_DIR) / name
        try:
            target.unlink()
            removed += 1
        except FileNotFoundError:
            continue
        except OSError:
            continue
    return removed


# ------------------------------------------------------------------ 消费者

def filter_dim_index(taxonomy: dict = None) -> dict:
    """标签值 → 维度 id。分流维度把所有 pool 的值都算进去。"""
    taxonomy = taxonomy if taxonomy is not None else read_taxonomy()
    index = {}
    for dim_id, dim in (taxonomy.get("dimensions") or {}).items():
        if not isinstance(dim, dict):
            continue
        for value in dim.get("options") or []:
            index.setdefault(value, dim_id)
        for values in (dim.get("pools") or {}).values():
            for value in values or []:
                index.setdefault(value, dim_id)
    return index


def filter_visible_tags(tags: list, taxonomy: dict = None, ui: dict = None) -> list:
    """按 ui.filterDims 收敛书架筛选栏的标签。

    filterDims 为 None → 全放行（现状）；
    词表里查不到的标签（手工标签等）一律放行，不能因为查不到就藏起来。
    """
    ui = ui if ui is not None else effective_ui()
    dims = ui.get("filterDims")
    if not isinstance(dims, list):
        return list(tags)
    enabled = set(dims)
    index = filter_dim_index(taxonomy)
    return [t for t in tags if index.get(t) is None or index.get(t) in enabled]
