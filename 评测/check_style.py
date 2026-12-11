#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
样式规范检查器 —— 把《交互与视觉规范-v1.md》变成可执行的约束

【定位说明 2026-12-04】
正解是 Stylelint（declaration-property-value-allowed-list / color-no-hex 等），
但 Stylelint 需要 Node，与仓库「运行期零依赖」的硬约束冲突。
本脚本是**零依赖条件下的临时替代**，不是长期方案。
若将来允许引入 Node 工具链，本脚本应废弃。
见 文档/依赖与选型原则.md §3.5

检查四类问题：
  1. 外链        页面里出现 CDN / http(s):// 外部资源
  2. 硬编码颜色  颜色属性直接写 #hex / rgb() / rgba()，不经过令牌
  3. 间距不合规  margin/padding/gap 用了非 4 倍数的 px
  4. 未定义变量  用了 var(--xxx) 但令牌里没有

用法：
    python 评测/check_style.py                    # 扫 前端展示/
    python 评测/check_style.py --dir gemini功能    # 扫指定目录
    python 评测/check_style.py --all              # 连 _ 开头的临时文件一起扫
    python 评测/check_style.py --verbose          # 列出所有通过项

退出码：0 = 无错误，1 = 有错误（可直接用于提交前检查）

零第三方依赖：只用标准库。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent
TOKENS_PATH = REPO_ROOT / "前端展示" / "assets" / "tokens.css"

# 允许的非 4 倍数间距（0 特殊处理）
SPACING_ALLOWED = {0, 4, 8, 12, 16, 20, 24, 32, 40, 48, 64, 80}

# 微调区：≤ 这个值的间距一律放过。
# 理由：5px/6px/9px/10px/11px 这类是按钮内边距、徽章光学的合法微调，
# 强制 4 倍数反而会破坏视觉。真正要抓的是 14/22/52/60 这种"漂移"值。
SPACING_MICRO_MAX = 12

# 只对这些"留白类"属性检查 4 倍数。height/width/radius/font-size 不在此列——
# 组件高度 22/26/34/36/38/46px 是实测值，不该被这条规则判违规。
SPACING_PROPS = re.compile(
    r"^(margin|padding)(-(top|right|bottom|left|inline|block)(-(start|end))?)?$"
    r"|^(gap|row-gap|column-gap)$"
    r"|^(top|right|bottom|left)$"
    r"|^inset(-(inline|block)(-(start|end))?)?$",
    re.I,
)

COLOR_PROPS = re.compile(
    r"^(color|background|background-color|border|border-color|border-(top|right|bottom|left)(-color)?"
    r"|outline|outline-color|box-shadow|text-shadow|fill|stroke|accent-color|caret-color"
    r"|border-(top|right|bottom|left)-color|column-rule-color)$",
    re.I,
)

# 颜色关键字不算硬编码
COLOR_KEYWORDS = {
    "transparent", "currentcolor", "inherit", "initial", "unset",
    "none", "auto", "revert", "revert-layer",
}

EXTERNAL_PATTERNS = [
    (re.compile(r"https?://[^\s\"')]+"), "http(s) 外链"),
    (re.compile(r"//(?:cdn|unpkg|jsdelivr|cdnjs)\.", re.I), "协议相对 CDN"),
    (re.compile(r"unpkg\.com|jsdelivr\.net|cdnjs\.cloudflare\.com|cdn\.tailwindcss\.com", re.I), "已知 CDN"),
    (re.compile(r"fonts\.googleapis\.com|fonts\.gstatic\.com", re.I), "Google Fonts"),
]

HARD_COLOR = re.compile(
    r"#[0-9a-fA-F]{3,8}\b"
    r"|(?:rgba?|hsla?)\s*\([^)]*\)",
)

VAR_REF = re.compile(r"var\(\s*(--[\w-]+)")

# ---------------------------------------------------------------------------
# 字面色值 → 应该用哪个令牌。用于把几百条同类问题聚合成一条可操作的结论。
# ---------------------------------------------------------------------------

TOKEN_SUGGEST = {
    "212,180,131": "--gold / --gold-light / --border-gold / --border-gold-strong",
    "243,223,193": "--gold-light",
    "255,255,255": "--surface-1/2/3（面）或 --border-subtle（线）或 --text-*（字）",
    "8,11,18":     "--bg-root",
    "6,9,16":      "--bg-deep",
    "13,15,20":    "--bg-paper",
    "94,158,255":  "--blue",
    "251,191,36":  "--amber",
    "248,113,113": "--red",
    "167,139,250": "--purple",
    "18,22,31":    "--surface-1（阅读器浮卡）",
    "0,0,0":       "阴影请用 --shadow-card / --shadow-hover / --shadow-modal",
}

HEX_SUGGEST = {
    "#080b12": "--bg-root",
    "#060910": "--bg-deep",
    "#0d0f14": "--bg-paper",
    "#d4b483": "--gold",
    "#f3dfc1": "--gold-light",
    "#5e9eff": "--blue",
    "#fbbf24": "--amber",
    "#f87171": "--red",
    "#a78bfa": "--purple",
    "#ffffff": "白字用 --text-main；在白底上的深字用 --text-inverse",
}


def suggest_for(key: str) -> str:
    """分组键 → 该换哪个令牌。键可能是 'r,g,b' 或 '#hex'。"""
    if key.startswith("#"):
        return HEX_SUGGEST.get(key, "没有对应令牌，建议新增")
    return TOKEN_SUGGEST.get(key, "没有对应令牌，建议新增")


def color_key(literal: str) -> tuple[str, str]:
    """把任意色值归一成 (分组键, 建议)。"""
    s = literal.strip().lower()
    m = re.match(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", s)
    if m:
        key = f"{m.group(1)},{m.group(2)},{m.group(3)}"
        return key, suggest_for(key)
    m = re.search(r"#[0-9a-f]{3,8}", s)
    if m:
        hexv = m.group(0)
        # 三位缩写展开
        if len(hexv) == 4:
            hexv = "#" + "".join(c * 2 for c in hexv[1:])
        return hexv, suggest_for(hexv)
    return s[:24], "无法识别"

# 常见迁移提示（不算错误，只提示）
MIGRATION_HINTS = [
    (re.compile(r"\bdata-lucide\s*="), "用了 lucide 的 data-lucide，应改成 data-icon"),
    (re.compile(r"\blucide\.createIcons\b"), "调用了 lucide.createIcons，应改成 Icons.hydrate"),
    # 只认真正的 Tailwind 工具类组合（至少两个特征 token 同时出现），
    # 避免把 .flexbox / .grid-area 这类普通类名误判
    (re.compile(
        r"""class\s*=\s*["'][^"']*"""
        r"""(?:\b(?:px|py|pt|pb|pl|pr|mx|my|mt|mb|ml|mr|gap|space-[xy])-\d+"""
        r"""|\b(?:items|justify|content|self)-(?:center|start|end|between|around|evenly|stretch)"""
        r"""|\b(?:w|h|min-w|min-h|max-w|max-h)-\d+"""
        r"""|\btext-(?:xs|sm|base|lg|xl|\dxl)"""
        r"""|\brounded(?:-[\w]+)?\b"""
        r"""|\bbg-(?:white|black|slate|gray|zinc|neutral|stone)"""
        r"""|\bflex-1\b|\bshrink-0\b|\btruncate\b)"""
        r"""[^"']*["']""",
        re.I,
    ), "疑似 Tailwind utility class，应改用 components.css"),
]

STYLE_BLOCK = re.compile(r"<style[^>]*>(.*?)</style>", re.S | re.I)
STYLE_ATTR = re.compile(r"""style\s*=\s*["']([^"']*)["']""", re.I)
DECL = re.compile(r"([-a-zA-Z]+)\s*:\s*([^;{}]+)")
CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)


def strip_comments(css: str) -> str:
    """去掉 CSS 注释，避免把注释里的示例代码当成真代码报错。"""
    return CSS_COMMENT.sub("", css)


# ---------------------------------------------------------------------------
# 令牌表
# ---------------------------------------------------------------------------

def load_tokens(path: Path) -> set[str]:
    """从 tokens.css 里读出所有已定义的变量名。"""
    if not path.exists():
        return set()
    text = path.read_text(encoding="utf-8", errors="replace")
    return set(re.findall(r"(--[\w-]+)\s*:", text))


# ---------------------------------------------------------------------------
# 问题收集
# ---------------------------------------------------------------------------

class Report:
    def __init__(self) -> None:
        self.errors: list[tuple[str, int, str, str, str]] = []  # (类别, 行, 文件, 描述, 分组键)
        self.hints: list[tuple[str, int, str, str]] = []
        self.checked = 0

    def error(self, kind: str, line: int, fname: str, detail: str, group: str = "") -> None:
        self.errors.append((kind, line, fname, detail, group))

    def hint(self, kind: str, line: int, fname: str, detail: str) -> None:
        self.hints.append((kind, line, fname, detail))


KIND_ORDER = ["外链", "硬编码颜色", "间距", "未定义变量", "迁移提示"]


def line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def check_colors(css: str, base_line: int, fname: str, rep: Report) -> None:
    """颜色属性里不许出现字面色值。"""
    css = strip_comments(css)
    for m in DECL.finditer(css):
        prop = m.group(1).strip().lower()
        value = m.group(2).strip()
        if not COLOR_PROPS.match(prop):
            continue
        # 例外：阴影里的 rgba(0,0,0,x) 允许字面量。
        # 理由见 文档/依赖与选型原则.md —— 透明度的组合值不值得为它造一套令牌，
        # 而 CSS 没有"从令牌派生的阴影"标准写法（color-mix 已在别处使用）。
        if prop in ("box-shadow", "text-shadow"):
            continue
        low = value.lower().strip()
        if low in COLOR_KEYWORDS:
            continue
        # var() 里包着字面色值是允许的（如 var(--x, #fff) 的回退值）
        stripped = re.sub(r"var\([^)]*\)", "", low)
        hit = HARD_COLOR.search(stripped)
        if not hit:
            continue
        literal = hit.group(0)
        # rgb(var(--r), var(--g), var(--b)) 这类变量封装是合法的：
        # 剥掉 var() 后会留下空分量，如 "rgba(, , , 0.94)"
        if literal.lower().startswith(("rgb", "hsl")) and re.search(r"\(\s*,", literal):
            continue
        if literal.lower().startswith(("rgb", "hsl")) and not re.search(r"\d", literal):
            continue
        line = base_line + line_of(css, m.start()) - 1
        snippet = re.sub(r"\s+", " ", f"{prop}: {value}")[:70]
        key, suggest = color_key(literal)
        rep.error("硬编码颜色", line, fname, f"{snippet}  → {suggest}", group=key)


def check_spacing(css: str, base_line: int, fname: str, rep: Report) -> None:
    """留白类属性必须是 4 的倍数。"""
    css = strip_comments(css)
    for m in DECL.finditer(css):
        prop = m.group(1).strip().lower()
        value = m.group(2).strip()
        if not SPACING_PROPS.match(prop):
            continue
        for num in re.finditer(r"(-?\d+(?:\.\d+)?)px", value):
            v = float(num.group(1))
            if v == 0:
                continue
            # 微调区放过：小值多为按钮内边距、徽章的合法光学修正（含负值）
            if abs(v) <= SPACING_MICRO_MAX:
                continue
            # 真正的规则：间距必须是 4 的倍数
            if v % 4 == 0:
                continue
            line = base_line + line_of(css, m.start()) - 1
            snippet = re.sub(r"\s+", " ", f"{prop}: {value}")[:60]
            rep.error("间距", line, fname,
                      f"{snippet}  → {num.group(1)}px 不是 4 的倍数")


def check_vars(css: str, base_line: int, fname: str, tokens: set[str],
               local_defs: set[str], rep: Report) -> None:
    """var() 引用的变量必须存在（令牌里或有页面内定义）。"""
    css = strip_comments(css)
    for m in VAR_REF.finditer(css):
        name = m.group(1)
        if name in tokens or name in local_defs:
            continue
        line = base_line + line_of(css, m.start()) - 1
        rep.error("未定义变量", line, fname, f"var({name}) 找不到定义")


def check_external(text: str, fname: str, rep: Report) -> None:
    """外链扫描（整份文件，不只是 style）。"""
    for line_no, line in enumerate(text.splitlines(), 1):
        # 忽略注释里的示例
        stripped = line.strip()
        if stripped.startswith("<!--") or stripped.startswith("//"):
            continue
        for pat, label in EXTERNAL_PATTERNS:
            m = pat.search(line)
            if not m:
                continue
            # 允许 rel="stylesheet" 之类的本地路径，只认真的外部域名
            hit = m.group(0)
            if "localhost" in hit or "127.0.0.1" in hit:
                continue
            rep.error("外链", line_no, fname, f"{label}：{hit[:60]}")
            break


def check_migration_hints(text: str, fname: str, rep: Report) -> None:
    for pat, msg in MIGRATION_HINTS:
        for m in pat.finditer(text):
            rep.hint("迁移提示", line_of(text, m.start()), fname, msg)


def check_file(path: Path, tokens: set[str], rep: Report) -> None:
    text = path.read_text(encoding="utf-8", errors="replace")
    fname = str(path.name)
    rep.checked += 1

    check_external(text, fname, rep)
    check_migration_hints(text, fname, rep)

    # 页面内 :root 或任意位置定义的变量，也算已定义
    local_defs = set(re.findall(r"(--[\w-]+)\s*:", text))

    # 1) <style> 块
    for block in STYLE_BLOCK.finditer(text):
        css = block.group(1)
        base = line_of(text, block.start(1))
        check_colors(css, base, fname, rep)
        check_spacing(css, base, fname, rep)
        check_vars(css, base, fname, tokens, local_defs, rep)

    # 2) 行内 style="..."
    for attr in STYLE_ATTR.finditer(text):
        css = attr.group(1)
        base = line_of(text, attr.start(1))
        check_colors(css, base, fname, rep)
        check_spacing(css, base, fname, rep)
        check_vars(css, base, fname, tokens, local_defs, rep)


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------

C_RESET = "\033[0m"
C_RED = "\033[31m"
C_YELLOW = "\033[33m"
C_GREEN = "\033[32m"
C_DIM = "\033[2m"
C_BOLD = "\033[1m"


def colorize(s: str, c: str, enabled: bool) -> str:
    return f"{c}{s}{C_RESET}" if enabled else s


def print_report(rep: Report, files: list[Path], verbose: bool, use_color: bool,
                 detail: bool = False) -> None:
    red = lambda s: colorize(s, C_RED, use_color)
    yel = lambda s: colorize(s, C_YELLOW, use_color)
    grn = lambda s: colorize(s, C_GREEN, use_color)
    dim = lambda s: colorize(s, C_DIM, use_color)
    bold = lambda s: colorize(s, C_BOLD, use_color)

    print()
    print(bold("样式规范检查"))
    print(dim(f"  扫描 {len(files)} 个文件 · 令牌表 {len(tokens_cache)} 个变量"))
    print()

    if not rep.errors and not rep.hints:
        print(grn("  ✅ 全部通过，没有发现问题"))
        print()
        return

    by_kind: dict[str, list] = {}
    for kind, line, fname, detail_, group in rep.errors:
        by_kind.setdefault(kind, []).append((line, fname, detail_, group))

    for kind in KIND_ORDER:
        items = by_kind.get(kind)
        if not items:
            continue

        if kind == "硬编码颜色" and not detail:
            # 聚合模式：按基础色分组，给出"该换成哪个令牌"的结论
            agg: dict[str, list] = {}
            for line, fname, detail_, group in items:
                agg.setdefault(group, []).append((line, fname, detail_))
            print(red(f"【{kind}】{len(items)} 处，分布在 {len(agg)} 种颜色"))
            for key, hits in sorted(agg.items(), key=lambda x: -len(x[1])):
                print(f"  {bold(str(len(hits)).rjust(4) + ' 处')}  {key:<16} → {suggest_for(key)}")
                if verbose:
                    files_in = sorted({h[1] for h in hits})
                    print(dim(f"        出现在：{', '.join(files_in[:6])}"))
            print()
            continue

        print(red(f"【{kind}】{len(items)} 处"))
        for line, fname, detail_, group in sorted(items, key=lambda x: (x[1], x[0]))[:60 if not detail else 9999]:
            print(f"  {dim(fname + ':' + str(line)):>28}  {detail_}")
        if len(items) > 60 and not detail:
            print(dim(f"  …… 还有 {len(items) - 60} 处，用 --detail 查看全部"))
        print()

    if rep.hints:
        by_hint: dict[str, int] = {}
        for _, _, _, detail_ in rep.hints:
            by_hint[detail_] = by_hint.get(detail_, 0) + 1
        print(yel(f"【迁移提示】{len(rep.hints)} 处（不算错误，但建议处理）"))
        for detail_, n in sorted(by_hint.items(), key=lambda x: -x[1]):
            print(f"  {n:>3} 次  {detail_}")
        if verbose:
            seen = 0
            for kind, line, fname, detail_ in rep.hints:
                if seen >= 40:
                    print(dim(f"        …… 还有 {len(rep.hints) - seen} 处"))
                    break
                print(dim(f"        {fname}:{line}  {detail_[:50]}"))
                seen += 1
        print()

    print(bold(f"总结：{len(rep.errors)} 个错误 · {len(rep.hints)} 个提示"))


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

tokens_cache: set[str] = set()


def main() -> int:
    ap = argparse.ArgumentParser(description="样式规范检查器")
    ap.add_argument("--dir", action="append", default=None,
                    help="要扫描的目录，可重复。默认 前端展示")
    ap.add_argument("--all", action="store_true", help="连 _ 开头的临时文件也扫")
    ap.add_argument("--verbose", action="store_true", help="输出更多细节")
    ap.add_argument("--detail", action="store_true",
                    help="逐条列出所有问题（默认同类聚合）")
    ap.add_argument("--no-color", action="store_true", help="关闭颜色")
    ap.add_argument("--quiet", action="store_true", help="只在有错误时输出")
    args = ap.parse_args()

    targets = args.dir or ["前端展示"]
    files: list[Path] = []
    for t in targets:
        p = (REPO_ROOT / t) if not os.path.isabs(t) else Path(t)
        if not p.exists():
            print(f"跳过不存在的目录：{t}")
            continue
        for f in sorted(p.rglob("*.html")):
            if not args.all and f.name.startswith("_"):
                continue
            files.append(f)

    if not files:
        print("没有找到要检查的 .html 文件")
        return 0

    global tokens_cache
    tokens_cache = load_tokens(TOKENS_PATH)

    rep = Report()
    for f in files:
        check_file(f, tokens_cache, rep)

    use_color = (not args.no_color) and sys.stdout.isatty()
    if not (args.quiet and not rep.errors):
        print_report(rep, files, args.verbose, use_color, args.detail)

    return 1 if rep.errors else 0


if __name__ == "__main__":
    sys.exit(main())
