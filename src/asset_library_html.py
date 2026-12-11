# -*- coding: utf-8 -*-
"""生图资产库（内部页）：只给加工/调试用，不挂导航，不影响展示页。

页面只做三件事：
  1. 把一本书的全部生图版本按时间倒序列出来（成品与中间稿都在）；
  2. 标出哪张是当前图；
  3. 允许把任意历史版本重新设为当前图。
"""
from __future__ import annotations

import html
import json

TARGET_LABELS = {
    "theme": "封面／世界空镜", "act1": "第一幕背景", "act2": "第二幕背景",
    "act3": "第三幕背景", "portrait": "人物定妆照", "layer_far": "远景层",
    "layer_mid": "中景层", "layer_near": "近景层", "world_portrait": "世界肖像",
    "place": "地点",
}


def _label(target):
    return TARGET_LABELS.get(target) or target or "未标注"


def _card(row):
    subject = f" · {html.escape(row['subject'])}" if row.get("subject") else ""
    badge = '<span class="badge on">当前</span>' if row.get("current") else '<span class="badge">历史</span>'
    prompt = html.escape(row.get("prompt") or "（没有记录提示词）")
    size = f"{row.get('width') or '?'}×{row.get('height') or '?'}"
    return f"""
    <figure class="card">
      <a class="shot" href="{html.escape(row['url'])}" target="_blank" rel="noopener">
        <img src="{html.escape(row['url'])}" loading="lazy" alt="{html.escape(row['assetId'])}">
      </a>
      <figcaption>
        <div class="tit">{badge}{html.escape(_label(row.get('target')))}{subject}</div>
        <div class="meta">{size} · {html.escape(row.get('style') or '')} · {html.escape(row.get('generatedAt') or '')}</div>
        <details><summary>提示词</summary><pre>{prompt}</pre></details>
        <button type="button" data-asset="{html.escape(row['assetId'])}"{" disabled" if row.get("current") else ""}>
          {"已是当前图" if row.get("current") else "设为当前图"}
        </button>
      </figcaption>
    </figure>"""


def build_page(book, rows):
    cards = "".join(_card(row) for row in rows)
    empty = '<p class="empty">这本书还没有生图资产。先在加工中心生成图片。</p>' if not rows else ""
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(book)} · 生图资产库</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ margin:0; background:#0c0f16; color:#e8e3d8; font:14px/1.6 "Noto Serif SC",system-ui,sans-serif; }}
  header {{ padding:18px 22px; border-bottom:1px solid #232a3a; display:flex; align-items:center; gap:14px; flex-wrap:wrap; }}
  header h1 {{ margin:0; font-size:18px; font-weight:600; }}
  header .hint {{ color:#8b93a7; font-size:12px; }}
  main {{ padding:20px 22px 60px; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(210px,1fr)); gap:16px; }}
  .card {{ margin:0; background:#141926; border:1px solid #232a3a; border-radius:12px; overflow:hidden; }}
  .shot {{ display:block; aspect-ratio:4/3; background:#0a0d14; }}
  .shot img {{ width:100%; height:100%; object-fit:contain; }}
  figcaption {{ padding:10px 12px 12px; display:grid; gap:6px; }}
  .tit {{ font-weight:600; font-size:13px; display:flex; align-items:center; gap:6px; }}
  .badge {{ font-size:11px; padding:1px 7px; border-radius:99px; background:#2a3142; color:#9aa4bb; }}
  .badge.on {{ background:#1f4d36; color:#7ee2a8; }}
  .meta {{ color:#7f879b; font-size:11px; word-break:break-all; }}
  details summary {{ cursor:pointer; color:#9aa4bb; font-size:12px; }}
  pre {{ white-space:pre-wrap; word-break:break-word; background:#0a0d14; padding:8px; border-radius:8px; font-size:11px; color:#c7cdda; max-height:220px; overflow:auto; }}
  button {{ font:inherit; font-size:12px; padding:5px 10px; border-radius:8px; border:1px solid #3a445c; background:#1d2434; color:#e8e3d8; cursor:pointer; }}
  button:disabled {{ opacity:.45; cursor:default; }}
  .empty {{ color:#7f879b; padding:40px 0; text-align:center; }}
</style></head>
<body>
<header>
  <h1>《{html.escape(book)}》生图资产库</h1>
  <span class="hint">内部页 · 成品与中间稿都在这里，不参与前台展示</span>
</header>
<main>
  {empty}
  <div class="grid">{cards}</div>
</main>
<script>
document.querySelectorAll('button[data-asset]').forEach(function (button) {{
  button.addEventListener('click', async function () {{
    button.disabled = true;
    try {{
      const response = await fetch('/api/art/current', {{
        method: 'POST', headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{book: {json.dumps(book, ensure_ascii=False)}, assetId: button.dataset.asset}})
      }});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error?.title || '切换失败');
      location.reload();
    }} catch (error) {{
      button.disabled = false;
      alert(error.message || '切换失败');
    }}
  }});
}});
</script>
</body></html>"""
