"""人物实体质量护栏：拦截被误抽成"人物"的物件/地点，并把称谓碎片归一到已有人物。

模型在抽取人物互动边时，偶尔会把古琴、鸡血石、卫生间之类的物件与地点当成人物，
也会把同一个人切成"月娥 / 邹月娥""蒋妍一 / 蒋妍"两个实体。这里提供两个纯函数，
供抽取落库与关系聚合两处共用，避免脏实体进入图谱。
"""

from __future__ import annotations

import re

# 明确不属于人物的地点词：命中即拒
PLACE_KEYWORDS = (
    "卫生间",
    "厕所",
    "洗手间",
    "房间",
    "屋子",
    "院子",
    "门口",
    "走廊",
    "街道",
    "广场",
    "大堂",
    "电梯",
    "楼梯",
    "酒店",
    "饭店",
    "餐厅",
    "茶馆",
    "酒馆",
    "客栈",
    "酒楼",
    "学校",
    "医院",
    "银行",
    "公司",
    "大厦",
    "公寓",
    "别墅",
    "宫殿",
    "寺庙",
    "城墙",
    "码头",
    "车站",
    "机场",
)

# 明确不属于人物的物件词：命中即拒
OBJECT_KEYWORDS = (
    "鸡血石",
    "翡翠",
    "玛瑙",
    "玉石",
    "古董",
    "字画",
    "古琴",
    "琵琶",
    "铜镜",
    "镜子",
    "玉佩",
    "珠子",
    "佛珠",
    "戒指",
    "项链",
    "手镯",
    "宝剑",
    "匕首",
    "长刀",
    "丹药",
    "符纸",
    "银票",
    "账本",
    "地图",
    "令牌",
    "印章",
    "田黄",
    "陨石",
)

# 泛称类称谓：可以保留为节点，但不参与自动别名合并，避免把"母亲"并进"莉莉母亲"
GENERIC_PERSON_TITLES = frozenset(
    {
        "我",
        "我妈",
        "我爸",
        "他",
        "她",
        "母亲",
        "父亲",
        "儿子",
        "女儿",
        "姥姥",
        "姥爷",
        "爷爷",
        "奶奶",
        "老板",
        "店主",
        "董事长",
        "先生",
        "女士",
        "孩子",
        "男子",
        "女子",
        "众人",
        "对方",
    }
)

# 明显不是人名的虚词或短语碎片
NON_NAME_PATTERN = re.compile(r"(?:的|了|着|过|是|不|很|就|都|也|还|又|再|只|被|把|给|让|对|向|从|在|和|与)$")

# 常见的非人名词组（模型偶尔会把这类短语当人物抽出来）
NON_NAME_WORDS = frozenset(
    {
        "不会",
        "没有",
        "知道",
        "这样",
        "那样",
        "什么",
        "怎么",
        "为何",
        "此时",
        "此刻",
        "之后",
        "之前",
        "刚才",
        "正在",
        "一下",
        "一声",
        "这个",
        "那个",
        "自己",
        "别人",
        "大家",
        "我们",
        "你们",
        "他们",
        "她们",
        "事情",
        "时候",
        "地方",
        "东西",
        "问题",
        "办法",
    }
)

# 名字尾部常见误切噪声字（如 蒋妍一、蒋妍叫）
NOISE_TAILS = ("一", "叫", "的", "儿", "们")

# 不能当作人物别名的代词/泛称/器物化描述
BANNED_ALIAS_WORDS = frozenset(
    {
        "她", "他", "它", "我", "你", "您", "我们", "你们", "他们", "她们", "咱们", "自己", "别人", "大家", "对方",
        "妈妈", "爸爸", "母亲", "父亲", "爷爷", "奶奶", "姥姥", "姥爷", "叔叔", "阿姨", "伯伯", "舅舅", "姑姑",
        "婶婶", "哥哥", "姐姐", "弟弟", "妹妹", "女儿", "儿子", "侄子", "侄女", "外甥", "姥姥", "老太太",
        "老板", "店主", "老师", "同学", "好友", "朋友", "夫人", "太太", "女士", "先生", "小姐", "经理", "主任",
        "书记", "队长", "师父", "师傅", "大人", "小子", "家伙", "男子", "女子", "老人", "孩子", "妇女", "阿姨",
        "女", "男", "人", "姐", "哥", "弟", "妹", "叔", "姨", "爷", "奶", "妈", "爸", "伯", "舅", "姑", "嫂", "兄",
    }
)
BAD_ALIAS_PARTS = ("的", "号码", "电话", "手机", "声音", "样子", "时候", "东西", "地方", "同志")


def is_valid_alias(alias: str, canonical: str, known_names: set[str] | None = None) -> bool:
    """过滤代词、泛称、长句与其它实体正式名，避免别名污染人物合并."""
    txt = str(alias or "").strip().strip("《》\"'“”")
    canon = str(canonical or "").strip()
    if not txt or txt == canon:
        return False
    if len(txt) > 8:
        return False
    if txt in BANNED_ALIAS_WORDS or txt in GENERIC_PERSON_TITLES or txt in NON_NAME_WORDS:
        return False
    if any(part in txt for part in BAD_ALIAS_PARTS):
        return False
    if is_non_person_name(txt):
        return False
    if known_names and txt in known_names:
        return False
    return True


def is_non_person_name(name: str) -> bool:
    """判断名字是否明显不是人物（地点、物件、虚词碎片、超长短语）."""
    txt = str(name or "").strip()
    if not txt:
        return True
    if len(txt) > 8:
        return True
    if txt in NON_NAME_WORDS:
        return True
    if re.search(r"(?:父母|双亲|村民|村人|众人|族人|成员们|协会|学会|委员会|公会|基金会|金融社)$", txt):
        return True
    if any(k in txt for k in PLACE_KEYWORDS):
        return True
    if any(k in txt for k in OBJECT_KEYWORDS):
        return True
    if NON_NAME_PATTERN.search(txt):
        return True
    return False


def resolve_canonical_name(name: str, known_names: set[str]) -> str:
    """把被切碎的称谓归一到已有的完整人名（如 月娥 → 邹月娥、蒋妍一 → 蒋妍）.

    只在"短名是长名的前后缀、且长度差不超过 2、短名不是泛称"时归一，避免误合并两个真实人物。
    """
    txt = str(name or "").strip()
    if not txt or txt in GENERIC_PERSON_TITLES:
        return txt
    # 先处理"多切了一个尾字"的情况：蒋妍一 / 蒋妍叫 → 蒋妍
    for tail in NOISE_TAILS:
        if txt.endswith(tail) and len(txt) > len(tail) + 1:
            stem = txt[: -len(tail)]
            if stem in known_names and stem not in GENERIC_PERSON_TITLES:
                return stem
    hit = ""
    for known in known_names:
        if known == txt or known in GENERIC_PERSON_TITLES:
            continue
        if len(known) <= len(txt) or len(known) - len(txt) > 2:
            continue
        # 只把"省略姓氏的短名"并回全名（月娥→邹月娥）；不做前缀匹配，避免把"蒋妍"并进"蒋妍一"
        if known.endswith(txt):
            if not hit or len(known) < len(hit):
                hit = known
    return hit or txt
