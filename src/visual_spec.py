"""从本地原文提取并保存可复用的画面设定。"""
import hashlib
import json
import re
from urllib.request import ProxyHandler, build_opener

import art_assets
import bookinfo
import config
import graph_core
import narrative_scope
import site_config


VERSION = "1.4"
SCENE_VERSION = "1.5"
LAYER_FIELDS = {
    "identity": {
        "era": "造型的时代与地域",
        "storyStage": "当前叙事阶段的身份和大致年龄段，例如青年长工或中年教师",
        "faceHair": "当前年龄的脸部、肤色、发型和妆容",
        "eyewear": "原文明确的眼镜或其他常戴头脸配件，写佩戴状态和颜色形制",
        "build": "人物身高、体重、体型和比例。手头有原文数值就保留，禁止自行编造数值",
        "expressions": "适合人物的四种可辨表情",
    },
    "wardrobe": {
        "portraitUpper": "指定日常衣装在半身图可见的部分，包括原文明确的颜色、版型和腰线",
        "fullWardrobe": "同一套衣装从头到脚，包括鞋履",
        "outer": "选中衣装的外层单品，写版型、颜色、材质，不强加独立外套",
        "inner": "同一时期可配合外层单品的独立内搭上衣，缺原文时标记为推演",
        "underlayers": "单独平铺的衣物与鞋袜，只写物件",
        "materials": "同一套衣装的面料、纹理、缝线",
        "palette": "可见的材质、光线与色调",
    },
    "props": {
        "props": "人物常用的随身物品",
    },
    "scene": {
        "environment": "当前地点的地形、建筑及环境",
    },
}
FIELDS = {key: desc for layer in LAYER_FIELDS.values() for key, desc in layer.items()}


def layered(fields):
    """把扁平 fields 转成 identity / wardrobe / props / scene 分层视图。"""
    if not isinstance(fields, dict):
        return {}
    layers = {}
    for name, defs in LAYER_FIELDS.items():
        part = {key: fields[key] for key in defs if fields.get(key)}
        if part:
            layers[name] = part
    return layers


def flat(plan):
    """读取兼容：优先 fields，其次把 identity/wardrobe/props/scene 展平。"""
    fields = plan.get("fields") if isinstance(plan, dict) else None
    if isinstance(fields, dict) and fields:
        return fields
    out = {}
    for name in LAYER_FIELDS:
        part = plan.get(name) if isinstance(plan, dict) else None
        if isinstance(part, dict):
            out.update(part)
    return out


CHARACTER_FIELDS = tuple(key for key in FIELDS if key != "environment")
SCENE_FIELDS = ("era", "environment", "palette")
FEATURES = {
    "build": re.compile(r"\d+\s*[,，、]\s*\d+\s*[斤磅]|\d{2,3}\s*(?:cm|厘米|公斤|斤)|一米[一二三四五六七八九\d]?|个头|身高|体重|身材|体态"),
    "eyewear": re.compile(r"(?:黑|金|银|细|粗)框眼镜|眼镜|镜框|布帕|头巾|眼罩"),
    "faceHair": re.compile(r"长发|短发|黑发|头发|束起|散落在肩|扎[着起]|辫|鬓角|化妆|素颜|脸型|胡须|肤色|眉"),
    "wardrobe": re.compile(r"衬衫连衣裙|细腰带|长衫|布衫|对襟|连衣裙|衬衫|毛衣|外套|衣裙|鞋|袍|裤|衣袖|补丁|穿[着上了]"),
}
SCENERY = re.compile(r"街道|老街|胡同|弄堂|老城|城墙|窑洞|四合院|屋檐|院子|积雪|大雪|河岸|石桥|村口|山坡|原野|北方|关中|江南|中国|北京|冰城|西北")
GENERIC = re.compile(r"身材|穿[着上了]|街道|院子")
INDOOR_WEAR = re.compile(r"睡衣|睡裙|睡袍|浴袍")
SYSTEM = """你为小说制作画面设定，只输出 schema 指定的 JSON。
人物衣装只用选定的日常造型。五官、镜框、身高体型可跨证据补充，前提是同一人物与相近年龄。storyStage 恰好一条，其他字段最多两条。
体型和眼镜单列。原文有准确数字时在 build 中保留数值并转成可见比例。脸显稚嫩不等于未成年。识别颜色、发型、妆容和服装的具体细节。只写可画出的短语。
核对衣物是谁穿的：同一段可能有多个人。禁止把旁人在穿的衣物或旁人的五官归给目标人物。
人物换装时，只描绘换好之后的衣服。衣着像过去某个时期，不代表人物回到了当时的年龄。
年龄用宽泛年龄段，不写岁数。脸部只写稳定特征。不要添加受伤、血污、武器或剧情动作。
原文只写他人穿着的内搭时，可以推演目标人物有相似内搭，但来源只能写 inferred。
原文直接证实的内容用 text，附证据编号和原样短引文 quote。线索打断、身份不明确或搭配未写明时，不当成确证。
每字段分开存放原文事实和符合时代的视觉推演。推演用 inferred 并留空证据。
缺少时可合理推演，无法推断给空数组。不要把剧情、结局和人物的道德评价写进视觉字段。
半身上衣只描述腰部以上。鞋袜单独平铺。脸部和年龄固定在同一阶段。
场景只选择一个外景地点与时期。明确所在国家、区域，写该地建筑立面、道路材料和远近景。
不要混合多个地点，不添加人、橱窗人像或可读文字。"""


def source_path(book):
    return config.ROOT / f"{book}.txt"


def inputs(book, scope, subject, profile, person=None):
    source = source_path(book)
    provenance = {
        "rawDigest": hashlib.sha256(source.read_bytes()).hexdigest(),
        "dossierDigest": narrative_scope.fingerprint(person or {}),
        "model": profile,
        "promptVersion": VERSION if scope == "character" else SCENE_VERSION,
    }
    revision = narrative_scope.fingerprint([book, scope, subject, provenance])
    return revision, provenance


def collect_evidence(path, names, *, character):
    """每类特征独立抽样。保留相邻两三句，覆盖用代词称呼人物的描写。"""
    lines = bookinfo._read_lines_raw(path)
    mentions = re.compile("|".join(map(re.escape, names)), re.I) if names else None
    patterns = FEATURES if character else {"environment": SCENERY}
    hits = {field: [] for field in patterns}
    mentioned = [bool(mentions and mentions.search(line)) for line in lines]
    for index, line in enumerate(lines):
        start, end = max(0, index - 3), min(len(lines), index + 3)
        if names and not any(mentioned[start:end]):
            continue
        for field, pattern in patterns.items():
            matches = list(pattern.finditer(line))
            if not matches:
                continue
            # 具体描述优先，在同分时优先有直接人名和较早出现的日常造型。
            score = sum(1 if GENERIC.fullmatch(value) else 3 for value in {m[0] for m in matches})
            if field == "build" and re.search(r"\d+\s*[,，、]\s*\d+\s*斤|身高\s*\d+", line):
                score += 8
            if field == "eyewear" and re.search(r"(?:黑|金|银|细|粗)框眼镜", line):
                score += 8
            if field == "wardrobe" and INDOOR_WEAR.search(line):
                score -= 5
            first, last = matches[0].start(), matches[-1].end()
            center = line[max(0, first - 105):min(len(line), max(first + 300, last + 85), first + 420)].strip()
            context = [s.strip()[-125:] for s in lines[start:index] if s.strip()]
            after = [s.strip()[:125] for s in lines[index + 1:end] if s.strip()]
            excerpt = "\n".join([*context, center, *after])
            hits[field].append((score, mentioned[index], index, start, end, excerpt))
    evidence = []
    for field, rows in hits.items():
        rows.sort(key=lambda row: (-row[0], -row[1], row[2]))
        selected = []
        for _, _, index, start, end, excerpt in rows:
            if any(abs(index - prior) <= 2 for prior in selected):
                continue
            selected.append(index)
            evidence.append({"id": f"e{len(evidence) + 1}", "kind": field, "focusLine": index + 1,
                             "startLine": start + 1, "endLine": end, "text": excerpt})
            if len(selected) == {"build": 4, "eyewear": 4, "faceHair": 4, "wardrobe": 8, "environment": 12}[field]:
                break
    return evidence


def ask(system, data, schema, max_tokens):
    reply, _, finish = graph_core.call(config.BASE, config.MODEL_NAME, [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(data, ensure_ascii=False)}],
        max_tokens=max_tokens, retries=1, timeout=900, schema=schema, temperature=0.2,
        opener=build_opener(ProxyHandler({})))
    if finish == "length":
        raise ValueError("本地模型的画面设定输出不完整")
    return graph_core.parse_json_reply(reply)


def choose_anchor(subject, evidence):
    ids = [row["id"] for row in evidence]
    if not ids:
        return ""
    schema = {"type": "object", "properties": {"id": {"type": "string", "enum": ["", *ids]},
              "wearer": {"type": "string"}}, "required": ["id", "wearer"], "additionalProperties": False}
    result = ask(
        "给目标人物选择一处原文造型依据。逐段判断服装实际由谁穿着，包括明确的换装动作。"
        "人名在附近不足以证明他是衣服的主人。若目标人物在看另一个人，后续描述可能属于被看者。"
        "优先选择目标人物明确穿上且写出了颜色或款式的段落。没有足够依据就填空字符串。"
        "选标志性日常外出衣装，优先原文明写的完整搭配。跳过睡衣、浴袍、临时礼服、受伤与乔装造型，除非没有日常穿着。"
        "wearer 写穿着者的姓名，若不是目标人物则 id 留空。只返回 JSON。",
        {"subject": subject, "candidates": evidence}, schema, 192)
    if not isinstance(result, dict) or result.get("id") not in ["", *ids]:
        raise ValueError("本地模型返回了无效的造型证据")
    return result["id"] if result.get("wearer") == subject else ""


def choose_scene(subject, evidence):
    ids = [row["id"] for row in evidence]
    if not ids:
        return ""
    schema = {"type": "object", "properties": {"id": {"type": "string", "enum": ids}},
              "required": ["id"], "additionalProperties": False}
    result = ask(
        "为小说封面选择一段可以拍成无人空镜的原文。选一个地点、同一季节和时刻。"
        "优先有地域标识且直接描写外景的文字；有街巷、建筑、天气等可见细节的段落优于只提到地名的对白。"
        "输入有指定地点时，只选对应该地点的场景。只输出 JSON。",
        {"subject": subject, "candidates": evidence}, schema, 100)
    if not isinstance(result, dict) or result.get("id") not in ids:
        raise ValueError("本地模型返回了无效的场景证据")
    return result["id"]


def generate(book, scope, subject, profile, person, revision, source):
    aliases = (person or {}).get("aliases") or []
    names = list(dict.fromkeys(name for name in [subject, *aliases] if isinstance(name, str) and name))
    fields = CHARACTER_FIELDS if scope == "character" else SCENE_FIELDS
    path = source_path(book)
    evidence = collect_evidence(path, names, character=scope == "character")
    if scope == "character":
        anchor = choose_anchor(subject, [row for row in evidence if row["kind"] == "wardrobe"])
        evidence = [row for row in evidence if row["kind"] != "wardrobe" or row["id"] == anchor]
    else:
        anchor = choose_scene(subject, evidence)
        evidence = [row for row in evidence if row["id"] == anchor]
    record = {"type": "object", "properties": {"value": {"type": "string"},
              "origin": {"type": "string", "enum": ["text", "inferred"]},
              "evidenceIds": {"type": "array", "items": {"type": "string"}},
              "quote": {"type": "string"}},
              "required": ["value", "origin", "evidenceIds", "quote"], "additionalProperties": False}
    schema = {"type": "object", "properties": {
                  key: {"type": "array", "items": record, "maxItems": 1 if key == "storyStage" else 2} for key in fields},
              "required": list(fields), "additionalProperties": False}
    prompt = {"book": book, "scope": scope, "subject": subject,
              "role": (person or {}).get("role"), "fields": {key: FIELDS[key] for key in fields},
              "anchorEvidenceId": anchor, "evidence": evidence}
    data = ask(SYSTEM, prompt, schema, 2200)
    if not isinstance(data, dict) or set(data) != set(fields):
        raise ValueError("本地模型返回了无效的画面设定")
    excerpts = {row["id"]: row["text"] for row in evidence}
    values = {}
    for key in fields:
        items = data[key]
        if not isinstance(items, list) or len(items) > (1 if key == "storyStage" else 2):
            raise ValueError("画面设定字段格式不正确")
        values[key] = []
        for item in items:
            if not isinstance(item, dict) or item.get("origin") not in ("text", "inferred"):
                raise ValueError("画面设定缺少来源标注")
            value, ids = item.get("value"), item.get("evidenceIds")
            if not isinstance(value, str) or len(value) > 300 or not isinstance(ids, list):
                raise ValueError("画面设定字段内容无效")
            if value.strip():
                quote = item.get("quote")
                verified = [i for i in ids if isinstance(i, str) and isinstance(quote, str)
                            and len(quote.strip()) >= 2 and quote.strip() in excerpts.get(i, "")]
                record = {"value": value.strip(), "origin": "inferred", "evidenceIds": []}
                if item["origin"] == "text" and verified:
                    record.update(origin="text", evidenceIds=verified, quote=quote.strip())
                values[key].append(record)
    required = ("storyStage", "portraitUpper", "fullWardrobe", "outer", "inner") if scope == "character" else ("era", "environment")
    if any(not values[key] for key in required):
        raise ValueError("本地模型未提供足够的画面设定")
    if inputs(book, scope, subject, profile, person)[0] != revision:
        raise ValueError("生成过程中原文发生变化，请重新提交")
    return {"visualSpecId": revision, "bookId": book, "scope": scope, "subjectId": subject,
            "origin": "local_model", "source": source, "anchorEvidenceId": anchor or None,
            **layered(values), "fields": values, "evidence": evidence}


def load(book):
    path = config.project_dir(book) / "画面设定.json"
    doc = art_assets.read_json(path)
    if doc and (doc.get("schemaVersion") != 1 or doc.get("bookId") != book or not isinstance(doc.get("versions"), dict)):
        raise ValueError("本书的画面设定文件格式不正确")
    return path, doc or {"schemaVersion": 1, "bookId": book, "versions": {}}


def save(path, doc, plan):
    # fields 是写入真相，identity/wardrobe/props/scene 是从它派生的视图；
    # 每次保存都重算，避免两份漂移。
    if isinstance(plan, dict) and isinstance(plan.get("fields"), dict):
        groups = layered(plan["fields"])
        for name in LAYER_FIELDS:
            plan[name] = groups.get(name, {})
    doc["versions"][plan["visualSpecId"]] = plan
    site_config.write_json_atomic(path, doc)


def brief(plan, target):
    fields = flat(plan)

    def text(key):
        value = fields.get(key) or []
        if isinstance(value, dict):
            value = [value]
        return "；".join(item.get("value", "") for item in value if isinstance(item, dict))

    outer, inner = text("outer"), text("inner")
    if not outer or "无独立外套" in outer or "无需额外" in inner:
        slot02 = ("同一件单品的正面与背面：" + text("portraitUpper") + "；" + text("fullWardrobe"))
    else:
        slot02 = f"左侧外衣：{outer}。右侧内搭：{inner}。"
    wardrobe = {"portrait": text("portraitUpper"), "slot01_anchor": text("fullWardrobe"),
                "slot02_garment": slot02,
                "slot03_intimate": text("underlayers"), "world_portrait": text("fullWardrobe")}
    face = text("faceHair")
    return {"era": text("era"), "faceHair": "；".join(filter(None, (text("storyStage"), face))),
            "eyewear": text("eyewear"), "build": text("build"),
            "wardrobe": wardrobe.get(target, text("portraitUpper")), "props": text("props"),
            "expressions": text("expressions"), "materials": text("materials"),
            "palette": text("palette"), "environment": text("environment")}
