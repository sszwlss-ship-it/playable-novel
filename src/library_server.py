"""图书网页的本地服务：只做路由、静态文件、状态读写，不放业务算法。

为什么单独一个文件：
    开发文档 §1.1 的 L4 层。三条铁律——前端不碰 `输出/`、这里不复制生成逻辑、
    用户状态只由 user_state 写。所以本文件里允许出现的只有：读文件、调 task_runner、
    抛错误体。任何"算进度""拼路径"的活都不该写在这。

跑法：
    python src/library_server.py            # 默认 127.0.0.1:8766（8765 常被 Clash 占用）
    python src/library_server.py --port 8767

已实现的接口（其余见 `文档/数据契约-v1.md`，尚未实现的返回 501 + not_implemented）：
    GET  /api/health          服务与模型概况（?full=1 返回自检项）
    GET  /api/models          模型档案与本机文件状态
    GET  /api/books           书架数据（现算 library_catalog，落盘快照）
    GET  /api/pending         输入/ 里还没上架的 txt（本地书库"一键入库"用）
    GET  /api/process         加工进度（直接转发 task_runner.status()）
    GET  /api/service         推理服务状态（phase/alive/模型/配置/日志尾）
    GET  /api/log?lines=200   运行日志尾部
    GET  /api/state           用户状态（阅读进度/标签/偏好）
    PUT  /api/state           写回部分用户状态
    GET  /api/chapters?book=  阅读器片目录（plan 为准，标记剥离）
    GET  /api/source?book=&chunk=  原文取片（1 基行号）
    GET  /api/art?book=       可用生图档位与人物
    GET  /api/art/image?book=&target=&character=  已生成图片
    GET  /api/particles       开屏粒子素材清单（封面目录里现成的图）
    GET  /api/config          设置页数据（taxonomy/ui/pipeline/art/stages/readonly）
    PUT  /api/config          {section, data} 校验后原子写
    POST /api/config/reset    {section} 恢复默认；taxonomy 只清打标缓存
    GET  /api/export?book=    整本 Markdown 下载
    GET  /graphs/<book>       关系图静态文件（从 输出/ 读）
    POST /api/upload?name=    上传 txt 写进 输入/（重名 409）
    POST /api/run             {book, action, only?, chunks?}  action=recap/graph/dossier/tag/art
    POST /api/cancel          {task_id} 取消排队或运行任务
    GET  /api/world?book=     真实书籍世界页数据
    POST /api/retry           {book, chunk}
    POST /api/graph           {book} 重建关系图（等价于 run action=graph）
    POST /api/service/start   {model?} 拉起 llama-server（非阻塞，状态靠 GET /api/service）
    POST /api/service/stop
    PUT  /api/service/config  {model, mtp, metrics, extra_args}
    POST /api/model           {model} 切换模型（写 当前模型.txt）
    POST /api/shutdown        {confirm: true}
静态：`前端展示/` 下的文件，路径做了一次越界检查；_deprecated/ 拒绝访问。
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import threading
import tempfile
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import config
import app_version
import doctor
import art_assets
import asset_library_html
import book_edit
try:
    import art_pipeline
except ModuleNotFoundError as exc:
    if exc.name not in {"PIL", "PIL.Image"}:
        raise
    art_pipeline = None
import art_api
import library_catalog
import model_service
import model_catalog
import reader_data
import relation_v3_html
import site_config
import task_runner
import user_state
import v3_views
import world_data
import immersive_data
import novel_reader
from relationship_kind import classify_links
from user_messages import failure_reason

WEB_ROOT = config.PROJECT_DIR / "前端展示"
GRAPH_ROOT = config.OUT_DIR          # /graphs/<书>/人物全景图-多幕.html
LOG_TAIL_DEFAULT = 200
MAX_UPLOAD_BYTES = 50 * 1024 * 1024      # 单本 txt 上限 50 MB
MIN_UPLOAD_CHARS = 1000                  # 低于这个字数多半不是小说

# 封面是 webp；有些 Python 的 mimetypes 不认，浏览器虽然能嗅探，还是显式给上
mimetypes.add_type("image/webp", ".webp")

# 测试替换点：真跑时就是 library_catalog.build_catalog
CATALOG_BUILDER = library_catalog.build_catalog
_upload_lock = threading.RLock()


class RequestError(ValueError):
    def __init__(self, status, slug, title):
        self.status, self.slug, self.title = status, slug, title


# ---------------------------------------------------------------- 纯函数（可测）

def tail_lines(path: Path, n: int = LOG_TAIL_DEFAULT) -> list:
    """取文件末尾 n 行。文件不存在返回空列表，不抛。"""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    lines = text.splitlines()
    return lines[-n:] if n > 0 else []


def health_checks() -> list[dict]:
    """网页自检和 doctor 共用同一套 12 项检查。"""
    rows = doctor.checks()
    for row in rows:
        row.setdefault("id", row.get("label", ""))
    return rows


def resolve_static(rel_path: str, root: Path = None) -> Path | None:
    """把 URL 路径解析成 `前端展示/` 下的真实文件；越界或不存在返回 None。
    `assets/_deprecated/` 下的归档文件一律拒绝（归档 ≠ 可访问）。"""
    root = Path(root or WEB_ROOT).resolve()
    rel = unquote(rel_path).lstrip("/")
    if not rel:
        rel = "index.html"
    target = (root / rel).resolve()
    if root != target and root not in target.parents:
        return None                      # ../ 之类，一律拒绝
    if "_deprecated" in target.relative_to(root).parts:
        return None
    return target if target.is_file() else None


def error_body(status: int, code: int, slug: str, title: str,
               detail: str = "", user_hint: str = "", retryable: bool = False) -> dict:
    """RFC 7807 + 四个扩展成员，形状见开发文档 §9.4。"""
    return {
        "type": f"https://novel-library.local/errors/{slug}",
        "title": title, "status": status, "detail": detail,
        "instance": "", "code": code, "slug": slug,
        "user_hint": user_hint, "retryable": retryable,
    }


def is_busy(state: dict) -> bool:
    return bool(state.get("current"))


def is_duplicate(state: dict, book: str, action: str) -> bool:
    """同一本书的同一个阶段已经排着或在跑，就别再塞一条。"""
    cur = state.get("current")
    if cur and cur.get("book") == book and (cur.get("action") or "recap") == action:
        return True
    for task in state.get("queue") or []:
        if task.get("book") == book and (task.get("action") or "recap") == action:
            return True
    return False


def prerequisite_missing(book: str, action: str) -> str:
    """这条任务的前置产物齐不齐；齐了返回空串。

    入队就挡住，比让它排到队首再失败好——用户能立刻知道该先点哪一步。
    """
    if action in ("graph", "dossier"):
        md = config.find_md(book)
        if not md or not md.exists():
            return "还没有解说稿，先点「解说」跑一遍。"
    if action == "dossier" and not config.temporal_json_path(book).exists():
        return "还没有人物关系数据，先生成「人物关系」。"
    return ""


def llama_alive(timeout: float = 0.25) -> bool:
    """探一下 llama-server 端口有没有人听。0.25 秒，探不到就当没起来。

    为什么要这个：跑批连不上模型时，run_novel 会抛 ConnectionRefused 然后退出，
    前端只看到"任务消失了"。这个布尔值让页面能直接说"模型服务没起来"。
    """
    import socket
    try:
        with socket.create_connection((config.HOST, config.PORT), timeout=timeout):
            return True
    except OSError:
        return False


def decode_upload(data: bytes):
    """上传的 txt 解码：先看 BOM，再试 UTF-8，最后 GB18030。

    返回 (text, encoding)；认不出来返回 (None, None)。
    网文 txt 大量是 GBK，用 utf-8 硬读会静默丢字。
    """
    text, enc = library_catalog.bookinfo.decode_text(data)
    if text and any("\u4e00" <= ch <= "\u9fff" for ch in text[:4000]):
        return text, enc
    return None, None


# ---------------------------------------------------------------- 请求处理

class Handler(BaseHTTPRequestHandler):
    server_version = f"NovelLibrary/{app_version.VERSION}"
    runner: task_runner.Runner = None      # 由 make_server 注入

    # ---- 基础工具 ----

    def log_message(self, fmt, *args):    # 别把访问日志写进 stderr，太吵
        return

    def _send(self, status: int, payload, ctype="application/json; charset=utf-8"):
        if not isinstance(payload, (bytes, bytearray)):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8") \
                if not isinstance(payload, str) else payload.encode("utf-8")
        else:
            body = payload
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _json(self, status: int, payload):
        self._send(status, payload)

    def _err(self, status: int, code: int, slug: str, title: str, **kw):
        body = error_body(status, code, slug, title, **kw)
        body["instance"] = self.path
        self._json(status, body)

    def _read_json(self) -> dict:
        raw = self._read_raw(limit=1024 * 1024)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise RequestError(400, "invalid_json", "请求体不是有效 JSON") from None
        if not isinstance(data, dict):
            raise RequestError(400, "invalid_json", "请求体必须是 JSON 对象")
        return data

    def _read_raw(self, limit: int = MAX_UPLOAD_BYTES) -> bytes:
        """读原始请求体；超过 limit 抛 ValueError（交给调用方回 413）。"""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise RequestError(400, "invalid_length", "请求长度不合法") from None
        if n < 0:
            raise RequestError(400, "invalid_length", "请求长度不合法")
        if n > limit:
            raise RequestError(413, "file_too_large", "请求体超过大小上限")
        return self.rfile.read(n) if n > 0 else b""

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except RequestError as exc:
            self.close_connection = True
            self._err(exc.status, 2107, exc.slug, exc.title)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _enqueue(self, book, action, **args):
        pipe = site_config.effective_pipeline()
        if not pipe["stages"].get(action, True):
            raise RequestError(409, "stage_disabled", "这个加工阶段已关闭，请在设置页启用。")
        if action == "recap" and (not pipe["stages"].get("raw", True) or not pipe["stages"].get("split", True)):
            raise RequestError(409, "stage_disabled", "原文读取和切章阶段必须启用才能生成解说。")
        try:
            return self.runner.enqueue(book, action, **args)
        except ValueError:
            raise RequestError(409, "duplicate", "这条任务已在队列中，可在加工中心取消。") from None

    # ---- 路由 ----

    def do_GET(self):
        path = urlparse(self.path).path
        query = parse_qs(urlparse(self.path).query)

        if path == "/api/health":
            payload = {
                "alive": True, "port": self.server.server_port,
                "app": app_version.INFO,
                "llamaAlive": llama_alive(),
                "model": config.ACTIVE_MODEL,
                "model_label": config.MODEL_PROFILES.get(
                    config.ACTIVE_MODEL, {}).get("label", ""),
                "library_port": config.LIBRARY_PORT,
                "llama_endpoint": config.SERVER,
            }
            if (query.get("full") or ["0"])[0].lower() in ("1", "true", "yes"):
                payload["checks"] = health_checks()
            return self._json(200, payload)

        if path == "/api/diagnostics":
            return self._json(200, {"text": doctor.diagnostics()})

        if path == "/api/models":
            return self._json(200, model_catalog.summary())

        if path == "/api/books":
            # 每次现算，落盘只是快照（数据契约 §0.3）。?scan=1 语义相同，保留给稿源。
            # includeHidden=1 把 _AB_ 实验目录也排进来（设置页「显示实验目录」）。
            include_hidden = (query.get("includeHidden") or ["0"])[0].lower() in ("1", "true", "yes")
            try:
                doc = CATALOG_BUILDER(include_hidden=True) if include_hidden else CATALOG_BUILDER()
            except Exception as e:                                # noqa: BLE001
                return self._err(500, 4001, "catalog_failed", "书架数据生成失败",
                                 detail=str(e),
                                 user_hint="检查 输出/ 与 标签/ 是否可读，再用 --check 复核。")
            # 筛选栏只放 ui.filterDims 里勾选的维度；勾不到的手工标签一律放行
            try:
                doc["filterTags"] = site_config.filter_visible_tags(doc.get("filterTags") or [])
            except Exception:                                     # noqa: BLE001
                pass
            try:
                library_catalog.write_json_atomic(config.BOOKS_JSON, doc)
            except OSError:
                pass                     # 快照写不进去不影响返回，别让页面挂掉
            try:
                import book_manifest
                book_manifest.sync_catalog(doc)
            except (OSError, ValueError, TypeError):
                pass
            return self._json(200, doc)

        if path == "/api/book":
            book = (query.get("book") or [""])[0].strip()
            if not reader_data.is_safe_book_id(book):
                return self._err(400, 2108, "book_invalid", "书名不合法")
            try:
                return self._json(200, book_edit.meta_for(book))
            except ValueError as exc:
                return self._err(422, 2108, "book_invalid", "书名不合法", detail=str(exc))

        if path == "/api/particles":
            # 开屏粒子素材：封面目录里现成的图。页面自己把图算成粒子世界，这里只报清单。
            return self._json(200, {"covers": library_catalog.cover_gallery()})

        if path == "/api/config":
            return self._json(200, site_config.get_config())

        if path == "/api/art/providers":
            try:
                return self._json(200, {"providers": art_api.provider_status()})
            except (OSError, ValueError):
                return self._err(500, 2114, "art_config_invalid", "生图接口配置无法读取")

        if path == "/api/art/models":
            name = (query.get("provider") or ["banana"])[0]
            try:
                return self._json(200, {"models": art_api.list_models(name)})
            except art_api.ApiError as error:
                return self._err(422, 2114, "art_provider_error", str(error))

        if path in ("/api/world", "/api/immersive"):
            book = (query.get("book") or [""])[0]
            try:
                builder = immersive_data.build_immersive if path == "/api/immersive" else world_data.build_world
                return self._json(200, builder(book))
            except ValueError:
                return self._err(400, 2111, "book_id_invalid", "书名不合法")
            except FileNotFoundError:
                return self._err(404, 2102, "book_not_found", "书籍不存在")

        if path == "/api/novel":
            book = (query.get("book") or [""])[0]
            try:
                chapter = int(query["chapter"][0]) if query.get("chapter") else None
                return self._json(200, novel_reader.read_novel(book, chapter))
            except ValueError:
                return self._err(400, 2111, "novel_invalid", "书名或章节参数不合法")
            except (FileNotFoundError, IndexError):
                return self._err(404, 2102, "source_not_found", "原文或章节不存在")

        if path == "/api/chapters":
            book = (query.get("book") or [""])[0].strip()
            if not book:
                return self._err(400, 2101, "book_required", "缺少 book 参数",
                                 user_hint="URL 里加 ?book=<书名>")
            try:
                return self._json(200, reader_data.build_chapters(book))
            except ValueError as exc:
                return self._err(400, 2111, "book_id_invalid", "书名不合法",
                                 detail=str(exc),
                                 user_hint="书名取 输入/ 里的文件名，不能带路径。")

        if path == "/api/source":
            book = (query.get("book") or [""])[0].strip()
            if not book:
                return self._err(400, 2101, "book_required", "缺少 book 参数",
                                 user_hint="URL 里加 ?book=<书名>&chunk=<片号>")
            try:
                chunk = int((query.get("chunk") or ["0"])[0])
            except ValueError:
                chunk = 0
            if chunk < 1:
                return self._err(400, 2103, "chunk_required", "缺少片号",
                                 user_hint="chunk 是 1 基的片号，例如 7。")
            try:
                return self._json(200, reader_data.get_source(book, chunk))
            except ValueError as exc:
                return self._err(400, 2111, "book_id_invalid", "书名不合法",
                                 detail=str(exc),
                                 user_hint="书名取 输入/ 里的文件名，不能带路径。")

        if path in ("/api/art", "/api/art/image", "/api/art/assets", "/api/art/console"):
            if path in ("/api/art", "/api/art/console") and art_pipeline is None:
                return self._err(503, 4110, "art_dependency_missing", "生图组件未安装",
                                 user_hint="阅读和文本加工不受影响。安装 Pillow 后再使用生图。")
            book = (query.get("book") or [""])[0]
            if not reader_data.is_safe_book_id(book):
                return self._err(400, 2111, "book_id_invalid", "书名不合法")
            if path == "/api/art/assets":
                try:
                    return self._json(200, {"book": book, "assets": art_assets.list_assets(book)})
                except (ValueError, OSError):
                    return self._err(422, 2114, "art_config_invalid", "生图资产无法读取")
            if path == "/api/art/image":
                target = (query.get("target") or [""])[0]
                character = (query.get("character") or [""])[0]
                asset_id = (query.get("assetId") or [""])[0]
                image = art_assets.version_image(book, asset_id) if asset_id else art_assets.get_image(book, target, character)
                try:
                    data = image.read_bytes() if image else None
                except OSError:
                    data = None
                if data is None:
                    return self._err(404, 4004, "art_not_found", "生成图片不存在")
                return self._send(200, data, "image/webp")
            if not (config.ROOT / f"{book}.txt").is_file():
                return self._err(404, 2102, "book_not_found", "找不到这本书的原文")
            if path == "/api/art/console":
                values = {
                    "target": (query.get("target") or ["theme"])[0],
                    "character": (query.get("character") or [""])[0],
                    "place": (query.get("place") or [""])[0],
                    "style": (query.get("style") or [""])[0],
                    "profile": (query.get("profile") or [""])[0],
                }
                try:
                    return self._json(200, art_pipeline.preview(book, values))
                except art_pipeline.ArtError as error:
                    return self._err(422, 2114, "art_request_invalid", str(error))
                except (KeyError, TypeError, ValueError):
                    return self._err(422, 2114, "art_config_invalid", "生图配置无法读取")
            try:
                return self._json(200, art_pipeline.options(book))
            except (ValueError, KeyError, TypeError):
                return self._err(422, 2114, "art_config_invalid", "生图配置无法读取")

        if path == "/api/process":
            st = self.runner.status() if self.runner else {}
            service = model_service.status()
            model_ready = service.get("alive") and service.get("phase") != "starting"
            # books[] 和 failedChunks[]：从 catalog 现算，错了不影响返回
            proc_books: list = []
            proc_failed: list = []
            try:
                catalog = CATALOG_BUILDER()
                for b in (catalog.get("books") or []):
                    proc_books.append({
                        "id":     b.get("id"),
                        "title":  b.get("title"),
                        "stages": b.get("stages", []),
                        "counts": b.get("chunks", {}),
                        "hasSource": b.get("hasSource", False),
                        "graphUrl": b.get("graphUrl", ""),
                        "relationCount": b.get("relationCount", 0),
                        "detailUrl": b.get("detailUrl", ""),
                    })
                    # failedChunks：从 耗时质量.jsonl 重算，保证去重取最新
                    book_id = b.get("id") or ""
                    jsonl_path = config.OUT_DIR / book_id / "耗时质量.jsonl"
                    records = library_catalog.load_jsonl(jsonl_path)
                    completed = set(b.get("completedChunks") or [])
                    for item in library_catalog.failed_chunks(records):
                        if item["chunk"] in completed:
                            continue
                        item["book"]  = book_id
                        item["title"] = b.get("title", book_id)
                        item["reason"] = failure_reason(item.get("reason"), model_ready=model_ready)
                        proc_failed.append(item)
            except Exception:  # noqa: BLE001
                pass           # 算不出来就空数组，不要让页面崩

            model = (service.get("running_model") or service.get("model")) if model_ready else None
            comfy_alive, comfy_url = False, ""
            try:
                import comfy_service
                comfy_url = (json.loads((config.PROJECT_DIR / "配置" / "art.json")
                                        .read_text(encoding="utf-8")).get("comfy") or {}).get("url") or ""
                comfy_alive = bool(comfy_url) and comfy_service.probe(comfy_url)
            except (OSError, ValueError):
                pass
            return self._json(200, {
                "schema_version": 2,
                "server": {
                    # alive 是**模型服务**在不在，不是网页服务——加工页的灰点是它。
                    "alive":    service.get("alive"),
                    "phase":    service.get("phase"),
                    "port":     self.server.server_port,
                    "llama_port": config.PORT,
                    "model": model,
                    "modelDisplay": config.MODEL_PROFILES.get(model, {}).get("label", ""),
                    "comfy": {"alive": comfy_alive, "url": comfy_url},
                },
                "current":    st.get("current"),
                "queue":      st.get("queue", []),
                "recent":     [dict(t, reason=failure_reason(t.get("reason"), model_ready=model_ready))
                               for t in st.get("recent", [])],
                "server_now": st.get("server_now"),
                "tick":       st.get("tick", 0),
                "books":      proc_books,
                "failedChunks": proc_failed,
            })

        if path == "/api/pending":
            # 输入/ 里还没进书架的 txt。本地书库弹窗用它，"一键入库"才有东西可点。
            try:
                known = {b.get("id") for b in (CATALOG_BUILDER().get("books") or [])}
            except Exception:                                 # noqa: BLE001
                known = set()
            items = []
            if config.ROOT.exists():
                for p in sorted(config.ROOT.glob("*.txt")):
                    if p.stem in known:
                        continue
                    _, text, _ = library_catalog.detect_text(p)
                    items.append({
                        "id": p.stem, "title": p.stem, "fileName": p.name,
                        "wordCount": library_catalog.word_label(library_catalog.count_chars(text)),
                        "chapters": library_catalog.count_chapters(text), "protagonist": "待分析",
                    })
            return self._json(200, {"items": items, "count": len(items),
                                    "scan_dir": str(config.ROOT)})

        if path == "/api/service":
            return self._json(200, model_service.status())

        if path == "/api/log":
            try:
                n = int((query.get("lines") or [LOG_TAIL_DEFAULT])[0])
            except ValueError:
                n = LOG_TAIL_DEFAULT
            return self._json(200, {"lines": tail_lines(task_runner.LOG_FILE, n)})

        if path == "/api/state":
            return self._json(200, user_state.read())

        if path == "/api/export":
            book = (query.get("book") or [""])[0].strip()
            if not book:
                return self._err(400, 2101, "book_required", "缺少 book 参数",
                                 user_hint="URL 里加 ?book=<书名>")
            if not reader_data.is_safe_book_id(book):
                return self._err(400, 2111, "book_id_invalid", "书名不合法")
            md_path = (config.OUT_DIR / book / f"{book}_解说.md").resolve()
            if config.OUT_DIR.resolve() not in md_path.parents:
                return self._err(403, 5005, "forbidden", "路径越界")
            if not md_path.exists():
                return self._err(404, 4003, "export_not_found", "解说文件不存在",
                                 detail=str(md_path),
                                 user_hint="这本书还没有解说，先跑一遍解说任务。")
            data = md_path.read_bytes()
            filename = quote(f"{book}_解说.md", safe="")
            self.send_response(200)
            self.send_header("Content-Type", "text/markdown; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition",
                             f"attachment; filename*=UTF-8''{filename}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            return

        # /qc/<书>、/worldview/<书> → v3 只读分析视图（按需渲染）
        # 生产 process.html（加工队列）与 world.html（3D 场景）保持原样，这里只是新增入口
        for prefix, builder in (("/qc/", v3_views.render_matrix_v3),
                                ("/worldview/", v3_views.render_world_v3)):
            if not path.startswith(prefix):
                continue
            rel = unquote(path[len(prefix):]).strip("/")
            if not rel or not reader_data.is_safe_book_id(rel):
                return self._err(404, 5001, "static_not_found", "缺少书名")
            json_path = (config.OUT_DIR / rel / "人物关系-多幕.json").resolve()
            if config.OUT_DIR.resolve() not in json_path.parents:
                return self._err(403, 5005, "forbidden", "路径越界")
            if not json_path.is_file():
                return self._err(404, 4044, "data_not_ready", "数据还没生成",
                                 detail=str(json_path),
                                 user_hint="先在加工中心生成人物关系，再回来看这一页。")
            graph = library_catalog.load_json(json_path)
            page = builder(rel, graph) if isinstance(graph, dict) else None
            if page is None:
                return self._err(404, 4044, "data_not_ready", "这一页暂时渲染不出来",
                                 detail=rel,
                                 user_hint="人物关系数据不完整，重新生成后再试。")
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            return

        # /graphs/<书>/  →  输出/<书>/人物全景图-多幕.html
        if path.startswith("/graphs/"):
            rel = unquote(path[len("/graphs/"):]).strip("/")
            if not rel or not reader_data.is_safe_book_id(rel):
                return self._err(404, 5001, "static_not_found", "缺少书名")
            target = (config.OUT_DIR / rel / "人物全景图-多幕.html").resolve()
            # 越界检查
            if config.OUT_DIR.resolve() not in target.parents:
                return self._err(403, 5005, "forbidden", "路径越界")
            if not target.is_file():
                return self._err(404, 4004, "graph_not_found", "关系图还没生成",
                                 detail=str(target),
                                 user_hint="在加工中心点「生成关系图」。")
            data = target.read_bytes()
            graph = library_catalog.load_json(target.with_name("人物关系-多幕.json"))
            if isinstance(graph, dict) and graph.get("nodes") and graph.get("stage_names"):
                from panorama_temporal_html import render_temporal_html
                from character_data import public_graph
                graph = public_graph(graph)
                books = library_catalog.build_catalog(only_book=rel, include_hidden=True)["books"]
                status = next((row for row in books[0]["stages"] if row["id"] == "graph"), {}) if books else {}
                notice = status.get("detail", "") if status.get("state") in ("partial", "stale") else ""
                # 优先 v3 关系页（按需渲染，数据永远是最新的）；v3 不可用或渲染出错时回退旧渲染器
                page = relation_v3_html.render_relation_v3(graph, notice=notice, book_id=rel)
                if page is not None:
                    data = page.encode("utf-8")
                else:
                    data = render_temporal_html(dict(graph, links=classify_links(graph.get("links"))),
                                                status_message=notice).encode("utf-8")
            self._send(200, data, "text/html; charset=utf-8")
            return

        if path.startswith("/art-assets/"):
            book = unquote(path[len("/art-assets/"):]).strip("/")
            if not reader_data.is_safe_book_id(book):
                return self._err(404, 5001, "static_not_found", "缺少书名")
            try:
                rows = art_assets.list_assets(book)
            except (ValueError, OSError):
                rows = []
            page = asset_library_html.build_page(book, rows)
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path.startswith("/api/"):
            return self._err(501, 5002, "not_implemented", "这个接口还没实现",
                             detail=path,
                             user_hint="后端正在开发中，前端控件已降级显示。")

        return self._static(path)

    def do_PUT(self):
        path = urlparse(self.path).path
        body = self._read_json()

        if path == "/api/book/meta":
            book = str(body.pop("book", "") or "").strip()
            try:
                return self._json(200, {"ok": True, "meta": book_edit.update_meta(book, body)})
            except ValueError as exc:
                return self._err(422, 2118, "book_meta_invalid", "书籍资料不合法", detail=str(exc),
                                 user_hint="至少填一个字段；作者/简介最多 300 字。")

        if path == "/api/book/tags":
            book = str(body.pop("book", "") or "").strip()
            try:
                return self._json(200, {"ok": True,
                                        "tags": book_edit.update_tags(book, body.get("tags"))})
            except ValueError as exc:
                return self._err(422, 2119, "book_tags_invalid", "标签不合法", detail=str(exc),
                                 user_hint="标签数组最多 12 个，每个最多 20 字。")

        if path == "/api/state":
            if not body:
                return self._err(400, 2105, "body_required", "请求体不能为空",
                                 user_hint="PUT body 里传要更新的 state 字段。")
            try:
                updated = user_state.merge(body)
            except (ValueError, TypeError) as exc:
                return self._err(400, 2106, "state_invalid", "状态数据非法",
                                 detail=str(exc))
            return self._json(200, {"ok": True, "state": updated})

        if path == "/api/config":
            section = str(body.get("section") or "").strip()
            if not section:
                return self._err(400, 2107, "config_invalid", "缺少 section",
                                 user_hint="请求体里要有 section（ui/pipeline/taxonomy/stages）。")
            try:
                result = site_config.update_section(section, body.get("data"))
            except site_config.ConfigError as exc:
                if exc.readonly:
                    return self._err(400, 2109, "config_readonly", "这是固定口径，不能改",
                                     detail="；".join(exc.problems),
                                     user_hint="片号基准、130 字阈值这类口径改了会让已有产物对不上，"
                                               "只能在代码里改。")
                return self._err(422, 2107, "config_invalid", "配置没通过校验",
                                 detail="；".join(exc.problems),
                                 user_hint="按提示改掉标出的字段再保存，本次没有落盘。")
            return self._json(200, result)

        if path == "/api/service/config":
            try:
                cfg = model_service.save_config(body or {})
            except (ValueError, TypeError) as exc:
                return self._err(422, 2114, "service_config_invalid", "服务配置没通过校验",
                                 detail=str(exc),
                                 user_hint="model 要填档位名，mtp/metrics 只收 true/false。")
            return self._json(200, {"ok": True, "config": cfg,
                                    "needRestart": model_service.is_up()})

        return self._err(405, 5003, "method_not_allowed", "这个路径不接受 PUT")

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/upload":
            return self._handle_upload()
        if path == "/api/book/cover":
            book = (parse_qs(parsed.query).get("book") or [""])[0].strip()
            if not reader_data.is_safe_book_id(book):
                return self._err(400, 2111, "book_id_invalid", "书名不合法")
            try:
                url = book_edit.save_cover(book, self._read_raw(limit=20 * 1024 * 1024))
            except ValueError as exc:
                return self._err(422, 2112, "cover_invalid", "封面上传失败", detail=str(exc),
                                 user_hint="支持 png/jpg/webp，单张不超过 20MB。")
            return self._json(200, {"ok": True, "cover": url})
        body = self._read_json()

        if path == "/api/art/provider":
            name = str(body.get("provider") or "").strip()
            if name not in ("banana", "image2"):
                return self._err(400, 2111, "provider_invalid", "未知生图接口")
            try:
                row = art_api.save_provider(
                    name, base_url=body.get("base_url"), api_key=body.get("api_key"),
                    model=body.get("model"), type_=body.get("type"))
            except (OSError, ValueError) as error:
                return self._err(422, 2114, "art_config_invalid", str(error))
            return self._json(200, {"ok": True, **row})

        if path == "/api/art/current":
            book = str(body.get("book") or "").strip()
            asset_id = str(body.get("assetId") or "").strip()
            if not reader_data.is_safe_book_id(book):
                return self._err(400, 2111, "book_id_invalid", "书名不合法")
            try:
                row = art_assets.set_current_asset(book, asset_id)
            except (ValueError, OSError) as error:
                return self._err(422, 2114, "art_request_invalid", str(error))
            return self._json(200, {"ok": True, **row})

        if path == "/api/service/start":
            if self.runner:
                state = self.runner.status()
                active = [state.get("current")] + state.get("queue", [])
                if any(task and task.get("action") == "art" for task in active):
                    return self._err(409, 2117, "art_task_active", "请等待生图任务结束后再启动文本模型")
            model = body.get("model") or None
            if model is not None and (not isinstance(model, str) or model not in config.MODEL_PROFILES):
                return self._err(422, 2114, "service_config_invalid", "未知模型档位",
                                 detail=str(model),
                                 user_hint="从 models 列表里选一个档位。")
            context = body.get("context")
            if context is not None and (isinstance(context, bool) or not isinstance(context, int)
                                        or not 2048 <= context <= 1048576):
                return self._err(422, 2114, "service_config_invalid", "上下文必须是 2048-1048576 的整数")
            res = model_service.start(model, context=context)
            return self._json(200 if res.get("ok") else 500, res)

        if path == "/api/service/stop":
            if self.runner and is_busy(self.runner.status()):
                return self._err(409, 2117, "task_running", "请先取消正在加工的任务")
            return self._json(200, model_service.stop())

        if path == "/api/cancel":
            tid = body.get("task_id")
            if not isinstance(tid, str) or not tid.strip():
                return self._err(400, 2101, "task_required", "缺少任务编号")
            if not self.runner or not self.runner.cancel(tid):
                return self._err(404, 4003, "task_not_found", "任务已结束或不存在")
            return self._json(200, {"ok": True, "task_id": tid})

        if path in ("/api/run", "/api/retry", "/api/graph"):
            book = body.get("book")
            if book and not reader_data.is_safe_book_id(book):
                return self._err(400, 2111, "book_id_invalid", "书名不合法")
            if not self.runner:
                return self._err(503, 4001, "runner_unavailable", "加工队列未启动")
            if path == "/api/graph":
                path = "/api/run"
                body["action"] = "graph"

        if path in ("/api/run", "/api/retry"):
            book = str(body.get("book") or "").strip()
            if not book:
                return self._err(400, 2101, "book_required", "缺少书名",
                                 user_hint="请求体里要有 book 字段。")
            if not (config.ROOT / f"{book}.txt").exists():
                return self._err(400, 2102, "book_not_found", "这本书的原文不在",
                                 detail=f"输入/{book}.txt",
                                 user_hint="检查文件名，或把 txt 放进 输入/。")
            if path == "/api/retry":
                chunk = body.get("chunk")
                if isinstance(chunk, bool) or not isinstance(chunk, int) or chunk < 1:
                    return self._err(400, 2103, "chunk_required", "缺少片号",
                                     user_hint="chunk 是 1 基的片号，例如 7。")
                if is_duplicate(self.runner.status(), book, "recap"):
                    return self._err(409, 4001, "duplicate", "这本书已经在队列里了",
                                     user_hint="等它跑完，或先撤掉队列里的那一条。")
                tid = self._enqueue(book, "recap", only=chunk)
                action = "recap"
            else:
                action = str(body.get("action") or "recap").strip().lower()
                if action not in task_runner.STAGE_LABELS:
                    return self._err(400, 2115, "unknown_action", "不认识的任务类型",
                                     detail=action,
                                     user_hint="action 只能是 "
                                               + " / ".join(sorted(task_runner.STAGE_LABELS)))
                if action == "art":
                    if art_pipeline is None:
                        return self._err(503, 4110, "art_dependency_missing", "生图组件未安装",
                                         user_hint="阅读和文本加工不受影响。安装 Pillow 后再使用生图。")
                    if not reader_data.is_safe_book_id(book):
                        return self._err(400, 2111, "book_id_invalid", "书名不合法")
                    auto = body.get("autoVisual", False)
                    if not isinstance(auto, bool):
                        return self._err(422, 2114, "art_request_invalid", "autoVisual 须为布尔值")
                    batch = "targets" in body or auto
                    try:
                        settings = art_pipeline.load_settings()
                        if batch:
                            plan = art_pipeline.production_plan(book, body, settings, auto=auto)
                        else:
                            params = art_pipeline.validate_request(book, body, settings)
                    except art_pipeline.ArtError as error:
                        return self._err(422, 2114, "art_request_invalid", str(error))
                    except (KeyError, TypeError, ValueError):
                        return self._err(422, 2114, "art_config_invalid", "生图配置无法读取")
                    # priority=True 表示用户已确认"暂停当前任务，先出图"：
                    # 任务插到队首，执行到生图时会自动收掉文本模型再换 ComfyUI。
                    priority = body.get("priority") is True
                    if batch:
                        if not site_config.effective_pipeline()["stages"].get(action, True):
                            return self._err(409, 2118, "stage_disabled", "这个加工阶段已关闭")
                        try:
                            # 统一走"整批一条任务"：一次写完画面设定再统一切 ComfyUI；
                            # 已有同配置的排队批次会直接把新图并进去。
                            ids = self.runner.enqueue_art(book, plan, front=priority)
                        except ValueError as error:
                            return self._err(409, 4001, "duplicate", str(error))
                        return self._json(202, {"ok": True, "task_id": ids[0], "task_ids": ids,
                                                "imageCount": len(plan), "action": action})
                    tid = self._enqueue(book, action, **params)
                    return self._json(202, {"ok": True, "task_id": tid, "action": action,
                                            "label": task_runner.stage_label(action)})
                pipe = site_config.effective_pipeline()
                if not pipe["stages"].get(action, True):
                    return self._err(409, 2118, "stage_disabled", "这个加工阶段已关闭",
                                     user_hint="在设置页启用后再提交任务。")
                only, chunks = body.get("only"), body.get("chunks")
                if only is not None and (isinstance(only, bool) or not isinstance(only, int) or only < 1):
                    return self._err(400, 2103, "chunk_required", "片号必须是正整数")
                if chunks is not None and (not isinstance(chunks, str) or not chunks or
                        any(not s.strip().isdigit() or int(s.strip()) < 1 for s in chunks.split(","))):
                    return self._err(400, 2103, "chunk_required", "片号列表格式不正确")
                missing = prerequisite_missing(book, action)
                if missing:
                    return self._err(409, 2116, "prerequisite_missing", "前置产物还没有",
                                     detail=action,
                                     user_hint=missing)
                # 单槽串行，但允许多条排队：正在跑一本时，别的书/别的阶段照样能排进来
                if is_duplicate(self.runner.status(), book, action):
                    return self._err(409, 4001, "duplicate", "这条已经在队列里了",
                                     user_hint="等它跑完，或先撤掉队列里的那一条。")
                tid = self._enqueue(book, action,
                                          only=body.get("only"),
                                          chunks=body.get("chunks"),
                                          all=True if (action == "dossier" and body.get("all") is True) else None)
            return self._json(202, {"ok": True, "task_id": tid, "action": action,
                                    "label": task_runner.stage_label(action)})

        if path == "/api/config/reset":
            section = str(body.get("section") or "").strip()
            if not section:
                return self._err(400, 2107, "config_invalid", "缺少 section",
                                 user_hint="请求体里要有 section（ui/pipeline/all/taxonomy）。")
            try:
                result = site_config.reset_section(section)
            except site_config.ConfigError as exc:
                return self._err(422, 2107, "config_invalid", "这一段不支持恢复默认",
                                 detail="；".join(exc.problems),
                                 user_hint="可恢复的是 ui / pipeline，taxonomy 只清打标缓存。")
            return self._json(200, result)

        if path == "/api/shutdown":
            if body.get("confirm") is not True:
                return self._err(400, 2104, "confirm_required", "需要二次确认",
                                 user_hint="请求体里要有 confirm: true。")
            self._json(200, {"ok": True, "message": "服务即将退出"})
            threading.Timer(0.2, self.server.shutdown).start()
            return

        if path == "/api/model":
            model = str(body.get("model") or "").strip()
            if not model:
                return self._err(400, 2101, "book_required", "缺少 model 字段")
            if model not in config.MODEL_PROFILES:
                valid = list(config.MODEL_PROFILES.keys())
                return self._err(400, 2108, "model_unknown", "不认识这个模型",
                                 detail=model,
                                 user_hint=f"可选值：{', '.join(valid)}")
            # 写 当前模型.txt
            if self.runner and is_busy(self.runner.status()):
                return self._err(409, 2117, "task_running", "请先取消正在加工的任务")
            config.activate_model(model, persist=True)
            model_service.save_config({"model": model})
            label = config.MODEL_PROFILES[model].get("label", model)
            return self._json(200, {
                "ok": True,
                "model": model,
                "label": label,
                "needRestart": True,   # 切模型需要重启 llama-server
            })

        if path.startswith("/api/"):
            return self._err(501, 5002, "not_implemented", "这个接口还没实现",
                             detail=path,
                             user_hint="后端正在开发中，前端控件已降级显示。")
        return self._err(405, 5003, "method_not_allowed", "这里只接受 GET")

    # ---- 上传 ----

    def _handle_upload(self):
        """`POST /api/upload?name=<文件名>.txt`，原始字节体。写进 输入/，重名拒绝。

        写 输入/ 是唯一允许的写入口：pipeline 自己不写这里，只有这一个接口写。
        """
        query = parse_qs(urlparse(self.path).query)
        raw_name = (query.get("name") or [""])[0].strip()
        name = raw_name.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not name:
            return self._err(400, 2112, "name_required", "缺少文件名",
                             user_hint="URL 里加 ?name=<文件名>.txt")
        if not name.lower().endswith(".txt"):
            return self._err(400, 2113, "not_txt", "只收 .txt 文件",
                             detail=name, user_hint="把文件另存为 .txt 再上传。")
        stem = Path(name).stem.strip()
        if not stem or not reader_data.is_safe_book_id(stem):
            return self._err(400, 2111, "book_id_invalid", "书名不合法",
                             detail=name,
                             user_hint="文件名不能带路径，也不能以点开头。")
        data = self._read_raw()
        if not data:
            return self._err(400, 2004, "file_empty", "文件是空的",
                             user_hint="选一个非空的 txt 再上传。")

        text, encoding = decode_upload(data)
        if text is None:
            return self._err(422, 2001, "encoding_undetectable", "编码认不出来",
                             user_hint="用记事本另存为 UTF-8 再上传。")
        chars = library_catalog.count_chars(text)
        if chars < MIN_UPLOAD_CHARS:
            return self._err(400, 2006, "text_too_short", f"全文 {chars} 字，太短",
                             detail=f"{stem}.txt",
                             user_hint=f"至少要 {MIN_UPLOAD_CHARS} 字才算一本书。")

        target = Path(config.ROOT) / f"{stem}.txt"
        tmp = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with _upload_lock:
                if target.exists():
                    return self._err(409, 2110, "file_exists", "这本书已经在书架上了",
                                     user_hint="同名 txt 已在输入目录，直接去加工中心继续即可。")
                with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".upload", delete=False) as stream:
                    tmp = Path(stream.name)
                    stream.write(text.encode("utf-8"))
                # rename 在 Windows 不覆盖现有目标。
                tmp.rename(target)
        except OSError as exc:
            return self._err(500, 1007, "dir_not_writable", "写不进 输入/ 目录",
                             detail=str(exc),
                             user_hint="输入目录不可写，可能被同步盘或杀毒软件锁了。")
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

        return self._json(200, {
            "ok": True, "book": stem, "filename": f"{stem}.txt",
            "chars": chars, "chapters": library_catalog.count_chapters(text), "encoding": encoding,
        })

    # ---- 静态 ----

    def _static(self, path: str):
        target = resolve_static(path)
        if target is None:
            return self._err(404, 5001, "static_not_found", "文件不存在", detail=path,
                             user_hint="前端页面还没落地，目前 前端展示/ 下只有设计资产。")
        ctype, _ = mimetypes.guess_type(str(target))
        data = target.read_bytes()
        self._send(200, data, ctype or "application/octet-stream")


class LibraryHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        # Windows 的 SO_REUSEADDR 会允许两个进程同时占同一端口，随机读到旧接口。
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_server(port: int = None, runner: task_runner.Runner = None,
                host: str = "127.0.0.1") -> ThreadingHTTPServer:
    handler = type("LibraryHandler", (Handler,), {"runner": runner})
    httpd = LibraryHTTPServer((host, config.LIBRARY_PORT if port is None else port), handler)
    httpd.daemon_threads = True
    return httpd


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="图书网页本地服务")
    ap.add_argument("--port", type=int, default=config.LIBRARY_PORT)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-runner", action="store_true", help="不起队列线程（只看状态）")
    a = ap.parse_args(argv)

    import migrations
    migrations.migrate_all(apply=True)
    runner = None if a.no_runner else task_runner.Runner()
    httpd = make_server(a.port, runner, a.host)
    if runner:
        runner.start()
    print(f"服务已启动：http://{a.host}:{httpd.server_port}  (Ctrl+C 停止)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止…")
    finally:
        httpd.server_close()
        if runner:
            runner.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
