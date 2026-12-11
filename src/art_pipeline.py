"""用配置中的图片规格和参考图驱动 ComfyUI。"""
import hashlib
import io
import json
import re
import time
import uuid
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import art_api
import art_assets
from character_data import dossier_ready, human_nodes, is_pet
import config
from process_utils import replace_file
import site_config
from content_values import clean_missing


MAX_IMAGE_BYTES = 32 * 1024 * 1024

# 后处理算法版本。改抠图、去溢色、透明发布任一逻辑都要改这里，
# 否则 renderDigest 会和旧记录相同，整批图被缓存短路、根本不重跑。
RENDER_VERSION = "matte-5"


class ArtError(ValueError):
    pass


class ArtCancelled(Exception):
    pass


class ComfyClient:
    def __init__(self, url):
        parsed = urlsplit(url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"} \
                or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ArtError("生图服务地址须为本机 ComfyUI 的 HTTP 地址")
        self.url = url.rstrip("/")
        self.opener = build_opener(ProxyHandler({}))

    def request(self, path, data=None, *, raw=False, content_type="application/json", timeout=8):
        if data is not None and not isinstance(data, bytes):
            data = json.dumps(data).encode("utf-8")
        request = Request(self.url + path, data=data, headers={"Content-Type": content_type})
        try:
            with self.opener.open(request, timeout=timeout) as response:
                payload = response.read(MAX_IMAGE_BYTES + 1)
        except HTTPError as error:
            if path == "/prompt" and error.code == 400:
                raise ArtError("ComfyUI 拒绝执行所选工作流。请检查该图片档的权重和节点是否已安装，再重新提交。") from error
            raise ArtError(f"ComfyUI 请求失败（HTTP {error.code}）。请确认本机服务可用，并尝试单独重跑这个图片位置。") from error
        except (URLError, TimeoutError, OSError) as error:
            raise ArtError("无法连接本机 ComfyUI，请先启动服务。") from error
        if len(payload) > MAX_IMAGE_BYTES:
            raise ArtError("ComfyUI 返回内容超过大小限制")
        if raw:
            return payload
        try:
            return json.loads(payload) if payload else {}
        except ValueError as error:
            raise ArtError("ComfyUI 返回了无法读取的内容") from error

    def missing_models(self, profile):
        names = (("UNETLoader", "unet_name", "diffusion"),
                 ("CLIPLoader", "clip_name", "encoder"), ("VAELoader", "vae_name", "autoencoder"))
        if profile.get("ckpt"):
            names = (("CheckpointLoaderSimple", "ckpt_name", "ckpt"),)
        missing = []
        for node, key, field in names:
            spec = self.request("/object_info/" + node).get(node, {})
            options = spec.get("input", {}).get("required", {}).get(key, [])
            available = options[0] if options and isinstance(options[0], list) else (
                options[1].get("options", []) if len(options) > 1 else [])
            if profile[field] not in available:
                missing.append(profile[field])
        return missing

    def upload_reference(self, image):
        boundary = uuid.uuid4().hex
        name = image.name
        content = image.read_bytes()
        head = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\n'
                'Content-Type: image/webp\r\n\r\n').encode("ascii")
        tail = (f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="subfolder"\r\n\r\nNovelLibrary\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n--{boundary}--\r\n').encode("ascii")
        result = self.request("/upload/image", head + content + tail,
                              content_type=f"multipart/form-data; boundary={boundary}")
        if result.get("type") != "input" or result.get("name") != name or result.get("subfolder") != "NovelLibrary":
            raise ArtError("ComfyUI 未确认参考图上传")
        return "NovelLibrary/" + name

    def busy(self, *, timeout=8):
        queue = self.request("/queue", timeout=timeout)
        return bool(queue.get("queue_running") or queue.get("queue_pending"))

    def has_node(self, name, *, timeout=8):
        try:
            info = self.request("/object_info/" + quote(name, safe=""), timeout=timeout)
        except ArtError:
            return False
        return name in info

    def cancel(self, prompt_id):
        self.request("/queue", {"delete": [prompt_id]})
        self.request("/interrupt", {"prompt_id": prompt_id})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            queue = self.request("/queue")
            if not any(item[1] == prompt_id for key in ("queue_running", "queue_pending") for item in queue.get(key, [])):
                return
            time.sleep(0.25)
        raise ArtError("已请求取消，ComfyUI 仍在释放当前任务，请检查 ComfyUI 状态。")


def load_settings():
    settings = art_assets.read_json(site_config.ART_PATH)
    if not settings.get("models") or not settings.get("targets"):
        raise ArtError("缺少可读取的生图配置")
    prompt_file = (config.PROJECT_DIR / settings["prompt_presets"]).resolve()
    if config.PROJECT_DIR.resolve() not in prompt_file.parents:
        raise ArtError("提示词文件须位于项目内")
    settings["prompts"] = art_assets.read_json(prompt_file)
    if not set(settings["targets"]) <= set(settings["prompts"].get("targets") or {}):
        raise ArtError("图片位置缺少对应的提示词模板")
    return settings


def workflow_path(settings, profile, reference=False, target=None):
    spec = settings["targets"].get(target, {})
    name = (spec.get("workflows") or {}).get(profile["id"]) or profile.get("reference_workflow" if reference else "workflow")
    parent = (config.PROJECT_DIR / settings["workflow_dir"]).resolve()
    if not isinstance(name, str) or not name.endswith(".json") or config.PROJECT_DIR.resolve() not in parent.parents:
        return None
    path = (parent / name).resolve()
    return path if parent in path.parents and path.is_file() else None


def profiles(settings):
    result = {}
    for profile in settings["models"]:
        if not profile.get("enabled"):
            continue
        if profile.get("provider"):
            result[profile["id"]] = profile
            continue
        if workflow_path(settings, profile) and (
                profile.get("ckpt") or all(profile.get(k) for k in ("diffusion", "encoder", "autoencoder"))):
            result[profile["id"]] = profile
    return result


def client_for(settings, profile):
    return ComfyClient(profile.get("comfy_url") or settings["comfy"]["url"])


def default_model(book, settings):
    return settings.get("book_overrides", {}).get(book) or settings["default_profile"]


def characters(book):
    folder = config.project_dir(book)
    nodes = art_assets.read_json(folder / "人物关系-多幕.json").get("nodes") or []
    people = {node["id"]: node for node in human_nodes(nodes)}
    pets = {node.get("id") for node in nodes if isinstance(node, dict) and is_pet(node)}
    result = {}
    records = art_assets.read_json(folder / "人物档案.json").get("characters")
    for person in human_nodes(clean_missing(records)):
        name = person["id"]
        if name in pets or not dossier_ready(person):
            continue
        node = people.get(name, {})
        result[name] = {**node, **{k: v for k, v in person.items() if v is not None},
                        "aliases": node.get("aliases", person["aliases"])}
    return result


def options(book):
    from comfy_service import launch_args

    settings = load_settings()
    candidates = []
    for profile in profiles(settings).values():
        if profile.get("visible", True) is False:
            continue
        if profile.get("provider"):
            row = art_api.describe(profile["provider"])
            candidates.append({"id": profile["id"], "label": profile.get("display", profile["id"]),
                               "checkpoint": profile.get("model") or profile["id"],
                               "available": row["configured"], "managed": False,
                               "reason": "" if row["configured"] else row["reason"],
                               "reference": bool(profile.get("supports_edit", True))})
            continue
        client = client_for(settings, profile)
        managed = False
        try:
            missing = client.missing_models(profile)
            reason = "缺少图片权重 " + "、".join(missing) if missing else ""
        except ArtError as error:
            reason = str(error)
            managed = bool(launch_args(client))
        candidates.append({"id": profile["id"], "label": profile.get("display", profile["id"]),
                           "checkpoint": profile.get("ckpt") or profile["diffusion"],
                           "available": not reason, "managed": managed, "reason": reason,
                           "reference": bool(workflow_path(settings, profile, reference=True))})
    targets = [{"id": key, **{name: spec[name] for name in ("label", "scope", "w", "h", "mode", "reference")},
                "genW": spec["gen"][0], "genH": spec["gen"][1],
                "briefFields": settings["prompts"]["targets"][key]["fields"]}
               for key, spec in settings["targets"].items()]
    available = [p for p in candidates if p["available"]] or candidates
    default_id = default_model(book, settings)
    ids = {p["id"] for p in available}
    if default_id not in ids:
        default_id = next((pid for pid in ("moss_image", "qwen21_edit") if pid in ids),
                          available[0]["id"] if available else default_id)
    return {"profiles": candidates, "defaultProfile": default_id,
            "styles": [{"id": key, "label": row["label"]} for key, row in settings["styles"].items()],
            "defaultStyle": settings["default_style"], "targets": targets,
            "briefFields": settings["prompts"]["fields"],
            "characters": list(characters(book)), "serviceError": ""}


def validate_request(book, values, settings):
    target = values.get("target", "theme")
    if not isinstance(target, str) or target not in settings["targets"]:
        raise ArtError("请选择已有图片规格的位置")
    spec = settings["targets"][target]
    subject = values.get("character", "") if spec["scope"] == "character" else ""
    if spec["scope"] == "character" and (not isinstance(subject, str) or subject not in characters(book)):
        raise ArtError("请从这本书已有档案的人物中选择一位")
    if spec["scope"] == "place":
        subject = values.get("place", "")
        if not isinstance(subject, str) or not 1 <= len(subject.strip()) <= 80:
            raise ArtError("请填入地点名称（最多 80 字）")
        subject = subject.strip()
    model = values.get("profile") or default_model(book, settings)
    profile = profiles(settings).get(model) if isinstance(model, str) else None
    if not profile:
        raise ArtError("所选模型档缺少可执行工作流，请选择已接入的模型档")
    if profile.get("provider"):
        if spec["reference"] and not profile.get("supports_edit", True):
            raise ArtError("这个位置需要支持参考图的 API 模型档")
        if not art_api.configured(profile["provider"]):
            raise ArtError("API 生图未配置：请先在 配置/生图接口.local.json 填 base_url 和 api_key")
    else:
        if profile.get("vae"):
            raise ArtError("当前工作流使用检查点自带的模型组件，请选择未配置额外 VAE 的档位")
        if spec["reference"] and not workflow_path(settings, profile, reference=True):
            raise ArtError("这个位置需要支持参考图的模型档")
        if not workflow_path(settings, profile, reference=bool(spec["reference"]), target=target):
            raise ArtError("这个位置缺少可执行的工作流")
    style = values.get("style") or settings["default_style"]
    if not isinstance(style, str) or style not in settings["styles"]:
        raise ArtError("请选择已有的画面风格")
    prompt = values.get("prompt", "")
    if not isinstance(prompt, str) or len(prompt) > 2000:
        raise ArtError("提示词须为不超过 2000 字的文字")
    prompt_full = values.get("promptFull", "")
    if not isinstance(prompt_full, str) or len(prompt_full) > 4000:
        raise ArtError("完整提示词须为不超过 4000 字的文字")
    width, height = values.get("width"), values.get("height")
    if width is None and height is None:
        width = height = None
    else:
        if isinstance(width, bool) or isinstance(height, bool) \
                or not isinstance(width, int) or not isinstance(height, int):
            raise ArtError("生成尺寸须为整数")
        if not (256 <= width <= 2048 and 256 <= height <= 2048):
            raise ArtError("生成尺寸须在 256-2048 像素之间")
        if width % 8 or height % 8:
            raise ArtError("生成尺寸须为 8 的倍数")
    brief = values.get("brief", {})
    if not isinstance(brief, dict) or any(
        key not in settings["prompts"]["fields"] or not isinstance(value, str) or len(value) > 300
        for key, value in brief.items()
    ):
        raise ArtError("请填写已定义的画面字段，每项最多 300 字")
    return dict(target=target, character=subject if spec["scope"] == "character" else "",
                place=subject if spec["scope"] == "place" else "", profile=model, style=style, prompt=prompt.strip(),
                promptFull=prompt_full.strip(), width=width, height=height,
                brief={key: value.strip() for key, value in brief.items() if value.strip()})


def subject_of(args):
    return args.get("character") or args.get("place") or ""


def matching_reference(book, args, target):
    directory, manifest = art_assets.load(book)
    subject = args.get("character", "") if target == "portrait" else ""
    record = art_assets.current_record(manifest, target, subject)
    image = art_assets.image_record(directory, record) if directory and record and record.get("style") == args["style"] else None
    return image, record


def production_plan(book, values, settings, *, auto=False):
    targets = values.get("targets", [values.get("target", "theme")] if auto else None)
    if not isinstance(targets, list) or not 1 <= len(targets) <= len(settings["targets"]):
        raise ArtError("至少选择一个图片位置")
    if any(not isinstance(target, str) or target not in settings["targets"] for target in targets):
        raise ArtError("请选择已有图片规格的位置")
    if (values.get("promptFull") or values.get("width")) and len(targets) != 1:
        raise ArtError("完整提示词与自定义尺寸只支持一次生成一张，请只选一个图片位置")
    people = values.get("characters", [values.get("character", "")])
    if not isinstance(people, list) or not people or any(not isinstance(name, str) for name in people):
        raise ArtError("人物列表不合法")
    people = list(dict.fromkeys(people))          # 去重且保持勾选顺序
    selected = {}
    for target in targets:
        if settings["targets"][target]["scope"] == "character":
            for person in people:
                args = validate_request(book, dict(values, target=target, character=person), settings)
                selected[(target, args["character"])] = args
        else:
            args = validate_request(book, dict(values, target=target), settings)
            selected[(target, "")] = args
    if len(selected) > 40:
        raise ArtError("一次最多排 40 张图片，请分批提交")
    ordered = {}
    for key, args in selected.items():
        reference = settings["targets"][args["target"]]["reference"]
        if reference:
            same_person = args.get("character", "") if settings["targets"][reference]["scope"] == "character" else ""
            ref_key = (reference, same_person)
            if auto or ref_key in selected or not matching_reference(book, args, reference)[0]:
                ordered[ref_key] = selected.get(ref_key) or validate_request(
                    book, dict(args, target=reference, prompt="", character=same_person), settings)
        ordered[key] = args
    return list(ordered.values())


FUNNEL_TARGETS = ("portrait", "slot01_anchor", "slot02_garment",
                  "slot03_intimate", "slot05_materials")
FUNNEL_EXPRESSION = "神情平静，双唇自然闭合，不露齿"
FUNNEL_DROP = re.compile(r"截然不同|一个|另一个")
FUNNEL_OUTFIT_DROP = re.compile(r"丰满|身材|俏然|挺立|曲线")


def _keep(text, drop=FUNNEL_DROP):
    """按分句丢掉两人对比等会串人的片段；服装再丢身材措辞。"""
    return "，".join(part for part in re.split(r"[，,；;]", str(text or ""))
                    if part and not drop.search(part))


def funnel_brief(book, character, visual, target):
    """人物图优先用三级漏斗 03 的原文事实；没有 03 时返回 None，回退画面设定。

    portrait 取脸/体型/整套造型；slot01 取整套造型；slot02 取外层+内搭；
    slot03 取贴身衣物鞋袜；slot05 取面料纹理。03 缺对应字段时保留画面设定。
    """
    import evidence_funnel

    data = evidence_funnel.load_extraction(book, character)
    if not data:
        return None
    fields = data.get("fields") or {}

    def one(key):
        entry = fields.get(key)
        if not isinstance(entry, dict):
            return ""
        value = entry.get("value")
        if isinstance(value, list):
            return "、".join(str(item) for item in value if item)
        return str(value or "")

    outfit = ""
    for variant in fields.get("variants") or []:
        value = variant.get("value") if isinstance(variant, dict) else None
        if not isinstance(value, dict):
            continue
        name = str(value.get("name") or "").strip()
        kept = _keep(value.get("desc"), FUNNEL_OUTFIT_DROP)
        outfit = name + ("，" + kept if kept else "")
        if name:
            break

    import visual_spec
    merged = dict(visual_spec.brief(visual, target)) if visual else {}
    if target == "portrait":
        # D2 实测没带 era；“仙侠风格”会把服装带向低领露肩，定妆照不取。
        merged.pop("era", None)
    for key, value in (("faceHair", one("faceHair")), ("build", _keep(one("bodyPosture"))),
                       ("props", one("items"))):
        if value:
            merged[key] = value
    outer, inner = one("outer"), one("inner")
    underlayers, materials = one("underlayers"), one("materials")
    if target == "portrait":
        if outfit:
            merged["wardrobe"] = outfit
        merged["expressions"] = FUNNEL_EXPRESSION
    elif target == "slot01_anchor":
        if outfit:
            merged["wardrobe"] = outfit
    elif target == "slot02_garment":
        if outer or inner:
            merged["wardrobe"] = (f"左侧外衣：{outer or '原文未写'}。"
                                  f"右侧内搭：{inner or '原文未写'}。")
    elif target == "slot03_intimate" and underlayers:
        merged["wardrobe"] = underlayers
    elif target == "slot05_materials" and materials:
        merged["materials"] = materials
    return merged, one("origin")


def prompt_for(book, args, settings, visual=None):
    library = settings["prompts"]
    preset = library["targets"][args["target"]]
    meta = art_assets.read_json(config.BOOKS_META).get("books", {}).get(book, {})
    facts = {"book": meta.get("title") or book, "synopsis": meta.get("logline") or ""}
    if visual:
        facts = {"book": facts["book"]}
        if args["character"] and preset["subjectType"] != "objects":
            facts["character"] = args["character"]
    elif args["character"] and preset["subjectType"] != "objects":
        person = characters(book)[args["character"]]
        visual = person.get("visualSpec") or {}
        summary = person.get("surface") or next((line for line in person.get("stage_bio") or [] if line), "")
        facts.update(character=args["character"], role=person.get("role") or "",
                     visualDescription=visual.get("promptEn") or visual.get("promptZh") or summary)
    if args["place"]:
        facts["place"] = args["place"]
    overrides = args["brief"]
    funnel = (funnel_brief(book, args["character"], visual, args["target"])
              if args["character"] and args["target"] in FUNNEL_TARGETS else None)
    if funnel:
        role = (characters(book).get(args["character"]) or {}).get("role") or ""
        origin = funnel[1]
        facts = {"book": facts["book"], "character": args["character"],
                 "identity": f"{role}。{origin}" if role and origin else origin}
        fields = funnel[0] | overrides
    elif visual:
        import visual_spec
        fields = visual_spec.brief(visual, args["target"]) | overrides
    else:
        fields = overrides
    details = {key: fields[key] for key in preset["fields"] if fields.get(key)}
    style = settings["styles"][args["style"]]["prompt"]
    structured = {"version": library["version"], "target": args["target"], "subjectType": preset["subjectType"],
                  "facts": facts, "details": details, "style": args["style"], "renderStyle": style,
                  "composition": preset["composition"], "subjectRules": preset["subjectRules"],
                  "background": preset["background"], "exclude": preset["exclude"], "notes": args["prompt"]}
    if visual:
        structured.update(visualSpecId=visual["visualSpecId"],
                          overrides={key: value for key, value in overrides.items() if key in details})
    if args.get("promptFull"):
        # 用户在生图控制台里直接编辑过的完整提示词：原样送引擎，不再拼模板。
        return args["promptFull"], structured
    parts = [f"Subject: {preset['subjectType']}. Novel: 《{facts['book']}》.",
             " ".join(str(value) for key, value in facts.items() if key != "book" and value),
             "Art direction: " + style,
             "Composition: " + preset["composition"], "Requirements: " + preset["subjectRules"]]
    parts.extend(f"{library['fields'][key]}: {value}." for key, value in details.items())
    if args["prompt"]:
        parts.append("Additional details: " + args["prompt"])
    if preset["background"] != "scene":
        color = "magenta (#FF00FF)" if preset["background"] == "magenta" else "green (#00FF00)"
        parts.append(f"Isolate every foreground element on a uniform solid bright chroma {color} background. "
                     "Replace the reference background completely. Keep that colour exclusive to the background. "
                     "No cast shadow, no contact shadow, no floor reflection and no ground line; "
                     "the chroma background stays flat and evenly lit.")
    parts.append("Exclude: " + ", ".join(preset["exclude"]) + ".")
    return "\n".join(part for part in parts if part), structured


def _saved_visual(book, args, settings):
    """预览用：取当前目标已经生成的画面设定版本；没有就返回 None。

    生成时 art_batch 用的也是这套 revision 计算，所以预览能拼出与入队后一致的提示词。
    """
    try:
        import model_service
        import visual_spec

        scope = settings["targets"][args["target"]]["scope"]
        subject = args.get("character") if scope == "character" else (args.get("place") or "")
        person = characters(book).get(subject) if scope == "character" and subject else None
        profile = model_service.running_model_name() or model_service.effective_model()
        revision, _ = visual_spec.inputs(book, scope, subject, profile, person)
        _, index = visual_spec.load(book)
        visual = index["versions"].get(revision)
        return visual if isinstance(visual, dict) and visual.get("fields") else None
    except (OSError, KeyError, TypeError, ValueError):
        return None


def preview(book, values, settings=None):
    """只拼提示词、不落盘：给生图控制台预填可编辑的完整提示词。"""
    settings = settings or load_settings()
    args = validate_request(book, values, settings)
    visual = _saved_visual(book, args, settings)
    prompt, structured = prompt_for(book, args, settings, visual)
    spec = settings["targets"][args["target"]]
    profile = profiles(settings).get(args["profile"]) or {}
    return {"target": args["target"], "label": spec["label"], "prompt": prompt,
            "structured": structured, "mode": spec["mode"], "reference": spec["reference"],
            "consistency": consistency_plan(settings, profile, bool(spec["reference"])),
            "width": spec["gen"][0], "height": spec["gen"][1],
            "assetWidth": spec["w"], "assetHeight": spec["h"],
            "profile": args["profile"], "style": args["style"],
            "visualReady": bool(visual),
            "visualHint": "" if visual else "尚无画面设定：加入队列后本地模型先生成，当前提示词只有模板骨架。"}


def _ipadapter_spec(value):
    """兼容字符串旧配置；缺 model 或 clip_vision 视为未配置。"""
    if isinstance(value, str) and value.strip():
        value = {"model": value.strip()}
    if not isinstance(value, dict):
        return None
    model = str(value.get("model") or "").strip()
    clip = str(value.get("clip_vision") or "").strip()
    if not model or not clip:
        return None
    return {**value, "model": model, "clip_vision": clip}


def consistency_plan(settings, profile, has_reference):
    """选择 lora / ipadapter / reference；配置不全时降级并记录原因。"""
    cfg = dict(settings.get("consistency") or {})
    if isinstance(profile.get("consistency"), dict):
        cfg.update(profile["consistency"])
    requested = str(cfg.get("mode") or "reference").strip().lower()
    if requested not in {"reference", "lora", "ipadapter", "auto"}:
        raise ArtError("一致性方案配置不正确，只能是 reference/lora/ipadapter/auto")
    loras = profile.get("loras") or []
    family = str(profile.get("family") or "")
    ipadapter_cfg = cfg.get("ipadapter")
    ipadapter = (_ipadapter_spec(ipadapter_cfg.get(family))
                 if isinstance(ipadapter_cfg, dict) else None)
    skipped = ""
    if requested == "auto":
        method = "lora" if loras else (
            "ipadapter" if ipadapter and has_reference else
            ("reference" if has_reference else "none"))
    elif requested == "lora":
        method = "lora" if loras else ("reference" if has_reference else "none")
        if not loras:
            skipped = "这个模型档没有配置 loras"
    elif requested == "ipadapter":
        method = "ipadapter" if ipadapter and has_reference else (
            "reference" if has_reference else "none")
        if method != "ipadapter":
            skipped = ("模型族缺少 IP-Adapter 权重" if not ipadapter
                       else "这个图片位置没有参考图")
    else:
        method = "reference" if has_reference else "none"
        if loras:
            skipped = "consistency.mode=reference，已配置的 LoRA 未启用"
    plan = {"requested": requested, "method": method}
    if method == "lora":
        plan["loras"] = loras
    elif method == "ipadapter":
        plan["ipadapter"] = {key: ipadapter[key]
                             for key in ("model", "clip_vision", "weight") if key in ipadapter}
    if skipped:
        plan["skipped"] = skipped
    return plan


def _sampler_node(workflow):
    for node in workflow.values():
        if isinstance(node, dict) and node.get("class_type") == "KSampler":
            link = (node.get("inputs") or {}).get("model")
            if isinstance(link, list) and len(link) == 2:
                return node
    raise ArtError("工作流没有可注入一致性节点的 KSampler.model")


def inject_loras(workflow, loras):
    """在 KSampler 的 model 链前按顺序接 LoraLoaderModelOnly。"""
    if not loras:
        return workflow
    sampler = _sampler_node(workflow)
    link = sampler["inputs"]["model"]
    for index, raw in enumerate(loras, 1):
        item = raw if isinstance(raw, dict) else {"name": raw}
        name = str(item.get("name") or item.get("lora_name") or "").strip()
        if not name:
            raise ArtError("LoRA 配置缺少文件名")
        try:
            strength = float(item.get("strength", item.get("strength_model", 0.8)))
        except (TypeError, ValueError) as error:
            raise ArtError("LoRA 强度必须是数字") from error
        node_id = f"__lora_{index}"
        workflow[node_id] = {"class_type": "LoraLoaderModelOnly",
                             "inputs": {"model": link, "lora_name": name,
                                        "strength_model": strength}}
        link = [node_id, 0]
    sampler["inputs"]["model"] = link
    return workflow


def inject_ipadapter(workflow, spec, reference, comfy):
    """把参考图接到 IP-Adapter；节点或权重缺失时给明确报错。"""
    if not reference:
        raise ArtError("IP-Adapter 需要先有参考图")
    for node in ("IPAdapter", "IPAdapterModelLoader", "CLIPVisionLoader"):
        if not comfy.has_node(node):
            raise ArtError(f"本机 ComfyUI 缺少 {node} 节点，IP-Adapter 方案不可用")
    sampler = _sampler_node(workflow)
    image_id = next((key for key, node in workflow.items()
                     if isinstance(node, dict) and node.get("class_type") == "LoadImage"), None)
    if image_id is None:
        image_id = "__ipadapter_image"
        workflow[image_id] = {"class_type": "LoadImage", "inputs": {"image": reference}}
    else:
        workflow[image_id]["inputs"]["image"] = reference
    workflow["__ipadapter_model"] = {"class_type": "IPAdapterModelLoader",
                                     "inputs": {"ipadapter_file": spec["model"]}}
    workflow["__ipadapter_clip"] = {"class_type": "CLIPVisionLoader",
                                    "inputs": {"clip_name": spec["clip_vision"]}}
    inputs = {"model": sampler["inputs"]["model"],
              "ipadapter": ["__ipadapter_model", 0],
              "image": [image_id, 0],
              "clip_vision": ["__ipadapter_clip", 0],
              "weight": float(spec.get("weight", 0.65)),
              "weight_type": "standard", "combine_embeds": "concat",
              "start_at": 0.0, "end_at": 1.0, "embeds_scaling": "V only"}
    inputs.update(spec.get("inputs") or {})
    workflow["__ipadapter"] = {"class_type": "IPAdapter", "inputs": inputs}
    sampler["inputs"]["model"] = ["__ipadapter", 0]
    return workflow


def build_workflow(settings, profile, target, prompt, seed, reference="", size=None):
    workflow = art_assets.read_json(workflow_path(settings, profile, reference=bool(reference), target=target))
    width, height = size or settings["targets"][target]["gen"]
    values = dict(checkpoint=profile.get("ckpt"), width=width, height=height, prompt=prompt, seed=seed,
                  reference=reference)
    values.update({key: profile.get(key) for key in ("diffusion", "encoder", "autoencoder")})
    values.update({key: profile.get(key) for key in ("negative", "guidance", "steps", "cfg", "sampler", "scheduler", "denoise")})
    if not workflow or "image" not in workflow:
        raise ArtError("工作流缺少图像输出节点")
    for node in workflow.values():
        for key, value in node["inputs"].items():
            if isinstance(value, str) and value.startswith("$"):
                replacement = values.get(value[1:])
                if replacement is None:
                    raise ArtError(f"模型档缺少工作流参数 {value[1:]}")
                node["inputs"][key] = replacement
    return workflow


def wait_image(comfy, prompt_id, settings, cancelled):
    deadline = time.monotonic() + settings["timeout_sec"]
    while time.monotonic() < deadline:
        if cancelled():
            raise ArtCancelled()
        job = comfy.request("/history/" + quote(prompt_id, safe="")).get(prompt_id)
        if job:
            status = job.get("status") or {}
            if status.get("status_str") == "error":
                messages = json.dumps(status.get("messages") or [], ensure_ascii=False).lower()
                if any(key in messages for key in ("outofmemory", "out of memory", "cublas_status_alloc_failed")):
                    raise ArtError("生图显存不足。请停止其他本地推理任务或选用较轻的图片模型档，然后单独重试该图片位置。")
                if any(key in messages for key in ("no such file", "filenotfounderror", "model not found")):
                    raise ArtError("生图缺少模型文件或参考图。请检查图片档的权重；有参考图的槽位可重新提交完整批次。")
                raise ArtError("工作流运行失败。请先单独重试该图片位置；若仍失败，检查所选模型档的工作流节点和权重是否匹配。")
            images = job.get("outputs", {}).get("image", {}).get("images", [])
            if images:
                info = images[0]
                query = {"filename": info["filename"], "subfolder": info.get("subfolder", ""), "type": info["type"]}
                return comfy.request("/view?" + urlencode(query), raw=True)
            if status.get("completed"):
                raise ArtError("工作流已结束，但没有返回图像")
        time.sleep(max(0.05, settings["poll_interval_ms"] / 1000))
    raise ArtError("ComfyUI 生图超时，请检查模型与队列后重试。")


def publish(book, settings, args, profile, seed, prompt, structured, payload):
    from PIL import Image, UnidentifiedImageError
    from art_image import fit_asset

    directory = art_assets.assets_dir(book, settings)
    directory.mkdir(parents=True, exist_ok=True)
    manifest = art_assets.manifest_at(directory, book)
    target = settings["targets"][args["target"]]
    token = uuid.uuid4().hex
    image_file = directory / (token + ".webp")
    image_tmp = directory / (token + ".image.tmp")
    manifest_tmp = directory / (token + ".manifest.tmp")
    try:
        with Image.open(io.BytesIO(payload)) as source:
            if source.width * source.height > 24_000_000:
                raise ArtError("生成图像尺寸超出限制")
            fitted = fit_asset(source, target, args["target"])
            if target["mode"] == "alpha":
                # 有损 WebP 会把透明像素里的绿色重新混到边缘，透明资产用无损。
                fitted.save(image_tmp, format="WEBP", lossless=True, exact=True)
            else:
                fitted.save(image_tmp, format="WEBP",
                            quality=settings["postprocess"]["quality"], exact=True)
        reference = args.get("referenceAssetId")
        if profile.get("provider"):
            record = {"file": image_file.name, "assetId": token, "source": "generated", "profile": args["profile"],
                      "target": args["target"], "prompt": prompt, "seed": seed,
                      "promptSpec": structured,
                      "subject": subject_of(args), "style": args["style"], "referenceAssetId": reference,
                      "width": target["w"], "height": target["h"], "mode": target["mode"],
                      "provider": profile["provider"], "apiModel": profile.get("model"),
                      "parameters": {"provider": profile["provider"], "model": profile.get("model")},
                      "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            if args.get("visualSpecId"):
                record.update(visualSpecId=args["visualSpecId"], renderDigest=args["renderDigest"])
        else:
            workflow = workflow_path(settings, profile, reference=bool(reference), target=args["target"])
            record = {"file": image_file.name, "assetId": token, "source": "generated", "profile": args["profile"],
                      "target": args["target"], "prompt": prompt, "seed": seed,
                      "promptSpec": structured,
                      "subject": subject_of(args), "style": args["style"], "referenceAssetId": reference,
                      "width": target["w"], "height": target["h"], "mode": target["mode"],
                      "checkpoint": profile.get("ckpt") or profile.get("diffusion"),
                      "workflow": workflow.relative_to(config.PROJECT_DIR / settings["workflow_dir"]).as_posix(),
                      "parameters": {key: profile.get(key) for key in ("steps", "cfg", "guidance", "sampler", "scheduler", "denoise")},
                      "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            if args.get("visualSpecId"):
                record.update(visualSpecId=args["visualSpecId"], workflowDigest=args["workflowDigest"],
                              renderDigest=args["renderDigest"])
        if args.get("consistency"):
            record["consistency"] = args["consistency"]
        if args.get("width"):
            record.update(genWidth=args["width"], genHeight=args["height"])
        art_assets.set_current(manifest, args["target"], subject_of(args), record)
        manifest_tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        replace_file(image_tmp, image_file)
        try:
            replace_file(manifest_tmp, directory / "manifest.json")
        except OSError:
            image_file.unlink(missing_ok=True)
            raise
    except (UnidentifiedImageError, Image.DecompressionBombError) as error:
        raise ArtError("ComfyUI 没有返回有效图像") from error
    finally:
        image_tmp.unlink(missing_ok=True)
        manifest_tmp.unlink(missing_ok=True)
    return receipt(book, record)


def receipt(book, record):
    keys = ("assetId", "target", "subject", "style", "width", "height", "mode", "visualSpecId",
            "referenceAssetId", "consistency")
    return {key: record[key] for key in keys if key in record} | {
        "url": art_assets.image_url(book, asset_id=record["assetId"])}


def generate_api(book, args, profile, settings, visual, reference_asset, step, cancelled):
    """走 OpenAI 兼容图片接口，文生图/图生图共用同一条发布链路。"""
    spec = settings["targets"][args["target"]]
    prompt, structured = prompt_for(book, args, settings, visual)
    path = None
    record = None
    if spec["reference"]:
        if visual:
            path = art_assets.version_image(book, reference_asset["assetId"]) if reference_asset else None
            record = reference_asset
        else:
            path, record = matching_reference(book, args, spec["reference"])
        if not path:
            raise ArtError("缺少同风格参考图，请先生成人物定妆照或世界空镜")
        args["referenceAssetId"] = record.get("assetId") or path.stem
    seed_material = f"{book}\0{args['target']}\0{subject_of(args)}\0{args['style']}".encode("utf-8")
    seed = (int.from_bytes(hashlib.sha256(seed_material).digest()[:4], "big")
            if settings.get("consistency", {}).get("seed_policy") == "per_character" else uuid.uuid4().int & 0xffffffff)
    args["consistency"] = consistency_plan(settings, profile, bool(path))
    directory = art_assets.assets_dir(book, settings)
    if visual:
        args["visualSpecId"] = visual["visualSpecId"]
        material = [profile.get("provider"), profile.get("model"), spec, settings["postprocess"],
                    RENDER_VERSION, args["visualSpecId"], structured, args["consistency"]]
        args["renderDigest"] = hashlib.sha256(
            json.dumps(material, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        manifest = art_assets.manifest_at(directory, book)
        prior = art_assets.current_record(manifest, args["target"], subject_of(args))
        if prior and prior.get("renderDigest") == args["renderDigest"] and art_assets.image_record(directory, prior):
            return receipt(book, prior)
    if cancelled():
        raise ArtCancelled()
    step(2, "正在请求 API 出图：" + profile.get("display", profile["provider"]))
    size = (args["width"], args["height"]) if args.get("width") else (spec["w"], spec["h"])
    image = art_api.generate(profile["provider"], prompt, size=size,
                             reference_path=path, timeout=settings.get("comfy", {}).get("timeout_sec"))
    if cancelled():
        raise ArtCancelled()
    step(3, "保存图片与生成记录")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return publish(book, settings, args, profile, seed, prompt, structured, buffer.getvalue())


def generate(book, values, *, step, cancelled, settings=None, visual=None, reference_asset=None):
    try:
        import PIL  # noqa: F401
    except ImportError as error:
        raise ArtError("生成 WebP 需要在图书馆的 Python 环境安装 Pillow。") from error
    settings = settings or load_settings()
    args = validate_request(book, values, settings)
    profile = profiles(settings)[args["profile"]]
    if profile.get("provider"):
        return generate_api(book, args, profile, settings, visual, reference_asset, step, cancelled)
    comfy = client_for(settings, profile)
    step(1, "检查 ComfyUI 与图片模型")
    missing = comfy.missing_models(profile)
    if missing:
        raise ArtError("ComfyUI 缺少图片模型 " + "、".join(missing))
    if comfy.busy():
        raise ArtError("ComfyUI 正在处理其他任务，请等它空闲后重试。")
    prompt, structured = prompt_for(book, args, settings, visual)
    seed_material = f"{book}\0{args['target']}\0{subject_of(args)}\0{args['style']}".encode("utf-8")
    seed = (int.from_bytes(hashlib.sha256(seed_material).digest()[:4], "big")
            if settings.get("consistency", {}).get("seed_policy") == "per_character" else uuid.uuid4().int & 0xffffffff)
    spec = settings["targets"][args["target"]]
    path = None
    if spec["reference"]:
        if visual:
            path = art_assets.version_image(book, reference_asset["assetId"]) if reference_asset else None
            record = reference_asset
        else:
            path, record = matching_reference(book, args, spec["reference"])
        if not path:
            raise ArtError("缺少同风格参考图，请先生成人物定妆照或世界空镜")
        args["referenceAssetId"] = record.get("assetId") or path.stem
    reference = "NovelLibrary/" + path.name if path else ""
    size = (args["width"], args["height"]) if args.get("width") else None
    workflow = build_workflow(settings, profile, args["target"], prompt, seed, reference, size=size)
    consistency = consistency_plan(settings, profile, bool(path))
    if consistency["method"] == "lora":
        if not comfy.has_node("LoraLoaderModelOnly"):
            raise ArtError("本机 ComfyUI 缺少 LoraLoaderModelOnly 节点，LoRA 方案不可用")
        inject_loras(workflow, consistency.get("loras") or [])
    elif consistency["method"] == "ipadapter":
        inject_ipadapter(workflow, consistency["ipadapter"], reference, comfy)
    args["consistency"] = consistency
    directory = art_assets.assets_dir(book, settings)
    if visual:
        args["visualSpecId"] = visual["visualSpecId"]
        template = workflow_path(settings, profile, reference=bool(path), target=args["target"])
        args["workflowDigest"] = hashlib.sha256(template.read_bytes()).hexdigest()
        material = [workflow, spec, settings["postprocess"], RENDER_VERSION,
                    args["visualSpecId"], args["workflowDigest"], structured, args["consistency"]]
        args["renderDigest"] = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
        manifest = art_assets.manifest_at(directory, book)
        prior = art_assets.current_record(manifest, args["target"], subject_of(args))
        if prior and prior.get("renderDigest") == args["renderDigest"] and art_assets.image_record(directory, prior):
            return receipt(book, prior)
    if cancelled():
        raise ArtCancelled()
    if path:
        comfy.upload_reference(path)
    step(2, "正在生成" + spec["label"])
    prompt_id = str(uuid.uuid4())
    try:
        submitted = comfy.request("/prompt", {"prompt": workflow, "prompt_id": prompt_id})
        prompt_id = str(uuid.UUID(submitted["prompt_id"]))
        image = wait_image(comfy, prompt_id, settings["comfy"], cancelled)
    except (ArtCancelled, ArtError) as error:
        try:
            comfy.cancel(prompt_id)
        except ArtError as cancel_error:
            raise ArtError(f"{str(error) or '生图取消尚未确认。'} {cancel_error}") from cancel_error
        raise
    if cancelled():
        raise ArtCancelled()
    step(3, "保存图片与生成记录")
    try:
        return publish(book, settings, args, profile, seed, prompt, structured, image)
    finally:
        try:
            if profile.get("unload_after_job", True) and not comfy.busy():
                comfy.request("/free", {"unload_models": True, "free_memory": True})
        except ArtError:
            pass
