"""ComfyUI 阶段已冻结：仅保留节点占位符注入与 /free 显存回收工具，禁止 Pillow 几何色块兜底生图."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import pathlib
from typing import Any
import urllib.request

from ..storage.blobs import BlobStore
from ..storage.db import Db
from ..storage.extensions import ExtensionManager


def inject_comfy_workflow_bindings(
    workflow: dict[str, Any],
    binding: dict[str, Any],
    positive_prompt: str,
    width: int = 832,
    height: int = 1216,
    seed: int = 20261217,
    ref_image: str | None = None,
) -> dict[str, Any]:
    """AC-08：不依赖节点 class_type，纯按 `node_id.inputs.key` 路径注入正向提示词、宽高、种子与参考图."""
    wf = copy.deepcopy(workflow)

    def _set_path(path_expr: str, value: Any) -> None:
        if not path_expr:
            return
        parts = path_expr.split(".")
        if len(parts) != 3 or parts[1] != "inputs":
            return
        nid, _, field = parts
        if nid in wf and isinstance(wf[nid], dict):
            inputs = wf[nid].setdefault("inputs", {})
            inputs[field] = value

    _set_path(str(binding.get("prompt_node", "")), positive_prompt)
    _set_path(str(binding.get("seed_node", "")), int(seed))
    if ref_image and binding.get("ref_node"):
        _set_path(str(binding["ref_node"]), ref_image)

    size_expr = str(binding.get("size_node", ""))
    if size_expr:
        parts = size_expr.split(".")
        if len(parts) == 3 and parts[1] == "inputs" and parts[0] in wf:
            nid = parts[0]
            wh_fields = parts[2].split("/")
            inputs = wf[nid].setdefault("inputs", {})
            if len(wh_fields) == 2:
                inputs[wh_fields[0]] = int(width)
                inputs[wh_fields[1]] = int(height)
            else:
                inputs[parts[2]] = int(width)
    return wf


class ComfyArtClient:
    def __init__(self, db: Db, blobs: BlobStore, exts: ExtensionManager, root_dir: pathlib.Path) -> None:
        self.db = db
        self.blobs = blobs
        self.exts = exts
        self.root_dir = root_dir
        self.free_calls_count = 0

    def get_base_url(self) -> str:
        cfg_file = self.root_dir / "配置/comfy_bindings.json"
        if cfg_file.exists():
            try:
                return str(json.loads(cfg_file.read_text(encoding="utf-8")).get("base_url", "127.0.0.1:8188"))
            except Exception:
                pass
        return "127.0.0.1:8188"

    def is_online(self) -> bool:
        try:
            url = f"http://{self.get_base_url()}/system_stats"
            with urllib.request.urlopen(url, timeout=0.5) as resp:
                return resp.status == 200
        except Exception:
            return False

    def free_vram(self) -> bool:
        """AC-06：生图波次结束或释放全部显存时调用 ComfyUI POST /free 卸载 SD 权重."""
        self.free_calls_count += 1
        try:
            url = f"http://{self.get_base_url()}/free"
            data = json.dumps({"unload_models": True, "free_memory": True}).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                return resp.status < 400
        except Exception:
            return False

    def generate_slot_asset(
        self,
        work_id: str,
        slot_key: str,
        entity_id: str | None = None,
    ) -> dict[str, Any]:
        """生图阶段已冻结：不再渲染 Pillow 几何色块占位图，也不再产出无意义 WebP 文件."""
        raise RuntimeError("art_stage_frozen: 生图阶段已冻结，仅保留角色外貌文字设定（appearance_text）")
