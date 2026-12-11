"""关系图、档案和生图共用的人物数据清洗。"""
import re
from collections import Counter


NO_BIO = "暂无本幕记录"
PET = re.compile(r"^(?:职场)?宠物(?:狗|猫|犬)?$|^(?:家养|收养的)?(?:家犬|小狗|小猫|犬只|流浪狗|流浪猫)$")
ROLE_ALIAS = re.compile(
    r"^(?:男女?)?主角$|^(?:核心|重要)?配角$|^(?:前|现任)?[男女]友$|^(?:职场)?"
    r"(?:新人|精英|反派|对手|竞争者|竞争对手|合作伙伴|伙伴|室友|同事|故友|好友|朋友|员工|"
    r"客户|学姐|学长|父亲|母亲|女儿|儿子|姐姐|妹妹|哥哥|弟弟|导师|教练|老板|上司|"
    r"部门负责人|负责人|总监|运营总监|人力资源总监)$"
)
ALIAS_FORM = re.compile(r"[\w·.'’ -]{1,20}")
IDENTITY_CLAIMS = re.compile(
    r"这个朋友|不是.{0,8}(?:女友|男友)|前[男女]友|前任|朋友|表[姐妹兄弟]|堂[姐妹兄弟]|"
    r"亲属|父亲|母亲|爸妈|姐弟|普通宠物|宠物[狗猫犬]|同事|英文名"
)


def identity_passages(lines, name, limit=4):
    """保留人物称谓的近邻句子，包括对话后的澄清。"""
    folded = name.casefold()
    ranked = []
    for index, line in enumerate(lines):
        if folded not in line.casefold():
            continue
        passage = "\n".join(text.strip()[:220] for text in lines[max(0, index - 2):index + 4])
        clues = set(IDENTITY_CLAIMS.findall(passage))
        if clues:
            score = len(clues) + 4 * ("这个朋友" in line) + 3 * bool(IDENTITY_CLAIMS.search(line))
            ranked.append((score, passage))
    ranked.sort(key=lambda row: -row[0])
    return list(dict.fromkeys(passage for _, passage in ranked))[:limit]


def text_items(value):
    return (item.strip() for item in value if isinstance(item, str) and item.strip()) if isinstance(value, list) else ()


def bio_text(value):
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if text.lower() in {"null", "none", NO_BIO} or text.startswith(("{", "[")):
        return ""
    return text if any(ch.isalnum() for ch in text) else ""


def stage_bios(value):
    return [bio_text(item) for item in value] if isinstance(value, list) else []


def is_pet(person):
    roles = (person.get("role"), person.get("tierLabel"), person.get("faction"), *text_items(person.get("aliases")),
             *text_items(person.get("stage_bio")))
    return any(isinstance(role, str) and PET.fullmatch(role.strip()) for role in roles)


def human_nodes(nodes):
    if not isinstance(nodes, list):
        return []
    people = [p for p in nodes if isinstance(p, dict) and isinstance(p.get("id"), str) and p["id"].strip()]
    ids = {p["id"].casefold() for p in people}
    short_names = {p["short_name"].casefold(): p["id"] for p in people if isinstance(p.get("short_name"), str)}
    candidates = {}
    for person in people:
        aliases = dict.fromkeys(text_items(person.get("aliases")))
        candidates[person["id"]] = [alias for alias in aliases if ALIAS_FORM.fullmatch(alias)
                                    and not ROLE_ALIAS.fullmatch(alias) and not PET.fullmatch(alias)
                                    and alias.casefold() not in ids
                                    and short_names.get(alias.casefold(), person["id"]) == person["id"]]
    count = Counter(alias.casefold() for aliases in candidates.values() for alias in aliases)
    return [dict(p, aliases=[a for a in candidates[p["id"]] if count[a.casefold()] == 1],
                 stage_bio=stage_bios(p.get("stage_bio"))) for p in people if not is_pet(p)]


def public_graph(graph):
    nodes = human_nodes(graph.get("nodes"))
    ids = {node["id"] for node in nodes}
    links = [link for link in graph.get("links") or [] if isinstance(link, dict)
             and link.get("source") in ids and link.get("target") in ids]
    # 主角自己的阵营常被模型填成「其他」，配角反倒填「主角」。
    # 生成侧 sanitize_temporal 已修；这里覆盖已落盘的旧图。
    lead = str(graph.get("protagonist_name") or "").strip()
    for node in nodes:
        if node["id"] == lead and node.get("faction") in {"其他", "", None}:
            node["faction"] = "主角"
    return dict(graph, nodes=nodes, links=links)


def dossier_ready(person):
    return person.get("status") not in {"failed", "dry", "pending"} and any(
        person.get(key) for key in ("surface", "core", "drive", "flaw", "habit", "novelProfile"))
