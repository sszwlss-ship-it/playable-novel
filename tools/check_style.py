#!/usr/bin/env python3
"""穿书 2.4 设计令牌与样式静态检查器（05_界面规范.md §七 / AC-19）.

仅使用 Python 标准库，扫描 web/**/*.html 与 web/css/*.css（tokens.css 除外），检查四类违规：
  1. EXTERNAL_URL   出现 https:// 或 http:// 外链（CDN、字体、外网图片等）
  2. HARDCODED_HEX  非 tokens.css 出现硬编码 #hex 颜色
  3. NON_GRID_PX    CSS 中出现非 4 倍数的 px 数值（白名单：字号、圆角、边框/描边线宽及 <=3px 细线）
  4. UNDEFINED_VAR  引用了未在 web/css/tokens.css 中定义的 CSS 变量 var(--xxx)

退出码：0 表示 0 问题；1 表示存在违规。
"""

from __future__ import annotations

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
TOKENS_CSS = WEB_DIR / "css" / "tokens.css"

COMMENT_CSS_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
COMMENT_HTML_RE = re.compile(r"<!--.*?-->", re.DOTALL)
SCRIPT_BLOCK_RE = re.compile(r"<script\b[^>]*>.*?</script>", re.DOTALL | re.IGNORECASE)
STYLE_BLOCK_RE = re.compile(r"<style\b[^>]*>(.*?)</style>", re.DOTALL | re.IGNORECASE)
INLINE_STYLE_RE = re.compile(r"""\bstyle\s*=\s*(["'])(.*?)\1""", re.DOTALL | re.IGNORECASE)

TOKEN_DEF_RE = re.compile(r"(--[a-zA-Z0-9_-]+)\s*:")
VAR_USE_RE = re.compile(r"var\(\s*(--[a-zA-Z0-9_-]+)")
EXT_URL_RE = re.compile(r"https?://[^\s\"')<>]+", re.IGNORECASE)
HEX_COLOR_RE = re.compile(r"(?<![a-zA-Z0-9_-])#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b")
PX_VALUE_RE = re.compile(r"(?<![a-zA-Z0-9_.-])(-?\d+(?:\.\d+)?)px\b")

# 05_界面规范.md §七 白名单属性：字号、圆角、线宽/描边、阴影微调与媒体查询断点
PX_PROP_WHITELIST = (
    "font-size",
    "border",
    "border-top",
    "border-right",
    "border-bottom",
    "border-left",
    "border-width",
    "border-top-width",
    "border-right-width",
    "border-bottom-width",
    "border-left-width",
    "border-radius",
    "border-top-left-radius",
    "border-top-right-radius",
    "border-bottom-left-radius",
    "border-bottom-right-radius",
    "outline",
    "outline-width",
    "outline-offset",
    "stroke-width",
    "-webkit-text-stroke",
    "-webkit-text-stroke-width",
    "box-shadow",
    "text-shadow",
    "filter",
    "backdrop-filter",
    "-webkit-backdrop-filter",
    "letter-spacing",
)


def strip_preserving_lines(text: str, pattern: re.Pattern[str]) -> str:
    return pattern.sub(lambda m: "\n" * m.group(0).count("\n"), text)


def line_no(text: str, pos: int) -> int:
    return 1 + text.count("\n", 0, pos)


def load_defined_tokens() -> set[str]:
    if not TOKENS_CSS.exists():
        raise FileNotFoundError(f"找不到令牌文件: {TOKENS_CSS}")
    raw = strip_preserving_lines(TOKENS_CSS.read_text(encoding="utf-8"), COMMENT_CSS_RE)
    return set(TOKEN_DEF_RE.findall(raw))


def check_css_snippet(
    css_text: str,
    rel_path: str,
    base_line: int,
    defined_tokens: set[str],
    issues: list[str],
    allow_hex: bool = False,
) -> None:
    clean = strip_preserving_lines(css_text, COMMENT_CSS_RE)

    for m in EXT_URL_RE.finditer(clean):
        ln = base_line + line_no(clean, m.start()) - 1
        issues.append(f"[EXTERNAL_URL] {rel_path}:{ln} 禁止外链 {m.group(0)}")

    for m in VAR_USE_RE.finditer(clean):
        var_name = m.group(1)
        if var_name not in defined_tokens:
            ln = base_line + line_no(clean, m.start()) - 1
            issues.append(f"[UNDEFINED_VAR] {rel_path}:{ln} 未定义的 CSS 变量 {var_name}")

    if allow_hex:
        return

    for idx, line in enumerate(clean.splitlines(), start=base_line):
        # 检查硬编码 #hex（排除选择器 #id：选择器在 '{' 之前，声明在 '{' 之后或无 '{' 的行内样式）
        decl_part = line.split("{", 1)[1] if "{" in line else (line if ":" in line else "")
        if decl_part:
            for hm in HEX_COLOR_RE.finditer(decl_part):
                issues.append(f"[HARDCODED_HEX] {rel_path}:{idx} 硬编码颜色 {hm.group(0)}")

        # 检查 px 数值（跳过 @media 查询行）
        stripped = line.strip()
        if stripped.startswith("@media") or ":" not in decl_part:
            continue
        for stmt in decl_part.replace("}", "").split(";"):
            if ":" not in stmt:
                continue
            prop, val = stmt.split(":", 1)
            prop_name = prop.strip().lower()
            if prop_name.startswith("--"):
                continue
            if any(prop_name == w or prop_name.startswith(w + "-") for w in PX_PROP_WHITELIST):
                continue
            for pm in PX_VALUE_RE.finditer(val):
                num = float(pm.group(1))
                abs_num = abs(num)
                # 0..3px 属于细线/微间隙（如 1px 描边、2px 微缩阶段条间隙、3px 状态竖条），其余必须为 4 的整数倍
                if abs_num <= 3.0:
                    continue
                if not abs_num.is_integer() or int(abs_num) % 4 != 0:
                    issues.append(
                        f"[NON_GRID_PX] {rel_path}:{idx} 属性 '{prop_name}' 出现非 4 倍数尺寸 {pm.group(0)}"
                    )


def check_html_file(path: pathlib.Path, defined_tokens: set[str], issues: list[str]) -> None:
    rel = path.relative_to(ROOT).as_posix()
    raw = path.read_text(encoding="utf-8")
    no_comments = strip_preserving_lines(raw, COMMENT_HTML_RE)

    # 1. HTML 全文（含 script）均不得引用外部 https:// / http:// CDN 或外网资源
    for m in EXT_URL_RE.finditer(no_comments):
        url = m.group(0)
        # 允许 SVG XML 命名空间声明 http://www.w3.org/2000/svg
        if url.startswith("http://www.w3.org/"):
            continue
        ln = line_no(no_comments, m.start())
        issues.append(f"[EXTERNAL_URL] {rel}:{ln} 禁止外链 {url}")

    # 剥离 <script> 后检查 HTML 标签与内联样式
    markup_only = strip_preserving_lines(no_comments, SCRIPT_BLOCK_RE)

    for sm in STYLE_BLOCK_RE.finditer(markup_only):
        base_ln = line_no(markup_only, sm.start(1))
        check_css_snippet(sm.group(1), rel, base_ln, defined_tokens, issues, allow_hex=False)

    without_style_blocks = strip_preserving_lines(markup_only, STYLE_BLOCK_RE)
    for im in INLINE_STYLE_RE.finditer(without_style_blocks):
        base_ln = line_no(without_style_blocks, im.start(2))
        check_css_snippet(im.group(2), rel, base_ln, defined_tokens, issues, allow_hex=False)

    # 检查标签属性上的硬编码颜色（如 fill="#xxx" stroke="#xxx"）
    no_inline_style = strip_preserving_lines(without_style_blocks, INLINE_STYLE_RE)
    for m in re.finditer(r"""\b(?:fill|stroke|color|bgcolor)\s*=\s*["'](#(?:[0-9a-fA-F]{3,8}))["']""", no_inline_style):
        ln = line_no(no_inline_style, m.start())
        issues.append(f"[HARDCODED_HEX] {rel}:{ln} HTML 属性出现硬编码颜色 {m.group(1)}")


def main() -> int:
    if not WEB_DIR.exists():
        print(f"错误: 未找到前端目录 {WEB_DIR}", file=sys.stderr)
        return 2

    defined_tokens = load_defined_tokens()
    issues: list[str] = []

    css_files = sorted((WEB_DIR / "css").glob("*.css"))
    # relation_v3 为旧版全景图谱迁移模板，自带一套旧设计令牌（tokens.css/tokens-relation.css/components.css），按旧视觉原样保留
    html_files = sorted(
        p for p in WEB_DIR.rglob("*.html") if "relation_v3" not in p.relative_to(WEB_DIR).parts
    )

    for css_file in css_files:
        rel = css_file.relative_to(ROOT).as_posix()
        is_tokens = css_file.resolve() == TOKENS_CSS.resolve()
        check_css_snippet(
            css_file.read_text(encoding="utf-8"),
            rel,
            1,
            defined_tokens,
            issues,
            allow_hex=is_tokens,
        )

    for html_file in html_files:
        check_html_file(html_file, defined_tokens, issues)

    if issues:
        for item in issues:
            print(item)
        print(f"\n检查未通过：共发现 {len(issues)} 处样式规范问题。")
        return 1

    print(
        f"OK: check_style 通过（已扫描 {len(css_files)} 个 CSS 文件、{len(html_files)} 个 HTML 文件，"
        f"登记令牌 {len(defined_tokens)} 项，0 问题）。"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
