# -*- coding: utf-8 -*-
"""全局配置：路径、模型、书名 -> 解说文件映射。

换机器、换目录只改这一个文件，其它脚本一律从这里取。
"""
from pathlib import Path
import json
import os
import re

SRC_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SRC_DIR.parent
PATHS_LOCAL = PROJECT_DIR / "配置" / "paths.local.json"

# 所有项目路径集中在这里，换电脑或接入 Obsidian 时只需要修改本段。
TOOLS = PROJECT_DIR

# ---------- 数据 ----------
# 默认使用项目内目录。便携版或迁移期可以在 paths.local.json 中把原文源
# 指向旧项目，产物仍写入本项目的 输出/，这样旧生产目录保持只读。
ROOT = PROJECT_DIR / "输入"
OUT_DIR = PROJECT_DIR / "输出"
PROJECTS_DIR = OUT_DIR
PROMPTS = PROJECT_DIR / "提示词"
QUALITY_LOG = OUT_DIR / "质量.log"
QUALITY_LOG_FALLBACK = PROJECT_DIR / "记录" / "质量.log"
PLAN_FALLBACK_DIR = PROJECT_DIR / "计划"

# ---------- 网页前端（数据契约-v1 §一） ----------
# books.json 是生成物，不入库；state.json 是人工状态，也不入库。
FRONTEND_DIR = PROJECT_DIR / "前端展示"
COVERS_DIR = FRONTEND_DIR / "assets" / "covers"
BOOKS_JSON = FRONTEND_DIR / "books.json"
BOOKS_META = PROJECT_DIR / "配置" / "books_meta.json"   # 人写的作者/简介/配色，可缺
BOOK_TAGS = PROJECT_DIR / "配置" / "book_tags.json"     # 逐书人工标签覆盖，可缺
TAGS_DIR = PROJECT_DIR / "标签"
TAXONOMY_JSON = PROJECT_DIR / "配置" / "taxonomy.json"
STATE_PATH = PROJECT_DIR / "配置" / "state.json"

# ---------- 本地抠图 ----------
# ISNet 通用抠图权重，放 工具/models/（权重不入库）。
# 文件缺失或 numpy/onnxruntime 未装时，art_image 自动退回色度抠图。
MATTE_MODEL = PROJECT_DIR / "工具" / "models" / "isnet-general-use.onnx"

# ---------- 推理服务 ----------
HOST = "127.0.0.1"
PORT = 1234          # llama-server
LIBRARY_PORT = 8766  # 图书网页服务，别用 1234，两个服务要同时活着；8765 常被 Clash 占用
SERVER = f"http://{HOST}:{PORT}"
BASE = SERVER + "/v1/chat/completions"
MODEL_NAME = "local"

# ---------- 输出质量 ----------
# 首次生成后只对低于此分数的片段重写一次，避免无条件重复调用模型。
QUALITY_THRESHOLD = 75
# 低于这个分数直接拒收、记失败片。长度超标只扣到 67，不会被拒收。
QUALITY_FLOOR = 50
# 正文长度目标，与 prompts/解说_12B.txt 里的「450—650 字」对齐。
# 偏差一档扣 8 分、两档 15 分、再远 25 分，足以触发一次重写但不会拒收。
LEN_MIN = 450
LEN_MAX = 700
# 长度偏离先记录，不默认触发重写。重写会重新采样，容易造成同一片内容漂移。
ENFORCE_LENGTH_GATE = False
# 长度闸门开关。关掉后退回旧项目的行为：只按结构/重复/禁用词打分，不管长短。
# 用于做「长度规则到底有没有用」的对照实验，命令行 --no-length-gate 可临时关闭。
LEN_GATE = True

BACKEND = PROJECT_DIR / "runtime" / "llama"
VENDOR = PROJECT_DIR / "runtime" / "llama" / "vendor"
# 档案里有两个键**代码不读、仅供人看**，改动前先看这里的说明：
#   context_note   —— 这个模型的上下文上限是怎么定的（元数据 vs 实配）
#   native_context —— 模型元数据的原生上限，配 context 时不要超过它
# 它们不参与任何计算，删掉不会改变行为，但会丢掉「131072 是怎么来的」这条知识。
MODEL_PROFILES = {
    "gemma12b": {
        "label": "Gemma 4 12B",
        "model": "models/gemma12b.gguf",
        "draft": "models/gemma12b-draft.gguf",
        "context": 131072,
        "context_note": "元数据上限 262144 tokens；配置 128K，显存占用以实测为准",
        "native_context": 262144,
        "max_chunk_chars": 45000,
        "prompt": "解说_12B.txt",
    },
    "qwen14b": {
        "label": "Qwen 3 14B",
        "model": "models/qwen14b.gguf",
        "draft": None,
        "context": 40960,
        "context_note": "元数据上限 40960 tokens；配置 40K，显存占用待实测",
        "native_context": 40960,
        "max_chunk_chars": 22000,
        "prompt": "解说_12B.txt",
    },
    "qwen35_9b": {
        "label": "Qwen 3.5 9B",
        "model": "models/Qwen3.5-9B-Uncensored-HauhauCS-Aggressive-Q4_K_M.gguf",
        "draft": None,
        "context": 131072,
        "context_note": "元数据上限 262144 tokens；配置 128K，显存占用待实测",
        "native_context": 262144,
        "max_chunk_chars": 45000,
        "prompt": "解说_12B.txt",
    },
    "gemma4e4b": {
        "label": "Gemma 4 E4B",
        "model": "models/gemma4e4b.gguf",
        "draft": None,
        "context": 131072,
        "context_note": "元数据上限 131072 tokens；配置 128K，显存占用待实测",
        "native_context": 131072,
        "max_chunk_chars": 40000,
        "prompt": "解说_12B.txt",
    },
    "gemma26b": {
        "label": "Gemma 4 26B（重）",
        "model": "models/gemma26b.gguf",
        "draft": None,
        "context": 65536,
        "context_note": "元数据上限 262144 tokens；配置 64K，部分层使用 CPU，待实测",
        "native_context": 262144,
        "gpu_layers": 16,
        "max_chunk_chars": 28000,
        "prompt": "解说_12B.txt",
    },
    "qwen36_35b": {
        "label": "Qwen 3.6 35B（重）",
        "model": "models/qwen36_35b.gguf",
        "draft": None,
        "context": 65536,
        "context_note": "元数据上限 262144 tokens；配置 64K，部分层使用 CPU，待实测",
        "native_context": 262144,
        # 35B Q4 在 16GB 卡上让 llama.cpp 按显存自动决定 GPU 层数。
        "gpu_layers": "auto",
        "fit": True,
        "cache_type_k": "q4_0",
        "cache_type_v": "q4_0",
        "batch": 512,
        "ubatch": 128,
        "max_chunk_chars": 28000,
        # 记录 2026-12-01 23:40：35B + 长版提示词是目前最好的组合。
        "prompt": "解说_12B_长版.txt",
    },
    "qwen4_35b": {
        "label": "Qwen 4 35B A3B（重）",
        "model": "models/qwen4_35b.gguf",
        # 视觉问答用；不带 mmproj 时 /v1/models 只报 text，图会被忽略。
        "mmproj": "models/qwen4_35b-mmproj.gguf",
        "vision_context": 65536,
        "draft": None,
        # LM Studio 自带的 llama.cpp 2.70 不认识 qwen4 分词器，必须用 b13032。
        "backend": "runtime/llama",
        "context": 262144,
        "context_note": "原生 1M；256K 是实测甜点：21.7 tok/s、显存 14.5GB。"
                        "本仓对照：关系 256K 命中 8/13，32K 只有 4/13；"
                        "解说各档耗时差约 10-18%，质量波动主要来自字数预算",

        "native_context": 1048576,
        "gpu_layers": 99,
        "cache_type_k": "q8_0",
        "cache_type_v": "q8_0",
        # 43 层 MoE 专家里 38 层留 CPU，配 4GiB 专家缓存；线程吃满 3700X。
        "n_cpu_moe": 38,
        "moe_cache_mib": 4096,
        "threads": 16,
        "lazy_mode": "auto",
        # b13032 没有 --reasoning off，用预算 0 关思考。
        "reasoning_off": "budget",
        # 与探索报告一致：默认 2048/512，预填充才跑得满。
        "batch": 2048,
        "ubatch": 512,
        "max_chunk_chars": 45000,
        # 长版提示词会被 check_output 的“结尾疑似被截断”拒收（实测两次），
        # 12B 版在 256K 下一次通过、事实也全对。
        "prompt": "解说_12B.txt",
    },
}


def _load_local_paths():
    try:
        data = json.loads(PATHS_LOCAL.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _portable_path(value):
    path = Path(str(value))
    return path if path.is_absolute() else PROJECT_DIR / path


_LOCAL_PATHS = _load_local_paths()
_local_root = _LOCAL_PATHS.get("root") or _LOCAL_PATHS.get("source_root")
if _local_root:
    ROOT = _portable_path(_local_root)
_local_out = _LOCAL_PATHS.get("out_dir")
if _local_out:
    OUT_DIR = _portable_path(_local_out)
PROJECTS_DIR = OUT_DIR
QUALITY_LOG = OUT_DIR / "质量.log"
_LOCAL_MODELS = _LOCAL_PATHS.get("models") if isinstance(_LOCAL_PATHS.get("models"), dict) else {}
for _name, _profile in MODEL_PROFILES.items():
    if _name in _LOCAL_MODELS and _LOCAL_MODELS[_name]:
        _profile["model"] = str(_portable_path(_LOCAL_MODELS[_name]))
    if _profile.get("draft") and isinstance(_profile["draft"], str) and _profile["draft"].startswith("models/"):
        _profile["draft"] = str(_portable_path(_profile["draft"]))
_local_backend = _LOCAL_PATHS.get("llama_backend")
_local_vendor = _LOCAL_PATHS.get("vendor")
if _local_backend:
    BACKEND = _portable_path(_local_backend)
if _local_vendor:
    VENDOR = _portable_path(_local_vendor)

_ACTIVE_FILE = TOOLS / "当前模型.txt"
_saved = _ACTIVE_FILE.read_text(encoding="utf-8").strip() if _ACTIVE_FILE.exists() else ""
ACTIVE_MODEL = _saved if _saved in MODEL_PROFILES else "gemma12b"
if os.environ.get("NOVEL_ACTIVE_MODEL") in MODEL_PROFILES:
    ACTIVE_MODEL = os.environ["NOVEL_ACTIVE_MODEL"]


def activate_model(name, persist=True):
    global ACTIVE_MODEL, MODEL_NAME, MODEL, DRAFT
    if name not in MODEL_PROFILES:
        raise KeyError(f"未知模型档案：{name}")
    p = MODEL_PROFILES[name]
    ACTIVE_MODEL = name
    MODEL_NAME = "local"
    MODEL = p["model"]
    DRAFT = p.get("draft")
    if persist:
        _ACTIVE_FILE.write_text(name + "\n", encoding="utf-8")


# MODEL / DRAFT 由 activate_model 回填，**当前没有任何代码读它们**
# （推理一律走 MODEL_NAME="local"，模型由服务端决定）。
# 保留是为了兼容可能已经引用 config.MODEL 的外部脚本；新代码请用
# MODEL_PROFILES[ACTIVE_MODEL]["model"]。确认没有外部引用后可以删掉。
MODEL = ""
DRAFT = None
activate_model(ACTIVE_MODEL, persist=False)

# 按工序指定模型档案；文件不存在或某项为空时，沿用服务实际加载的模型。
# 这样做是为了让「解说用 gemma、抽取用 qwen4」可以共存，而不必改全局 当前模型.txt。
STAGE_MODELS_PATH = PROJECT_DIR / "配置" / "阶段模型.json"
MODELS_PATH = PROJECT_DIR / "配置" / "models.json"
MODELS_LOCAL_PATH = PROJECT_DIR / "配置" / "models.local.json"


def _load_json_object(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _merge_model_files():
    """加载公共模型档案与本机覆盖，旧内置档案作为最后的兼容回退。"""
    public = _load_json_object(MODELS_PATH).get("profiles")
    local = _load_json_object(MODELS_LOCAL_PATH).get("profiles")
    if not isinstance(public, dict):
        public = {}
    if not isinstance(local, dict):
        local = {}
    if public:
        merged = {}
        for name, profile in public.items():
            if not isinstance(profile, dict):
                continue
            merged[name] = dict(profile)
            override = local.get(name) if isinstance(local.get(name), dict) else {}
            merged[name].update(override)
        for name, profile in MODEL_PROFILES.items():
            if name not in merged:
                merged[name] = dict(profile)
        # 本机路径覆盖公共档案。便携版通常由 paths.local.json 提供路径，
        # 开发机则可用 models.local.json 保存完整覆盖。
        for name, override in _LOCAL_MODELS.items():
            if name in merged and isinstance(override, str) and override:
                merged[name]["model"] = str(_portable_path(override))
        for profile in merged.values():
            if not isinstance(profile, dict):
                continue
            for key in ("model", "draft", "mmproj", "backend"):
                value = profile.get(key)
                if isinstance(value, str) and value and not Path(value).is_absolute():
                    profile[key] = str(_portable_path(value))
        MODEL_PROFILES.clear()
        MODEL_PROFILES.update(merged)


_merge_model_files()
activate_model(ACTIVE_MODEL, persist=False)


def stage_model(stage):
    try:
        data = json.loads(STAGE_MODELS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    name = str(data.get(stage) or "").strip()
    return name if name in MODEL_PROFILES else ""

# ---------- 书名 -> 解说文件 ----------
# 命名规则只有一条：<书名>_解说.md，放在 输出/<书名>/ 下。
# 不再维护别名表——历史上那张表只登记过一本已经不在的书。
def _output_name(stem):
    return f"{stem}_解说.md"


def project_dir(stem):
    """每本新书的独立工作目录；保留旧平铺文件的兼容读取。

    入参可以是裸书名，也可以是「书名_解说.md」形式，一律先剥成裸书名。
    project_log 走同一个函数，保证两者落到同一个目录。
    """
    name = Path(str(stem)).name
    name = re.sub(r"_解说(\.md)?$", "", name)
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .") or "未命名"
    return PROJECTS_DIR / safe


def project_board(stem):
    return project_dir(stem) / "进度看板.md"


def project_log(stem, name):
    stem = Path(str(stem)).name
    stem = re.sub(r"_解说(\.md)?$", "", stem)
    return project_dir(stem) / name


def temporal_json_path(stem):
    """人物关系图谱数据。唯一一份，2026-12-03 起不再有 v1 那份 人物关系.json。"""
    return project_dir(stem) / "人物关系-多幕.json"


def temporal_html_path(stem):
    """人物关系全景图：单文件 HTML，零外网依赖。"""
    return project_dir(stem) / "人物全景图-多幕.html"


def iter_mds():
    """同时发现旧平铺稿和项目文件夹内的稿件。"""
    return sorted(set(OUT_DIR.glob("*_解说.md")) |
                  set(PROJECTS_DIR.glob("*/*_解说.md")))


def find_md(stem):
    """书名 -> 已有解说文件；没有返回 None。

    app / status / run_folder 都调这一个函数，避免三处各猜一套。
    顺序：登记表 -> 全名 -> 唯一子串（兼容早期手改过名字的文件）。
    """
    for name in dict.fromkeys((_output_name(stem), f"{stem}_解说.md")):
        for p in (OUT_DIR / name, project_dir(stem) / name):
            if p.exists():
                return p
    best, score = None, 0
    for md in iter_mds():
        # A/B 实验产物必须隔离，不能被当成主稿继续写入。
        if "_AB_" in md.parent.name or "_AB_" in md.name:
            continue
        short = md.stem.replace("_解说", "")
        if (short in stem or stem in short) and len(short) > score:
            best, score = md, len(short)
    return best


def out_path(stem):
    """这本书该读写的解说文件：已有文件优先，否则按登记表新建。"""
    p = find_md(stem)
    if p:
        return p
    return project_dir(stem) / _output_name(stem)


def ensure_dirs():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
