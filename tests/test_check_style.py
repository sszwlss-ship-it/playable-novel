# -*- coding: utf-8 -*-
"""评测/check_style.py 的单元测试。

覆盖三类容易写错的地方：
1. 误报：合法写法不能被报（var 封装、微调间距、非留白属性）
2. 漏报：真的违规必须报（外链、字面色、漂移间距、未定义变量）
3. 聚合：同类颜色要能归到一组，否则几百条输出没法用
"""

import sys
import unittest
from pathlib import Path

# 让测试能 import 评测/ 下的模块
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "评测"))

import check_style as cs  # noqa: E402


def scan(css: str, tokens=None):
    """跑一遍检查，返回 Report。css 是 <style> 里的内容。"""
    rep = cs.Report()
    text = f"<style>{css}</style>"
    tokens = tokens or set()
    cs.check_external(text, "t.html", rep)
    for m in cs.STYLE_BLOCK.finditer(text):
        block = m.group(1)
        base = cs.line_of(text, m.start(1))
        cs.check_colors(block, base, "t.html", rep)
        cs.check_spacing(block, base, "t.html", rep)
        local = set(cs.re.findall(r"(--[\w-]+)\s*:", block))
        cs.check_vars(block, base, "t.html", tokens, local, rep)
    return rep


def kinds(rep, kind):
    return [e for e in rep.errors if e[0] == kind]


class TestColors(unittest.TestCase):
    def test_literal_rgba_is_reported(self):
        rep = scan(".a{background:rgba(212,180,131,0.18)}")
        self.assertEqual(len(kinds(rep, "硬编码颜色")), 1)

    def test_literal_hex_is_reported(self):
        rep = scan(".a{color:#d4b483}")
        self.assertEqual(len(kinds(rep, "硬编码颜色")), 1)

    def test_var_is_clean(self):
        rep = scan(".a{color:var(--gold)}")
        self.assertEqual(kinds(rep, "硬编码颜色"), [])

    def test_var_with_fallback_is_clean(self):
        # var(--gold, #d4b483) 的回退值是允许的
        rep = scan(".a{color:var(--gold, #d4b483)}")
        self.assertEqual(kinds(rep, "硬编码颜色"), [])

    def test_rgb_wrapping_vars_is_clean(self):
        # rgb(var(--r), var(--g), var(--b)) 是变量封装，合法
        rep = scan(".a{background:rgba(var(--r), var(--g), var(--b), 0.94)}")
        self.assertEqual(kinds(rep, "硬编码颜色"), [])

    def test_keywords_are_clean(self):
        for v in ("transparent", "currentColor", "inherit", "none"):
            rep = scan(".a{color:%s}" % v)
            self.assertEqual(kinds(rep, "硬编码颜色"), [], v)

    def test_same_color_groups_together(self):
        rep = scan(".a{background:rgba(212,180,131,0.1)}.b{background:rgba(212,180,131,0.2)}")
        groups = {e[4] for e in kinds(rep, "硬编码颜色")}
        self.assertEqual(groups, {"212,180,131"})

    def test_hex_suggestion_known(self):
        self.assertIn("--gold", cs.suggest_for("#d4b483"))
        self.assertIn("--bg-root", cs.suggest_for("#080b12"))

    def test_shadow_literal_allowed(self):
        # box-shadow / text-shadow 里的 rgba(0,0,0,x) 是文档写明的例外
        rep = scan(".a{box-shadow:0 2px 8px rgba(0,0,0,0.4)}")
        self.assertEqual(kinds(rep, "硬编码颜色"), [])

    def test_shadow_with_colored_glow_still_ok(self):
        # 阴影整体跳过颜色检查，但其它属性照查
        rep = scan(".a{box-shadow:0 0 14px rgba(212,180,131,0.35);background:rgba(212,180,131,0.1)}")
        self.assertEqual(len(kinds(rep, "硬编码颜色")), 1)

    def test_background_literal_still_reported(self):
        rep = scan(".a{background:rgba(0,0,0,0.8)}")
        self.assertEqual(len(kinds(rep, "硬编码颜色")), 1)


class TestSpacing(unittest.TestCase):
    def test_multiple_of_four_is_clean(self):
        for v in (4, 8, 12, 16, 24, 32, 36, 64, 100):
            rep = scan(".a{padding:%dpx}" % v)
            self.assertEqual(kinds(rep, "间距"), [], v)

    def test_micro_values_are_clean(self):
        # 5/6/9/10/11 是合法的光学微调
        for v in (1, 2, 3, 5, 6, 9, 10, 11):
            rep = scan(".a{padding:0 %dpx}" % v)
            self.assertEqual(kinds(rep, "间距"), [], v)

    def test_negative_micro_is_clean(self):
        rep = scan(".a{top:-6px}")
        self.assertEqual(kinds(rep, "间距"), [])

    def test_drift_is_reported(self):
        # 注意 52/60/76 都是 4 的倍数，属于合法值，不能放进这里
        for v in (14, 18, 22, 26, 30, 34, 50, 110):
            rep = scan(".a{margin:%dpx}" % v)
            self.assertEqual(len(kinds(rep, "间距")), 1, v)

    def test_non_spacing_props_ignored(self):
        # 高度、字号、圆角不是留白，不该按 4 倍数管
        css = ".a{height:22px;font-size:13px;border-radius:13px;width:46px;line-height:1.9}"
        rep = scan(css)
        self.assertEqual(kinds(rep, "间距"), [])

    def test_gap_and_inset_checked(self):
        rep = scan(".a{gap:18px;inset:0 22px}")
        self.assertEqual(len(kinds(rep, "间距")), 2)


class TestVars(unittest.TestCase):
    def test_undefined_var_reported(self):
        rep = scan(".a{color:var(--nope)}")
        self.assertEqual(len(kinds(rep, "未定义变量")), 1)

    def test_token_var_ok(self):
        rep = scan(".a{color:var(--gold)}", tokens={"--gold"})
        self.assertEqual(kinds(rep, "未定义变量"), [])

    def test_local_definition_ok(self):
        rep = scan(":root{--mine:#fff}.a{color:var(--mine)}")
        self.assertEqual(kinds(rep, "未定义变量"), [])


class TestExternal(unittest.TestCase):
    def test_cdn_reported(self):
        rep = cs.Report()
        cs.check_external('<script src="https://cdn.tailwindcss.com/3"></script>', "t.html", rep)
        self.assertEqual(len(rep.errors), 1)

    def test_unpkg_reported(self):
        rep = cs.Report()
        cs.check_external('<script src="https://unpkg.com/lucide@1/x.js"></script>', "t.html", rep)
        self.assertEqual(len(rep.errors), 1)

    def test_localhost_allowed(self):
        rep = cs.Report()
        cs.check_external('<a href="http://localhost:8765/api">x</a>', "t.html", rep)
        self.assertEqual(rep.errors, [])

    def test_relative_path_allowed(self):
        rep = cs.Report()
        cs.check_external('<link href="./assets/tokens.css">', "t.html", rep)
        self.assertEqual(rep.errors, [])

    def test_comment_ignored(self):
        rep = cs.Report()
        cs.check_external("<!-- https://example.com 示例 -->", "t.html", rep)
        self.assertEqual(rep.errors, [])


class TestMigrationHints(unittest.TestCase):
    def test_lucide_hint(self):
        rep = cs.Report()
        cs.check_migration_hints('<i data-lucide="search"></i>', "t.html", rep)
        self.assertTrue(any("data-icon" in h[3] for h in rep.hints))

    def test_tailwind_hint(self):
        rep = cs.Report()
        cs.check_migration_hints('<div class="flex items-center gap-4 text-sm">', "t.html", rep)
        self.assertTrue(any("Tailwind" in h[3] for h in rep.hints))

    def test_plain_class_not_flagged(self):
        # .flexbox / .grid-area 这类普通类名不该被当成 Tailwind
        for cls in ('flexbox', 'grid-area', 'my-card', 'costume'):
            rep = cs.Report()
            cs.check_migration_hints('<div class="%s">' % cls, "t.html", rep)
            self.assertEqual([h for h in rep.hints if "Tailwind" in h[3]], [], cls)


class TestRealRepo(unittest.TestCase):
    """对仓库里真实存在的令牌文件做一次冒烟检查。"""

    def test_tokens_css_exists_and_parses(self):
        tokens = cs.load_tokens(cs.TOKENS_PATH)
        self.assertGreater(len(tokens), 50, "令牌表变量太少，可能路径错了")
        for name in ("--bg-root", "--gold", "--blue", "--text-main", "--ease"):
            self.assertIn(name, tokens)


if __name__ == "__main__":
    unittest.main()
