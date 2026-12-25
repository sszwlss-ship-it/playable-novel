"""04_接口约定.md §一 & §9.9–9.10：零 CORS ThreadingHTTPServer、multipart 解析、单通道 SSE 与静态服务."""

from __future__ import annotations

from email.parser import BytesParser
from email.policy import default as default_email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import pathlib
import queue
from typing import Any
import urllib.parse

from ..assistant.digital_human import synthesize_test_tts_wav
from ..pipelines.relation_panorama import render_panorama_page
from .handlers import ApiRouterContext
from .security import ApiProblem, verify_same_origin_and_csrf
from .validators import MAX_SINGLE_FILE_BYTES, MAX_UPLOAD_TOTAL_BYTES

MIME_OVERRIDES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
    ".svg": "image/svg+xml",
    ".ico": "image/svg+xml",
}

INLINE_FAVICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    b'<rect width="64" height="64" rx="14" fill="#0b0e14" stroke="#d4b483" stroke-width="3"/>'
    b'<path d="M18 16h20a8 8 0 0 1 8 8v24H24a6 6 0 0 0-6 6V16z" fill="none" stroke="#f3dfc1" stroke-width="3.2"/>'
    b'<circle cx="33" cy="29" r="4" fill="#d4b483"/></svg>'
)


def parse_multipart_files(content_type: str, raw_body: bytes) -> tuple[list[tuple[str, bytes]], dict[str, str]]:
    """纯 Python 3.11 标准库 email.parser 解析 multipart/form-data（不依赖已弃用的 cgi 模块）."""
    pseudo_msg = b"Content-Type: " + content_type.encode("utf-8") + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw_body
    msg = BytesParser(policy=default_email_policy).parsebytes(pseudo_msg)
    files: list[tuple[str, bytes]] = []
    fields: dict[str, str] = {}
    for part in msg.iter_parts():
        fn = part.get_filename()
        name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True) or b""
        if fn:
            files.append((fn, payload))
        elif name:
            fields[str(name)] = payload.decode("utf-8", errors="replace")
    return files, fields


class ChuanshuHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], ctx: ApiRouterContext) -> None:
        if server_address[0] not in ("127.0.0.1", "localhost"):
            raise ValueError("安全铁律：穿书服务端只允许绑定 127.0.0.1 本机环回地址，严禁绑定 0.0.0.0")
        self.ctx = ctx
        super().__init__(server_address, ChuanshuRequestHandler)


class ChuanshuRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, data: Any) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # 铁律：严禁输出任何 Access-Control-Allow-* 头
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(self, status: int, content_type: str, raw: bytes, cache_control: str = "no-cache") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self) -> None:
        # 04 §一：不响应任何跨域预检，绝不返回 Access-Control-Allow-*
        self.send_response(403)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        self._handle_request("GET")

    def do_POST(self) -> None:
        self._handle_request("POST")

    def do_PUT(self) -> None:
        self._handle_request("PUT")

    def do_PATCH(self) -> None:
        self._handle_request("PATCH")

    def do_DELETE(self) -> None:
        self._handle_request("DELETE")

    def _handle_request(self, method: str) -> None:
        ctx: ApiRouterContext = self.server.ctx  # type: ignore[attr-defined]
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        try:
            verify_same_origin_and_csrf(method, path, self.headers, ctx.port)

            if method == "GET" and path in ("/favicon.ico", "/favicon.svg"):
                self._send_bytes(200, "image/svg+xml", INLINE_FAVICON_SVG, cache_control="public, max-age=86400")
                return

            # 1. 单通道 SSE 实时事件流
            if method == "GET" and path == "/api/v2/events/stream":
                self._serve_sse(ctx)
                return

            # 1B. 数字人实时语音 WAV 流（TestTTS / 本地音频驱动声波球与数字人对嘴型）
            if method == "GET" and path == "/api/v2/digital-human/tts-wav":
                txt = (query.get("text", ["你好"])[0]).strip()
                wav_bytes = synthesize_test_tts_wav(txt)
                self._send_bytes(200, "audio/wav", wav_bytes, cache_control="no-store")
                return

            # 2. Markdown 导出（text/markdown）
            if method == "GET" and path.startswith("/api/v2/works/") and path.endswith("/export"):
                wid = urllib.parse.unquote(path.split("/")[4])
                md_bytes = self._export_work_md(ctx, wid).encode("utf-8")
                self._send_bytes(200, "text/markdown; charset=utf-8", md_bytes)
                return

            # 2B. 旧版 v3 人物全景关系图谱（前端模板迁移 + 当前关系数据适配）
            if method == "GET" and path.startswith("/panorama/"):
                wid = urllib.parse.unquote(path.split("/panorama/", 1)[1]).strip("/")
                if not wid:
                    raise ApiProblem(404, 4404, "not_found", "未指定作品", "请从作品关系页进入人物全景")
                page = render_panorama_page(
                    ctx.root_dir, ctx.web_dir, ctx.db, ctx.rel_pipe, wid, limit_to_reading=True,
                    preview_all=query.get("preview_all", ["0"])[0] == "1",
                )
                self._send_bytes(
                    200,
                    "text/html; charset=utf-8",
                    page.encode("utf-8"),
                    cache_control="no-store",
                )
                return

            # 3. multipart/form-data 多文件 TXT 上传（与扫描/inbox 共用 ctx.intake_files 唯一入口）
            if method == "POST" and path == "/api/v2/intake/upload":
                length = int(self.headers.get("Content-Length") or 0)
                if MAX_UPLOAD_TOTAL_BYTES > 0 and length > MAX_UPLOAD_TOTAL_BYTES:
                    raise ApiProblem(413, 2413, "payload_too_large", "上传请求超过当前运行环境可承载范围", "请检查可用内存与磁盘空间")
                raw_body = self.rfile.read(length) if length > 0 else b""
                ctype = self.headers.get("Content-Type") or ""
                if "multipart/form-data" in ctype:
                    raw_files, fields = parse_multipart_files(ctype, raw_body)
                    if "skip_llm_fast_mode" in fields:
                        skip_llm = str(fields.get("skip_llm_fast_mode", "")).strip().lower() in ("1", "true", "yes")
                    else:
                        skip_llm = fields.get("deep_classify") not in ("1", "true", "True")
                else:
                    obj = json.loads(raw_body.decode("utf-8") or "{}")
                    raw_files = [(it["filename"], str(it["content"]).encode("utf-8")) for it in obj.get("files", [])]
                    if "skip_llm_fast_mode" in obj:
                        raw_skip = obj.get("skip_llm_fast_mode")
                        skip_llm = raw_skip if isinstance(raw_skip, bool) else str(raw_skip).strip().lower() in ("1", "true", "yes")
                    else:
                        skip_llm = not bool(obj.get("deep_classify", True))

                valid_files = []
                pre_errors = []
                bad_exts = (".exe", ".dll", ".bin", ".zip", ".rar", ".7z", ".pdf", ".epub", ".mobi", ".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mp3")
                bin_magics = (b"MZ", b"\x89PNG", b"\xff\xd8\xff", b"PK\x03\x04", b"Rar!", b"%PDF", b"\x7fELF", b"GIF8")
                for fn, payload in raw_files:
                    low_fn = (fn or "").lower().strip()
                    if MAX_SINGLE_FILE_BYTES > 0 and len(payload) > MAX_SINGLE_FILE_BYTES:
                        pre_errors.append({"filename": fn, "slug": "file_too_large", "title": "单文件超过 35MB 上限", "user_hint": "请检查是否误传了非小说大文件或按卷拆分后导入"})
                        continue
                    if low_fn.endswith(bad_exts) or any(payload.startswith(m) for m in bin_magics):
                        pre_errors.append({"filename": fn, "slug": "unsupported_binary_format", "title": "不支持的非纯文本二进制文件", "user_hint": "仅支持上传 UTF-8 / GB18030 / Big5 / UTF-16 纯文本 .txt 小说"})
                        continue
                    valid_files.append((fn, payload))

                res = ctx.intake_files(valid_files, use_llm=(False if skip_llm else None), bounded_scan=True) if valid_files else {"items": [], "errors": [], "llm_batches": 0}
                res["errors"] = pre_errors + list(res.get("errors", []))
                self._send_json(200, res)
                return

            # 4. 内容寻址大对象 GET /blobs/{sha256}.{ext}
            if method == "GET" and path.startswith("/blobs/"):
                fname = path.split("/blobs/", 1)[1]
                sha = fname.split(".", 1)[0]
                info = ctx.blobs.get_path(sha)
                if not info:
                    raise ApiProblem(404, 4404, "blob_not_found", "未找到对应媒体文件", "该图片或文件可能已被清理")
                fp, mtype, _ = info
                self._send_bytes(200, mtype, fp.read_bytes(), cache_control="public, max-age=31536000, immutable")
                return

            # 5. JSON API 与只读 MCP 路由
            if path.startswith("/api/v2/") or path == "/mcp":
                length = int(self.headers.get("Content-Length") or 0)
                if length > 4 * 1024 * 1024:
                    raise ApiProblem(413, 2413, "json_too_large", "请求数据超出 4MB 安全限制", "请精简输入内容后重试")
                raw_body = self.rfile.read(length) if length > 0 else b""
                body = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
                out = ctx.dispatch_json(method, path, query, body)
                self._send_json(200, out)
                return

            # 6. 静态 web/ 文件服务
            if method == "GET":
                self._serve_static_web(ctx.web_dir, path)
                return

            raise ApiProblem(405, 4050, "method_not_allowed", "不支持的请求方式", "请使用标准页面操作")

        except (BrokenPipeError, ConnectionResetError):
            return
        except ApiProblem as prob:
            self._send_json(prob.status, prob.to_dict())
        except KeyError as kerr:
            prob = ApiProblem(404, 4404, "not_found", str(kerr), str(kerr))
            self._send_json(404, prob.to_dict())
        except ValueError as verr:
            prob = ApiProblem(400, 2400, "bad_request", str(verr), str(verr))
            self._send_json(400, prob.to_dict())
        except Exception as exc:
            prob = ApiProblem(500, 5000, "internal_error", "本地服务处理异常", "建议在设置页查看环境自检或稍后重试", detail=str(exc))
            self._send_json(500, prob.to_dict())

    def _serve_sse(self, ctx: ApiRouterContext) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        sub_q = ctx.events.subscribe()
        try:
            init_line = f"event: gpu.state_changed\ndata: {json.dumps(ctx.scheduler.get_status_snapshot(), ensure_ascii=False)}\n\n"
            self.wfile.write(init_line.encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    ev_name, data = sub_q.get(timeout=15.0)
                    msg = f"event: {ev_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            ctx.events.unsubscribe(sub_q)

    def _serve_static_web(self, web_dir: pathlib.Path, req_path: str) -> None:
        rel = "index.html" if req_path in ("", "/") else urllib.parse.unquote(req_path).lstrip("/")
        target = (web_dir / rel).resolve()
        web_root = web_dir.resolve()
        if not target.is_relative_to(web_root) or not target.is_file():
            raise ApiProblem(404, 4041, "static_not_found", f"未找到页面资源 {rel}", "请检查 web/ 目录是否完整解压")
        ext = target.suffix.lower()
        ctype = MIME_OVERRIDES.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self._send_bytes(200, ctype, target.read_bytes(), cache_control="no-cache")

    @staticmethod
    def _export_work_md(ctx: ApiRouterContext, work_id: str) -> str:
        conn = ctx.db.read_conn()
        w = conn.execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
        if not w:
            return ""
        lines = [f"# 《{w['title']}》已确认故事脉络汇编", f"> 作者：{w['author'] or '佚名'}", ""]
        chunks = conn.execute(
            "SELECT chunk_idx, recap_title, recap_markdown FROM chunks WHERE edition_id = ? AND recap_state = 'approved' ORDER BY chunk_idx ASC",
            (w["active_edition_id"],),
        ).fetchall()
        for ck in chunks:
            lines.append(f"## 第 {int(ck['chunk_idx']) + 1} 片 · {ck['recap_title']}")
            lines.append(ck["recap_markdown"])
            lines.append("")
        return "\n".join(lines)
