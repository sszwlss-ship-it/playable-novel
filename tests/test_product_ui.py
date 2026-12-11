"""Execute the real shelf script: preview, missing-source actions and unclassified filtering."""
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


FRONT = Path(__file__).resolve().parents[1] / "前端展示"


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class ProductUiTests(unittest.TestCase):
    def test_process_hero_honors_book_and_keeps_whole_book_progress(self):
        script = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const html = fs.readFileSync(process.argv[1], 'utf8');
const source = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)][0][1];
const nodes = new Map();
const node = id => {
  if (!nodes.has(id)) nodes.set(id, {style:{}, dataset:{}});
  return nodes.get(id);
};
const location = {href:'http://localhost/process.html?book=spring', search:'?book=spring'};
const ctx = {URL, URLSearchParams, location, console, document:{addEventListener(){}, getElementById:node, querySelector(){return null;}}};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(source, ctx);
vm.runInContext(`
  var spring = {id:'spring', title:'潮汐观测记', hasSource:true, counts:{done:36,total:37}, stages:[{id:'recap',counts:{ok:36,total:37}}]};
  var other = {id:'other', title:'醒世姻缘传', hasSource:true, counts:{done:1,total:40}, stages:[{id:'recap',counts:{ok:1,total:40}}]};
  processData = {books:[other, spring], queue:[], failedChunks:[{book:'other',chunk:2}]};
  renderHero(null);
`, ctx);
assert.equal(node('forgeBookTitle').textContent, '潮汐观测记');
assert.equal(node('forgeAdviceBtn').dataset.book, 'spring');
vm.runInContext(`
  renderHero({book:'spring', action:'recap', chunk_total:37, chunk_done:0, chunk_no:17,
              chunk_completed:Array.from({length:37},(_,i)=>i+1).filter(n=>n!==17)});
`, ctx);
assert.equal(node('liveHeroPct').textContent, '97%');
assert.match(node('liveTokenReadout').textContent,/36\/37/);
assert.match(node('chunkTicks').innerHTML,/is-active" title="第17片"/);
vm.runInContext(`
  spring.counts.done = 37;
  renderHero({book:'other', action:'graph'});
  renderServiceBar({phase:'starting', alive:true, modelDisplay:'待加载模型'});
`, ctx);
assert.equal(node('forgeBookTitle').textContent, '潮汐观测记');
assert.equal(node('forgeAdviceBtn').hidden, true);
assert.equal(node('serviceStateLabel').textContent, '启动中');
assert.equal(node('svcModel').textContent, '—');
"""
        result = subprocess.run([shutil.which("node"), "-e", script, str(FRONT / "process.html")],
                                capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_shelf_real_script_hides_missing_source_read_actions_and_counts_all_units(self):
        script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const path = require('node:path');
const html = fs.readFileSync(process.argv[1], 'utf8');
const source = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/g)].find(m => !/\bsrc=/.test(m[1]) && m[2].includes('const books ='))[2];
const ctx = {structuredClone, URL, URLSearchParams, console, location:{href:'http://localhost/index.html'},
  document:{addEventListener(){}, querySelectorAll(){return [];}}, addEventListener(){}};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(path.dirname(process.argv[1]),'assets/reading-position.js'),'utf8'),ctx);
vm.runInContext(source, ctx);
vm.runInContext(`
  for (const unit of '章节回卷集') {
    const result = previewChapters('第一'+unit+' 标题\\n正文\\n第2'+unit+' 标题');
    if (result.count !== 2 || result.unit !== unit) throw Error('heading unit: '+unit);
  }
  if (previewChapters('第一卷第1节 开篇\\n正文\\n第二卷第1节 结尾').unit !== '节') throw Error('nested headings');
  if (formatCompactBadge({chapters:100,chapterUnit:'回'}) !== '100 回') throw Error('display heading unit');
  state.readingProgress = {missing:{lastChunk:2}};
  const missing = {id:'missing',title:'测试书',tags:['未分类'],hasSource:false,stages:[{id:'raw',state:'pending'}]};
  state.readingProgress.valid = {lastChunk:17,originalChapter:2,mode:'source'};
  if (!buildBookCardHtml({...missing,id:'valid',hasSource:true}).includes('原文 · 目录第 2 项')) throw Error('shelf must use the source bookmark');
  state.readingProgress.valid.mode = 'recap';
  if (!buildBookCardHtml({...missing,id:'valid',hasSource:true}).includes('解说 · 第 17 片')) throw Error('shelf must use the recap bookmark');
  const card = buildBookCardHtml(missing);
  if (!card.includes('原文缺失')) throw Error('missing source must be visible without hovering');
  if (card.includes('data-action="read"') || card.includes('tab=reader')) throw Error('missing source cannot offer reading/resume');
  if (!buildBookCardHtml({...missing,hasSource:true}).includes('data-action="read"')) throw Error('available source must offer reading');
  state.books = [missing,{id:'tagged',title:'已打标',tags:['古典名著']}];
  state.selectedTags = new Set(['未分类']);
  if (getFilteredAndSortedBooks().map(b=>b.id).join() !== 'missing') throw Error('unclassified filter loses books');
`, ctx);
console.log('preview, source degradation, and unclassified filter OK');
"""
        result = subprocess.run([shutil.which("node"), "-e", script, str(FRONT / "index.html")],
                                capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_task_badge_counts_visible_history_and_queue_once(self):
        script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const html = fs.readFileSync(process.argv[1], 'utf8');
const source = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/g)].find(m => m[2].includes('const books ='))[2];
const list = {dataset:{}};
const badge = {};
const current = {id:'running',book:'甲',state:'running'};
const recent = Array.from({length:14}, (_, i) => ({id:'t'+i, book:'历史'+i, state:'done'}));
const processData = {current:null, queue:[], recent};
const ctx = {
  structuredClone, URL, URLSearchParams, location:{href:'http://localhost/index.html'},
  document:{addEventListener(){}, getElementById(id){return id === 'taskBadge' ? badge : list;}},
  addEventListener(){},
  UI:{escapeHtml:String},
  API:{get:async path => ({ok:true, data:path === '/api/process' ? processData : {llamaAlive:true}})}
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(source, ctx);
(async () => {
  await vm.runInContext('renderPipelineTasks()', ctx);
  assert.equal(badge.textContent, '14');
  assert.match(list.innerHTML, /历史13/);
  processData.current = current;
  processData.queue = [current, {id:'waiting', book:'乙', state:'queued'}];
  processData.recent = [...recent, recent[0]];
  await vm.runInContext('renderPipelineTasks()', ctx);
  assert.equal(badge.textContent, '16');
  assert.equal((list.innerHTML.match(/历史0/g) || []).length, 1);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
        result = subprocess.run([shutil.which("node"), "-e", script, str(FRONT / "index.html")],
                                capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_page_inline_scripts_and_shared_mode_script_are_valid_javascript(self):
        with tempfile.TemporaryDirectory() as td:
            for page in ("index.html", "reader.html", "process.html", "settings.html", "world.html", "immersive/index.html"):
                html = (FRONT / page).read_text(encoding="utf-8")
                for index, (attrs, source) in enumerate(re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.S)):
                    if not source.strip() or "application/json" in attrs or "importmap" in attrs:
                        continue
                    with self.subTest(page=page, script=index):
                        path = Path(td) / (str(index) + ".mjs")
                        path.write_text(source, encoding="utf-8")
                        result = subprocess.run([shutil.which("node"), "--check", str(path)],
                                                capture_output=True, text=True, encoding="utf-8", timeout=10)
                        self.assertEqual(result.returncode, 0, result.stderr)
            for relative in ("assets/view-mode.js", "immersive/js/fusion-app.js"):
                result = subprocess.run([shutil.which("node"), "--check", str(FRONT / relative)],
                                        capture_output=True, text=True, encoding="utf-8", timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
