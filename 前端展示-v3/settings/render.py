# -*- coding: utf-8 -*-
"""v3 设置页渲染器：无数据注入，只内联资源并做零外链自检。

用法：python render.py
产物：settings/index.html
"""
import base64
import io
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
V3 = HERE.parent
ASSETS = V3 / "assets"
TEMPLATE = HERE / "template.html"
OUT = HERE / "index.html"


def font_faces():
    faces = []
    base = ASSETS / "vendor" / "fonts"
    for weight, name in ((400, "NotoSerifSC-subset-regular.woff2"),
                         (700, "NotoSerifSC-subset-bold.woff2")):
        path = base / name
        if not path.exists():
            continue
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        faces.append(
            '@font-face { font-family: "Noto Serif CJK SC"; '
            'src: url(data:font/woff2;base64,%s) format("woff2"); '
            'font-weight: %d; font-style: normal; font-display: swap; }'
            % (b64, weight))
    return "\n".join(faces)


def styles():
    base = io.open(ASSETS / "tokens.css", encoding="utf-8").read()
    base = re.sub(r"@font-face\s*\{[^}]*\}", "", base)
    relation = io.open(ASSETS / "tokens-relation.css", encoding="utf-8").read()
    components = io.open(ASSETS / "components.css", encoding="utf-8").read()
    return base + "\n" + relation, components


def main():
    tok, comp = styles()
    page = io.open(TEMPLATE, encoding="utf-8").read()
    page = (page
            .replace("/*__FONT_FACES__*/", font_faces())
            .replace("/*__TOKENS__*/", tok)
            .replace("/*__COMPONENTS__*/", comp))

    problems = []
    if page.count("https://"):
        problems.append("出现 https:// %d 处" % page.count("https://"))
    if page.count("http://"):
        problems.append("出现 http:// %d 处" % page.count("http://"))
    if "<script src" in page or "<link " in page or "@import" in page:
        problems.append("存在外部脚本 / 样式引用")
    ext = re.findall(r'url\((?!["\']?data:)(?!["\']?#)[^)]*\)', page)
    if ext:
        problems.append("存在非 data: 的 url() %d 处：%s" % (len(ext), ext[:3]))
    if problems:
        raise SystemExit("自检失败\n  " + "\n  ".join(problems))

    io.open(OUT, "w", encoding="utf-8").write(page)
    print("ok  %-24s %6.1f KB" % (OUT.name, OUT.stat().st_size / 1024.0))


if __name__ == "__main__":
    main()
