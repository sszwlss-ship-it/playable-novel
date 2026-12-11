"""多幕关系分类。只用语义明确的标签纠错。"""
import re

KINDS = ("clan", "ally", "love", "rival")
GUIDE = ("kind 逐幕按证据填写：clan 是亲属，love 是婚恋或明确情欲关系，rival 是敌对、反目或伤害，"
         "ally 是朋友、结盟或明确互助。结拜归 ally，夫妻归 love。发生情杀或反目的一幕归 rival。"
         "邻居、普通相识、无明确关系或无交集用 none。")
RULES = (
    ("rival", re.compile(r"反目|背叛|敌对|仇敌|仇杀|情杀|谋杀|毒杀|杀害|伏击|暗杀|痛打|夺权")),
    ("love", re.compile(r"夫妻|夫妇|婚恋|恋人|伴侣|情人|旧爱|[二三四五六七八九两]房|妻妾|偷情|私通")),
    ("ally", re.compile(r"结拜|结盟|盟友|同盟|袍泽|挚友|朋友")),
    ("clan", re.compile(r"家眷|亲兄弟|兄弟重逢|嫂嫂|叔侄|父子|母子|母女|父女|亲姐妹|姐弟|血亲|祖孙")),
)


def classify(label, kind):
    label = str(label or '').strip()
    if not label or label in {'无', '无交集', '邻居', '互动', '普通相识', '病重'}:
        return 'none'
    return next((category for category, pattern in RULES if pattern.search(label)),
                kind if kind in KINDS else 'none')


def classify_links(links):
    result = []
    for link in links or []:
        if not isinstance(link, dict):
            continue
        phases = []
        for phase in link.get('phases') or []:
            row = dict(phase) if isinstance(phase, dict) else {}
            row['kind'] = classify(row.get('label'), row.get('kind'))
            phases.append(row)
        result.append(dict(link, phases=phases))
    return result
