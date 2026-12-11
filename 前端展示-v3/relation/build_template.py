# -*- coding: utf-8 -*-
"""一次性构建脚本：从生产模板基线生成 v3 关系页模板。

生成后 template.html 就是 v3 的源文件，后续直接编辑它，不再跑这个脚本。
改造内容：视觉壳换成 v3 令牌与组件、四层信息架构、防剧透阈值、分幕回放时间轴、
脏数据兜底（不再复读「暂无本幕记录」）、无障碍与窄屏降级。
"""
import io
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.join(HERE, "template.base.html")
OUT = os.path.join(HERE, "template.html")

html = io.open(BASE, encoding="utf-8").read()

# ---------------------------------------------------------------- 样式段
STYLE = """<style>
/*__FONT_FACES__*/
/*__TOKENS__*/
/*__COMPONENTS__*/

  /* ================= 页面布局（关系页专用） ================= */
  body {
    background: var(--lamp-glow), var(--mist-glow), var(--bg-root);
    background-attachment: fixed;
  }
  .v3-shell {
    max-width: var(--w-wide); margin: 0 auto;
    padding: var(--sp-6) var(--sp-5) var(--sp-12);
    display: flex; flex-direction: column; gap: var(--sp-4);
  }

  /* 顶部 HUD */
  .hud {
    display: flex; flex-wrap: wrap; align-items: flex-end;
    justify-content: space-between; gap: var(--sp-4);
  }
  .hud-brand { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
  .overline {
    font-size: var(--fs-micro); letter-spacing: var(--ls-ultra);
    text-transform: uppercase; color: var(--gold);
  }
  .hud-title {
    font-family: var(--font-content); font-size: var(--fs-h1); font-weight: 700;
    letter-spacing: var(--ls-wide); line-height: var(--lh-h1);
  }
  .hud-sub { font-size: var(--fs-sm); color: var(--text-sub); }
  .hud-tools { display: flex; flex-wrap: wrap; align-items: center; gap: var(--sp-2); }
  .hud-stages { display: flex; flex-wrap: wrap; align-items: center; gap: var(--sp-3); }

  /* 画布 + 档案 */
  .work {
    display: grid; grid-template-columns: minmax(0, 1fr) var(--dossier-w);
    gap: var(--sp-4); align-items: start;
  }
  .stage-col { display: flex; flex-direction: column; min-width: 0; gap: var(--sp-3); }
  .canvas-card {
    position: relative; padding: var(--sp-2);
    background: var(--canvas-bg); overflow: hidden;
  }
  .canvas-card::before {
    content: ""; position: absolute; inset: 0; pointer-events: none;
    background:
      linear-gradient(color-mix(in srgb, var(--gold) 4%, transparent) 1px, transparent 1px)
        0 0 / 100% 60px,
      linear-gradient(90deg, color-mix(in srgb, var(--gold) 4%, transparent) 1px, transparent 1px)
        0 0 / 60px 100%,
      var(--canvas-vignette);
  }
  .stage-svg {
    position: relative; display: block; width: 100%; height: auto;
    user-select: none; cursor: grab;
  }
  .dossier {
    position: sticky; top: var(--sp-3);
    max-height: calc(100vh - var(--sp-6)); overflow-y: auto; overflow-x: hidden;
  }

  @media (max-width: 1080px) {
    .work { grid-template-columns: minmax(0, 1fr); }
    .dossier { position: static; max-height: none; }
    .v3-shell { padding-bottom: calc(var(--timeline-h) + var(--sp-8)); }
    .timeline {
      position: fixed; left: var(--sp-3); right: var(--sp-3); bottom: var(--sp-3);
      z-index: var(--z-bar);
    }
  }
</style>"""

html, n = re.subn(r"<style>.*?</style>", lambda m: STYLE, html, count=1, flags=re.S)
assert n == 1, "style 段替换失败"

html = html.replace(
    "<title>__TITLE__ · 人物全景与主角晋升图</title>",
    "<title>__TITLE__ · 人物关系图谱</title>", 1)

# ---------------------------------------------------------------- DOM 段
DOM = """<body>
<div class="v3-shell">
  <header class="hud">
    <div class="hud-brand">
      <p class="overline">Character Codex · 人物关系图谱</p>
      <h1 class="hud-title" id="ui-book-title">人物关系图谱</h1>
      <p class="hud-sub" id="ui-summary"></p>
    </div>
    <div class="hud-tools">
      <span class="search-wrap">
        <input type="search" id="in-search" class="search-input" placeholder="搜姓名 / 短名 / 外号" autocomplete="off">
        <div class="search-menu" id="search-menu" hidden></div>
      </span>
      <div class="seg-group" role="group" aria-label="视图模式切换">
        <button type="button" class="seg-btn is-active" data-mode="cluster">阵营聚落</button>
        <button type="button" class="seg-btn" data-mode="tier">层级泳道</button>
        <button type="button" class="seg-btn" data-mode="radial">圆环弦图</button>
        <button type="button" class="seg-btn" data-mode="journey" id="btn-mode-journey">主角晋升路</button>
      </div>
      <div class="menu-wrap">
        <button type="button" class="chip-btn" id="btn-more" aria-expanded="false" aria-controls="more-panel">筛选</button>
        <div class="menu-panel" id="more-panel" hidden>
          <span id="graph-tools" style="display:flex;flex-direction:column;gap:6px">
            <button type="button" id="btn-core" class="chip-btn">仅看核心圈</button>
            <button type="button" id="btn-active-only" class="chip-btn">仅本幕在场</button>
            <button type="button" id="btn-labels" class="chip-btn is-active">标签：关键</button>
            <button type="button" id="btn-reset" class="chip-btn" style="display:none">返回全览</button>
          </span>
          <span id="journey-tools" style="display:none;flex-direction:column;gap:6px">
            <button type="button" id="btn-j-prev" class="chip-btn">上一站</button>
            <button type="button" id="btn-j-next" class="chip-btn">下一站</button>
          </span>
        </div>
      </div>
    </div>
  </header>

  <div class="hud-stages">
    <div class="seg-group" id="stage-tabs" role="group" aria-label="剧情阶段切换"></div>
    <p class="notice" id="ui-notice" role="status" hidden>__NOTICE__</p>
  </div>

  <main class="work">
    <section class="stage-col">
      <div class="canvas-card card">
        <svg id="graph-svg" class="stage-svg" viewBox="0 0 1200 720" role="img" aria-label="人物关系图画布"></svg>
      </div>
      <div class="isolated-strip" id="isolated-strip" hidden>
        <span class="isolated-title">本幕没有可显示关系的人物：</span>
        <span class="isolated-list" id="isolated-list"></span>
      </div>
      <div class="legend" id="bar-graph-legend">
        <div class="leg-group" id="faction-legend"></div>
        <div class="leg-group">
          <span><span class="swatch-dot" style="background:var(--gold)"></span>在场</span>
          <span><span class="swatch-ring"></span>已退场</span>
          <span><span class="swatch-ring is-dashed"></span>未登场</span>
          <span data-kind="clan"><span class="swatch-line" style="background:var(--rel-clan)"></span>亲缘宗族</span>
          <span data-kind="ally"><span class="swatch-line" style="background:var(--rel-ally)"></span>同盟师友</span>
          <span data-kind="love"><span class="swatch-line" style="background:var(--rel-love)"></span>婚恋</span>
          <span data-kind="rival"><span class="swatch-line" style="background:var(--rel-rival)"></span>敌对反目</span>
        </div>
      </div>
      <div class="legend" id="bar-journey-legend" style="display:none">
        <div class="leg-group">
          <span>纵轴是主角的职位与地位起伏，凹陷处是贬职、背锅或蛰伏</span>
          <span>点站点切站，点两侧人物回到关系图看他的全书关系</span>
        </div>
      </div>
    </section>

    <aside class="dossier card" aria-live="polite">
      <div class="dossier-head">
        <div class="dossier-portrait" id="det-portrait" hidden></div>
        <div class="dossier-id">
          <span class="dossier-name" id="det-name">全览</span>
          <span class="dossier-meta" id="det-meta"></span>
        </div>
      </div>
      <div class="dossier-bio" id="det-bio" hidden></div>
      <div class="dossier-evidence" id="det-evidence" hidden></div>
      <div class="rel-tags" id="det-rels"></div>
    </aside>
  </main>

  <footer class="timeline" aria-label="分幕回放">
    <button type="button" class="tl-btn is-primary" id="tl-play" aria-label="播放分幕回放">&#9654;</button>
    <button type="button" class="tl-btn" id="tl-prev" aria-label="上一幕">&#8249;</button>
    <button type="button" class="tl-btn" id="tl-next" aria-label="下一幕">&#8250;</button>
    <input type="range" class="tl-range" id="tl-range" min="-1" max="5" value="-1" aria-label="选择幕">
    <span class="tl-status" id="tl-status">全书总览</span>
  </footer>
</div>

<script id="panorama-data" type="application/json">"""

html, n = re.subn(r"<body>.*?<script id=\"panorama-data\" type=\"application/json\">",
                  lambda m: DOM, html, count=1, flags=re.S)
assert n == 1, "DOM 段替换失败"


# ---------------------------------------------------------------- JS 补丁
def patch(old, new, label):
    global html
    count = html.count(old)
    assert count == 1, "[%s] 期望 1 处，实际 %d 处" % (label, count)
    html = html.replace(old, new, 1)


# 工具函数
patch(
    '  function mk(tag, attrs) {',
    '''  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function mk(tag, attrs) {''',
    "escapeHtml",
)

# 书名与副标题：不再把工程口径写进标题
patch(
    '''  document.getElementById("ui-book-title").textContent = (DATA.book_title || "人物") + " · 人物关系与主角晋升全景图";
  document.title = (DATA.book_title || "人物") + " · 人物全景与主角晋升图";''',
    '''  document.getElementById("ui-book-title").textContent = DATA.book_title || "人物关系图谱";
  document.title = (DATA.book_title || "人物关系图谱") + " · 人物关系图谱";
  document.getElementById("ui-summary").textContent =
    NODES.length + " 位人物 · " + STAGES.length + " 幕 · " + LINKS.length + " 条关系";''',
    "书名与副标题",
)

# 防剧透阈值：?read=N 表示读到第 N 幕（0 起），默认全展开
patch(
    "  var currentStage = -1;   // -1 = 全书总览：所有幕出现过的关系并集",
    '''  var currentStage = -1;   // -1 = 全书总览：所有幕出现过的关系并集
  // 防剧透：?read=N 表示读到第 N 幕（0 起）。未读幕不画关系、不暴露退场。
  var spoilerLimit = (function () {
    var m = /[?&]read=(-?\\d+)/.exec(location.search || "");
    if (!m) return STAGES.length - 1;
    return Math.max(-1, Math.min(STAGES.length - 1, parseInt(m[1], 10)));
  })();''',
    "spoilerLimit",
)

# phaseAt 受防剧透限制
patch(
    '''  function phaseAt(link) {
    if (currentStage >= 0) return (link.phases || [])[currentStage] || null;
    var arr = link.phases || [], ph = null;
    for (var i = 0; i < arr.length; i++) {
      if (arr[i] && arr[i].kind && arr[i].kind !== "none") ph = arr[i];
    }
    return ph;
  }''',
    '''  function phaseAt(link) {
    var arr = link.phases || [];
    if (currentStage >= 0) {
      if (currentStage > spoilerLimit) return null;   // 未读幕：不画关系
      return arr[currentStage] || null;
    }
    var ph = null;
    for (var i = 0; i < arr.length && i <= spoilerLimit; i++) {
      if (arr[i] && arr[i].kind && arr[i].kind !== "none") ph = arr[i];
    }
    return ph;
  }''',
    "phaseAt",
)

# 幕按钮：未读幕加标记
patch(
    '    btn.className = "seg-btn" + (idx === currentStage ? " is-active" : "");',
    '''    btn.className = "seg-btn" + (idx === currentStage ? " is-active" : "")
      + (idx > spoilerLimit ? " is-locked" : "");
    if (idx > spoilerLimit) btn.title = "还没读到这一幕，关系已折叠";''',
    "幕按钮锁标",
)

# 未读幕不暴露退场
patch(
    '''      } else {
        state = currentStage < n.start ? "unborn"
          : (currentStage >= n.dead_at ? "dead" : "alive");
      }''',
    '''      } else if (currentStage > spoilerLimit) {
        state = "alive";                                  // 未读幕：不暴露退场
      } else {
        state = currentStage < n.start ? "unborn"
          : (currentStage >= n.dead_at ? "dead" : "alive");
      }''',
    "节点状态",
)

# render 末尾同步时间轴
patch(
    '''    renderIsolated(isolated);
    updateDetail(drawn, stageLinks, byId, isolated);
  }''',
    '''    renderIsolated(isolated);
    updateDetail(drawn, stageLinks, byId, isolated);
    syncTimeline();
  }''',
    "render 末尾",
)

# 晋升路：空摘要不占位，隐藏立绘位
patch(
    '    detBio.textContent = step.plot_summary || "";',
    '''    detBio.textContent = step.plot_summary || "";
    detBio.hidden = !step.plot_summary;
    detEvidence.hidden = true;
    document.getElementById("det-portrait").hidden = true;''',
    "晋升路档案",
)

# 全览模式：不再把「画布 N 人 / 反转 N 处」这类工程口径摆在最前面
patch(
    '''      detName.textContent = stageLabel + "（画布 " + nodes.length + " 人"
        + (isoN ? " · 未连线 " + isoN + " 人" : "")
        + " · 关系 " + stageLinks.length + " 条 · 反转 " + flips + " 处）";
      detMeta.textContent = "分层参照：" + TIERS.join(" / ");
      detBio.textContent = currentStage < 0
        ? "全书总览：关系取每条线最后一次有效阶段；点角色看完整姓名、外号与各幕处境。"
        : "画布只画短标签；点任意角色看完整姓名、外号与该幕处境。切幕不重排坐标。";''',
    '''      detName.textContent = stageLabel;
      detMeta.textContent = nodes.length + " 人在场 · 关系 " + stageLinks.length + " 条"
        + (flips ? " · 反转 " + flips + " 处" : "")
        + (isoN ? " · 未连线 " + isoN + " 人" : "");
      detBio.textContent = currentStage < 0
        ? "点任意人物，看他的身份、各幕处境与关系。"
        : "点任意人物，看他在这一幕的处境与关系。";
      detBio.hidden = false;
      document.getElementById("det-portrait").hidden = true;''',
    "全览档案",
)

# 选中人物：姓名不再拼「· 全书」，空小传直接不显示
patch(
    '''    detName.textContent = node.id + note + " · " + stageLabel;
    detMeta.textContent = [node.faction, TIERS[node.tier] || "", node.role].filter(Boolean).join(" · ");''',
    '''    detName.textContent = node.id + note;
    detMeta.textContent = [stageLabel, node.faction, TIERS[node.tier] || "", node.role]
      .filter(Boolean).join(" · ");
    var portrait = document.getElementById("det-portrait");
    portrait.textContent = node.id.charAt(0);
    portrait.hidden = false;''',
    "选中档案头",
)

patch(
    '''    detBio.textContent = bio || (currentStage < 0 ? "暂无记录" : "暂无本幕记录");
    detEvidence.textContent = "";
    detEvidence.style.display = "none";''',
    '''    if (currentStage > spoilerLimit) {
      detBio.textContent = "这一幕还没读到，人物关系已折叠。";
      detBio.hidden = false;
    } else if (bio) {
      detBio.textContent = bio;
      detBio.hidden = false;
    } else {
      detBio.textContent = "";
      detBio.hidden = true;
    }
    detEvidence.textContent = "";
    detEvidence.hidden = true;''',
    "小传兜底",
)

patch(
    '''    if (evidence.length) {
      detEvidence.textContent = "原文依据：" + evidence.slice(0, 3).join("；");
      detEvidence.style.display = "block";
    } else {
      detEvidence.textContent = "";
      detEvidence.style.display = "none";
    }''',
    '''    if (evidence.length) {
      detEvidence.textContent = "原文依据：" + evidence.slice(0, 3).join("；");
      detEvidence.hidden = false;
    } else {
      detEvidence.textContent = "";
      detEvidence.hidden = true;
    }''',
    "依据显示",
)

# 末尾：时间轴 + 更多菜单
patch(
    '''  render();
})();''',
    '''  // ---------- 分幕回放时间轴 ----------
  var tlPlay = document.getElementById("tl-play");
  var tlPrev = document.getElementById("tl-prev");
  var tlNext = document.getElementById("tl-next");
  var tlRange = document.getElementById("tl-range");
  var tlStatus = document.getElementById("tl-status");
  var playTimer = null;

  function syncTimeline() {
    if (!tlRange) return;
    tlRange.max = String(STAGES.length - 1);
    tlRange.value = String(currentStage);
    var alive = NODES.filter(function (n) {
      if (currentStage < 0) return n.dead_at >= STAGES.length;
      if (currentStage > spoilerLimit) return true;
      return currentStage >= n.start && currentStage < n.dead_at;
    }).length;
    var rels = LINKS.filter(function (l) {
      var ph = phaseAt(l);
      return ph && ph.kind !== "none";
    }).length;
    var head = currentStage < 0
      ? "全书总览"
      : "第 " + (currentStage + 1) + " 幕 · " + STAGES[currentStage];
    tlStatus.innerHTML = "<strong>" + escapeHtml(head) + "</strong> · "
      + alive + " 人在场 · " + rels + " 条关系";
    tlPrev.disabled = currentStage <= -1;
    tlNext.disabled = currentStage >= STAGES.length - 1;
  }

  function stopPlay() {
    if (playTimer) { clearInterval(playTimer); playTimer = null; }
    tlPlay.innerHTML = "&#9654;";
    tlPlay.setAttribute("aria-label", "播放分幕回放");
  }

  function gotoStage(idx) {
    if (currentMode === "journey") setMode("cluster");
    currentStage = idx;
    syncStageTabs();
    render();
  }

  function startPlay() {
    stopPlay();
    tlPlay.innerHTML = "&#10074;&#10074;";
    tlPlay.setAttribute("aria-label", "暂停分幕回放");
    if (currentStage >= STAGES.length - 1) gotoStage(-1);
    var limit = Math.min(STAGES.length - 1, spoilerLimit);
    playTimer = setInterval(function () {
      if (currentStage >= limit) { stopPlay(); return; }
      gotoStage(currentStage + 1);
    }, 2600);
  }

  tlPlay.addEventListener("click", function () {
    if (playTimer) stopPlay(); else startPlay();
  });
  tlPrev.addEventListener("click", function () {
    stopPlay();
    if (currentStage > -1) gotoStage(currentStage - 1);
  });
  tlNext.addEventListener("click", function () {
    stopPlay();
    if (currentStage < STAGES.length - 1) gotoStage(currentStage + 1);
  });
  tlRange.addEventListener("input", function () {
    stopPlay();
    gotoStage(Number(tlRange.value));
  });

  // ---------- 更多菜单 ----------
  var btnMore = document.getElementById("btn-more");
  var morePanel = document.getElementById("more-panel");

  function closeMore() {
    morePanel.hidden = true;
    btnMore.setAttribute("aria-expanded", "false");
    btnMore.classList.remove("is-active");
  }

  btnMore.addEventListener("click", function () {
    var open = morePanel.hidden;
    if (open) {
      morePanel.hidden = false;
      btnMore.setAttribute("aria-expanded", "true");
      btnMore.classList.add("is-active");
    } else {
      closeMore();
    }
  });
  document.addEventListener("click", function (ev) {
    if (!morePanel.hidden && !ev.target.closest(".menu-wrap")) closeMore();
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && !morePanel.hidden) closeMore();
  });

  render();
})();''',
    "时间轴与菜单",
)

io.open(OUT, "w", encoding="utf-8").write(html)
print("written:", OUT, len(html))
