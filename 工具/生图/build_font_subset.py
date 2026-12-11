# -*- coding: utf-8 -*-
"""思源宋体子集化：只保留页面真正会渲染的字，产物进 vendor/fonts/。

构建期工具（依赖 fonttools + brotli），运行期不加载。

字集 = 四本解说正文的高频 3500 字 ∪ 结构化数据（人物 / 幕名 / 阵营 / 关键词）
       ∪ 界面文案 ∪ ASCII 与常用标点。

用法：
    pip install fonttools brotli
    python 工具/生图/build_font_subset.py --font-dir <放着 NotoSerifSC-{Regular,Bold}.otf 的目录>

源字体 11–12 MB 一个，不进仓库，从
https://github.com/notofonts/noto-cjk （Serif/SubsetOTF/SC/）下载。
换书或加新文案后要重建，否则新字会掉回 SimSun。
"""
import argparse
import os
import sys
from collections import Counter

from fontTools import subset

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
OUT = os.path.join(ROOT, "前端展示", "assets", "vendor", "fonts")

UI_TEXT = """
小说图书馆 返回书架 关系图 读正文 跳过 虚构示例 四部作品 已就绪 世界 人物 地点 时间线 幕 关键词
加载中 重试 请用 开图书馆 打开 创世 创造 词 点云 粒子 鼠标 按住 拖动 进入 书架 加工中心 设置
阅读器 沉浸 封面 标签 作者 简介 字数 章节 进度 状态 完成 进行中 排队中 未开始 失败 待重建 部分失败
按住创造 松手 让世界自己长出来 你的手就是创世的手 这个世界还没有名字 把词聚到一起
第一幕 第二幕 第三幕 第四幕 第五幕 第六幕 晴 阴 雨 霾 雪 入门 试炼 问道 宗门变 天劫 飞升
世界观 时代 地域 社会结构 穿衣风格 规则 势力 故事开端 一句话 此地发生过什么 在场人物
还没有书 把你的 txt 放进 输入 目录 或者点下面的按钮导入 没有符合当前条件的书 清除筛选
这本书的关系提取结果为空 可能是人物出场太分散 页面数据没拿到 换一本试试
关闭 展开 收起 更多 全部 筛选 搜索 清空 确认 取消 保存 恢复默认 重新生成 刷新
""".strip()


def read(path):
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""


def cjk(text):
    return [c for c in text if "\u4e00" <= c <= "\u9fff"]


def collect_chars():
    out_dir = os.path.join(ROOT, "输出")
    counter = Counter()
    if os.path.isdir(out_dir):
        for name in os.listdir(out_dir):
            md = os.path.join(out_dir, name, f"{name}_解说.md")
            counter.update(cjk(read(md)))
    chars = {c for c, _ in counter.most_common(3500)}
    chars |= set(cjk(UI_TEXT))
    if os.path.isdir(out_dir):
        for name in os.listdir(out_dir):
            chars |= set(cjk(read(os.path.join(out_dir, name, "人物关系-多幕.json"))))
    world_root = os.path.join(ROOT, "前端展示", "assets", "world")
    if os.path.isdir(world_root):
        for name in os.listdir(world_root):
            chars |= set(cjk(read(os.path.join(world_root, name, "world.json"))))
    chars |= set(cjk(read(os.path.join(ROOT, "配置", "taxonomy.json"))))
    chars |= set(chr(i) for i in range(0x20, 0x7F))
    chars |= set("，。、；：？！“”‘’（）《》【】—…·「」『』〈〉～％＋－×÷→←↑↓")
    return chars


def main(argv=None):
    ap = argparse.ArgumentParser(description="思源宋体子集化")
    ap.add_argument("--font-dir", default=os.environ.get("NOTO_SERIF_DIR", ""),
                    help="放着 NotoSerifSC-Regular.otf / NotoSerifSC-Bold.otf 的目录")
    a = ap.parse_args(argv)
    if not a.font_dir or not os.path.isdir(a.font_dir):
        print("缺 --font-dir（源字体不进仓库，见本文件头注释）", file=sys.stderr)
        return 2

    chars = collect_chars()
    text = "".join(sorted(chars))
    print("子集字数：", len(chars))
    os.makedirs(OUT, exist_ok=True)

    for weight, src in (("regular", "NotoSerifSC-Regular.otf"),
                        ("bold", "NotoSerifSC-Bold.otf")):
        path = os.path.join(a.font_dir, src)
        if not os.path.isfile(path):
            print(f"缺 {path}", file=sys.stderr)
            return 2
        opts = subset.Options()
        opts.flavor = "woff2"
        opts.layout_features = ["*"]
        opts.name_IDs = ["*"]
        opts.notdef_outline = True
        font = subset.load_font(path, opts)
        sub = subset.Subsetter(opts)
        sub.populate(text=text)
        sub.subset(font)
        dst = os.path.join(OUT, f"NotoSerifSC-subset-{weight}.woff2")
        subset.save_font(font, dst, opts)
        print(f"{dst}  {os.path.getsize(dst) / 1024:.0f} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
