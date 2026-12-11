# -*- coding: utf-8 -*-
"""OpenAI 兼容与 Gemini 原生两种生图接口（Banana / Image2 / 中转站）。

配置文件：
  配置/生图接口.json        公共模板（base_url/model 可写，密钥留空）
  配置/生图接口.local.json  本地覆盖（base_url/api_key/model/type，已加入 .gitignore）

支持：
  - 文生图  POST {base_url}/images/generations
  - 图生图  POST {base_url}/images/edits（multipart）
  - 部分中转站把参考图放在 generations 的 image 字段里，可把 edit_mode 设为 generations
  - type=gemini：POST {base_url}/v1beta/models/{model}:generateContent，
    尺寸折算成 aspectRatio + 1K/2K（4K 会被部分中转站直接断连）

命令行：
  python src/art_api.py --list
  python src/art_api.py --provider banana --prompt "测试" --out 记录/api-test.png
  python src/art_api.py --provider banana --prompt "换成动漫风格" --reference 输出/书/assets/x.webp --out 记录/api-ref.png
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

try:
    from PIL import Image
except ModuleNotFoundError as exc:
    if exc.name != "PIL":
        raise
    Image = None

import config


class ApiError(ValueError):
    """API 生图失败，错误信息可直接展示给用户。"""


CONFIG_PATH = config.PROJECT_DIR / "配置" / "生图接口.json"
LOCAL_PATH = config.PROJECT_DIR / "配置" / "生图接口.local.json"


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as error:                       # noqa: BLE001
        raise ApiError(f"读取 {path} 失败：{error}") from error


def load_config() -> dict:
    """合并公共模板与本地覆盖，返回 providers 字典。"""
    base = _read_json(CONFIG_PATH)
    local = _read_json(LOCAL_PATH)
    providers = base.get("providers") or {}
    for name, override in (local.get("providers") or {}).items():
        providers.setdefault(name, {}).update(override or {})
    return providers


def provider_config(name: str) -> dict:
    provider = (load_config() or {}).get(name)
    if not isinstance(provider, dict):
        raise ApiError(f"未配置生图接口 {name}，请检查 配置/生图接口.local.json")
    base_url = (provider.get("base_url") or os.environ.get(provider.get("base_url_env", ""), "")).strip()
    api_key = (provider.get("api_key") or os.environ.get(provider.get("key_env", ""), "")).strip()
    model = (provider.get("model") or "").strip()
    if not base_url:
        raise ApiError(f"{name} 未配置 base_url，请在 配置/生图接口.local.json 填写")
    if not api_key:
        raise ApiError(f"{name} 未配置 api_key，请在 配置/生图接口.local.json 填写")
    if not model:
        raise ApiError(f"{name} 未配置 model，请在 配置/生图接口.local.json 填写")
    return {**provider, "base_url": base_url, "api_key": api_key, "model": model}


def configured(name: str) -> bool:
    try:
        provider_config(name)
        return True
    except ApiError:
        return False


def describe(name: str) -> dict:
    provider = (load_config() or {}).get(name) or {}
    try:
        provider_config(name)
        return {"id": name, "label": provider.get("label") or name, "configured": True, "reason": ""}
    except ApiError as error:
        return {"id": name, "label": provider.get("label") or name, "configured": False, "reason": str(error)}


def provider_status() -> dict:
    """设置页用：返回脱敏状态，不暴露密钥明文。"""
    rows = {}
    for name, provider in (load_config() or {}).items():
        if not isinstance(provider, dict):
            continue
        key = (provider.get("api_key") or os.environ.get(provider.get("key_env", ""), "")).strip()
        rows[name] = {
            "id": name,
            "label": provider.get("label") or name,
            "base_url": provider.get("base_url") or "",
            "model": provider.get("model") or "",
            "type": provider.get("type") or "openai",
            "keySet": bool(key),
            "configured": configured(name),
            "reason": describe(name)["reason"],
        }
    return rows


def save_provider(name: str, *, base_url: str | None = None, api_key: str | None = None,
                  model: str | None = None, type_: str | None = None) -> dict:
    """写 配置/生图接口.local.json；api_key 传空表示保留已存的密钥。"""
    local = _read_json(LOCAL_PATH) or {"schema_version": 1, "providers": {}}
    providers = local.setdefault("providers", {})
    row = providers.setdefault(name, {})
    if base_url is not None:
        row["base_url"] = str(base_url).strip()
    if api_key:
        row["api_key"] = str(api_key).strip()
    if model is not None:
        row["model"] = str(model).strip()
    if type_:
        row["type"] = str(type_).strip()
    LOCAL_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = LOCAL_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(local, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(LOCAL_PATH)
    return provider_status()[name]


def list_models(name: str) -> list:
    """请求中转站 GET /v1/models，返回可选模型清单。"""
    provider = provider_config(name)
    base = provider["base_url"].rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"
    request = urllib.request.Request(base + "/models", headers=_headers(provider))
    try:
        with urllib.request.urlopen(request, timeout=float(provider.get("timeout") or 30)) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raise _http_error(error) from error
    except (urllib.error.URLError, ValueError) as error:
        raise ApiError(f"读取模型列表失败：{error}") from error
    rows = data.get("data") if isinstance(data, dict) else None
    return [{"id": row["id"], "endpoints": row.get("supported_endpoint_types") or []}
            for row in rows or [] if isinstance(row, dict) and row.get("id")]


def _endpoint(base_url: str, path: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/images/generations") or base.endswith("/images/edits"):
        base = base.rsplit("/images/", 1)[0]
    if not base.endswith("/v1"):
        base += "/v1"
    return base + path


def _headers(provider: dict) -> dict:
    header = provider.get("auth_header") or "Authorization"
    prefix = provider.get("auth_prefix", "Bearer ")
    return {header: prefix + provider["api_key"], "Accept": "application/json"}


def _http_error(error: urllib.error.HTTPError) -> ApiError:
    try:
        body = error.read().decode("utf-8", "ignore")[:600]
    except Exception:                                # noqa: BLE001
        body = ""
    return ApiError(f"生图接口返回 HTTP {error.code}：{body or error.reason}")


def _request_json(url: str, payload: dict, provider: dict, timeout: float) -> dict:
    request = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), method="POST",
        headers={**_headers(provider), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raise _http_error(error) from error
    except urllib.error.URLError as error:
        raise ApiError(f"无法连接生图接口：{error.reason}") from error
    except json.JSONDecodeError as error:
        raise ApiError("生图接口返回的不是 JSON") from error


def _multipart(fields: dict, files: dict) -> tuple[str, bytes]:
    boundary = "----NovelLibrary" + uuid.uuid4().hex
    body = io.BytesIO()
    for key, value in fields.items():
        body.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode("utf-8"))
    for key, (filename, content, content_type) in files.items():
        body.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"; filename=\"{filename}\"\r\n"
                   f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
        body.write(content)
        body.write(b"\r\n")
    body.write(f"--{boundary}--\r\n".encode("utf-8"))
    return boundary, body.getvalue()


def _request_multipart(url: str, fields: dict, files: dict, provider: dict, timeout: float) -> dict:
    boundary, body = _multipart(fields, files)
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={**_headers(provider), "Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raise _http_error(error) from error
    except urllib.error.URLError as error:
        raise ApiError(f"无法连接生图接口：{error.reason}") from error
    except json.JSONDecodeError as error:
        raise ApiError("生图接口返回的不是 JSON") from error


def _reference_png(path) -> bytes:
    try:
        with Image.open(path) as source:
            buffer = io.BytesIO()
            source.convert("RGB").save(buffer, format="PNG")
            return buffer.getvalue()
    except Exception as error:                       # noqa: BLE001
        raise ApiError(f"参考图读取失败：{error}") from error


def _decode_image(payload: dict, timeout: float) -> Image.Image:
    items = payload.get("data")
    if items is None:
        items = payload.get("images")
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list) or not items:
        raise ApiError("生图接口没有返回图片：" + json.dumps(payload, ensure_ascii=False)[:300])
    item = items[0]
    raw = None
    if isinstance(item, str):
        if item.startswith("http://") or item.startswith("https://"):
            with urllib.request.urlopen(item, timeout=timeout) as response:
                raw = response.read()
        else:
            raw = base64.b64decode(item)
    elif isinstance(item, dict):
        if item.get("b64_json"):
            raw = base64.b64decode(item["b64_json"])
        elif item.get("url"):
            with urllib.request.urlopen(item["url"], timeout=timeout) as response:
                raw = response.read()
    if not raw:
        raise ApiError("生图接口返回格式不支持：缺少 b64_json/url")
    try:
        return Image.open(io.BytesIO(raw)).convert("RGBA")
    except Exception as error:                       # noqa: BLE001
        raise ApiError(f"生图接口返回的不是有效图片：{error}") from error


def api_size(gen) -> str:
    """把目标画幅吸附到 OpenAI 图片接口常见的三档尺寸。"""
    width, height = (int(gen[0]), int(gen[1])) if isinstance(gen, (list, tuple)) else (1024, 1536)
    if abs(width - height) / max(width, height) < 0.15:
        return "1024x1024"
    return "1536x1024" if width > height else "1024x1536"


GEMINI_RATIOS = ((1, 1), (2, 3), (3, 2), (3, 4), (4, 3),
                 (4, 5), (5, 4), (9, 16), (16, 9), (21, 9))


def _gemini_base(base_url: str) -> str:
    base = base_url.rstrip("/")
    for suffix in ("/v1beta", "/v1"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def _gemini_config(size) -> tuple[str, str]:
    """把 WxH 或画幅列表折算成 Gemini 的 aspectRatio 与 1K/2K。

    4K 在部分中转站会被网关直接断连，所以短边超过 1400 也只升到 2K。
    """
    if isinstance(size, (list, tuple)):
        width, height = int(size[0]), int(size[1])
    else:
        match = re.match(r"\s*(\d+)\s*[xX×]\s*(\d+)\s*", str(size or ""))
        width, height = (int(match.group(1)), int(match.group(2))) if match else (1024, 1536)
    ratio = width / height
    side = min(GEMINI_RATIOS, key=lambda pair: abs(pair[0] / pair[1] - ratio))
    return f"{side[0]}:{side[1]}", "1K" if min(width, height) <= 1400 else "2K"


def _generate_gemini(provider: dict, prompt: str, *, size, reference_path, timeout) -> Image.Image:
    timeout = float(timeout or provider.get("timeout") or 300)
    ratio, image_size = _gemini_config(size or provider.get("default_size") or "1024x1536")
    parts = []
    if reference_path:
        if not provider.get("supports_edit", True):
            raise ApiError("当前生图接口未开启参考图支持")
        reference = _reference_png(reference_path)
        parts.append({"inline_data": {"mime_type": "image/png",
                                      "data": base64.b64encode(reference).decode("ascii")}})
    parts.append({"text": prompt})
    payload = {"contents": [{"parts": parts}],
               "generationConfig": {"responseModalities": ["TEXT", "IMAGE"],
                                    "imageConfig": {"aspectRatio": ratio, "imageSize": image_size}}}
    url = f"{_gemini_base(provider['base_url'])}/v1beta/models/{provider['model']}:generateContent"
    data = _request_json(url, payload, provider, timeout)
    for candidate in data.get("candidates") or []:
        for part in ((candidate.get("content") or {}).get("parts") or []):
            inline = part.get("inlineData") or part.get("inline_data")
            if not (inline or {}).get("data"):
                continue
            try:
                return Image.open(io.BytesIO(base64.b64decode(inline["data"]))).convert("RGBA")
            except Exception as error:                # noqa: BLE001
                raise ApiError(f"生图接口返回的不是有效图片：{error}") from error
    raise ApiError("生图接口没有返回图片")


def generate(provider_name: str, prompt: str, *, size: str | None = None,
             reference_path=None, timeout: float | None = None) -> Image.Image:
    if Image is None:
        raise ApiError("生图需要 Pillow，请在运行本程序的 Python 环境安装 Pillow。")
    provider = provider_config(provider_name)
    if provider.get("type") == "gemini":
        return _generate_gemini(provider, prompt, size=size,
                                reference_path=reference_path, timeout=timeout)
    timeout = float(timeout or provider.get("timeout") or 300)
    size = size or provider.get("default_size") or "1024x1536"
    if not isinstance(size, str):
        size = api_size(size)
    if reference_path:
        if not provider.get("supports_edit", True):
            raise ApiError(f"{provider_name} 未开启参考图支持")
        reference = _reference_png(reference_path)
        if provider.get("edit_mode", "edits") == "generations":
            payload = {"model": provider["model"], "prompt": prompt, "size": size, "n": 1,
                       "response_format": "b64_json",
                       "image": "data:image/png;base64," + base64.b64encode(reference).decode("ascii")}
            data = _request_json(_endpoint(provider["base_url"], "/images/generations"), payload, provider, timeout)
            return _decode_image(data, timeout)
        fields = {"model": provider["model"], "prompt": prompt, "size": size,
                  "n": "1", "response_format": "b64_json"}
        files = {"image": ("reference.png", reference, "image/png")}
        data = _request_multipart(_endpoint(provider["base_url"], "/images/edits"), fields, files, provider, timeout)
        return _decode_image(data, timeout)
    payload = {"model": provider["model"], "prompt": prompt, "size": size,
               "n": 1, "response_format": "b64_json"}
    data = _request_json(_endpoint(provider["base_url"], "/images/generations"), payload, provider, timeout)
    return _decode_image(data, timeout)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="OpenAI 兼容生图接口")
    parser.add_argument("--list", action="store_true", help="查看已配置的接口")
    parser.add_argument("--provider", default="", help="banana / image2")
    parser.add_argument("--prompt", default="", help="提示词")
    parser.add_argument("--out", default="", help="输出图片路径")
    parser.add_argument("--reference", default="", help="参考图路径（图生图）")
    parser.add_argument("--size", default="", help="如 1024x1536；不填用接口默认")
    args = parser.parse_args(argv)
    if args.list:
        for name in sorted(load_config()):
            row = describe(name)
            print(("OK  " if row["configured"] else "缺失 ") + f"{name} · {row['label']} {row['reason']}")
        return 0
    if not args.provider or not args.prompt or not args.out:
        parser.error("需要 --provider、--prompt、--out")
    try:
        image = generate(args.provider, args.prompt, size=args.size or None,
                         reference_path=args.reference or None)
    except ApiError as error:
        print(error, file=sys.stderr)
        return 2
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    image.save(out)
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
