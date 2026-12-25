"""04_接口约定.md §一：Host/Origin 403 同源门卫、写接口 X-Chuanshu: 1 校验与 RFC 7807 错误体."""

from __future__ import annotations

from typing import Any


class ApiProblem(Exception):
    """RFC 7807 标准错误响应异常（前端只展示 user_hint，绝不暴露堆栈）."""

    def __init__(
        self,
        status: int,
        code: int,
        slug: str,
        title: str,
        user_hint: str,
        detail: str = "",
        retryable: bool = False,
    ) -> None:
        super().__init__(title)
        self.status = status
        self.code = code
        self.slug = slug
        self.title = title
        self.user_hint = user_hint
        self.detail = detail or title
        self.retryable = retryable

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "about:blank",
            "title": self.title,
            "status": self.status,
            "code": self.code,
            "slug": self.slug,
            "detail": self.detail,
            "user_hint": self.user_hint,
            "retryable": self.retryable,
        }


def verify_same_origin_and_csrf(
    method: str,
    path: str,
    headers: Any,
    server_port: int,
) -> None:
    """04 §一：强制校验本机 Host / Origin，所有写接口（/mcp 除外）要求 X-Chuanshu: 1."""
    host = (headers.get("Host") or "").strip().lower()
    allowed_hosts = {f"127.0.0.1:{server_port}", f"localhost:{server_port}", "127.0.0.1", "localhost"}
    if host and host not in allowed_hosts:
        raise ApiProblem(
            status=403,
            code=1403,
            slug="forbidden_host",
            title="非本机 Host 访问已被拦截",
            user_hint="穿书仅允许从本机 127.0.0.1 访问，已拒绝外部主机请求",
        )

    origin = (headers.get("Origin") or "").strip().lower()
    if origin:
        allowed_origins = {f"http://127.0.0.1:{server_port}", f"http://localhost:{server_port}"}
        if origin not in allowed_origins:
            raise ApiProblem(
                status=403,
                code=1404,
                slug="forbidden_origin",
                title="跨域网页请求已被拦截",
                user_hint="为保护本机小说书稿安全，已拒绝外部网站跨域访问",
            )

    if method in ("POST", "PUT", "PATCH", "DELETE") and path != "/mcp":
        csrf_val = (headers.get("X-Chuanshu") or "").strip()
        if csrf_val != "1":
            raise ApiProblem(
                status=403,
                code=1405,
                slug="missing_csrf_header",
                title="缺少同源写保护头 X-Chuanshu: 1",
                user_hint="写操作必须由本机穿书页面发起",
            )
