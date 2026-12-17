"""Parse standard ComfyUI API JSON graphs, resolve Hugging Face weights, and build Studio bundles."""

from __future__ import annotations

import copy
import json
import math
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx

from .manifest import _DANGEROUS, _connected, validate_manifest

DEFAULT_COMFYUI_COMMIT = "2c75dc1b379a59e0880619d029607af5169a62ef"
_ACE_COMFYUI_COMMIT = "eb65f84b8e01960a441a43ddd6b695ff02c5c2b8"

_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_REPO_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GITHUB_REPO_RE = re.compile(r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_DIR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_KEY_SLUG_RE = re.compile(r"[^a-z0-9-]+")
_WEIGHT_EXTS = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".sft")

_WEIGHT_LOADERS: dict[str, list[tuple[str, str]]] = {
    "CheckpointLoaderSimple": [("ckpt_name", "checkpoints")],
    "CheckpointLoader": [("ckpt_name", "checkpoints")],
    "UNETLoader": [("unet_name", "diffusion_models")],
    "UnetLoaderGGUF": [("unet_name", "diffusion_models")],
    "DiffusionModelLoader": [("model_name", "diffusion_models")],
    "CLIPLoader": [("clip_name", "text_encoders")],
    "CLIPLoaderGGUF": [("clip_name", "text_encoders")],
    "DualCLIPLoader": [("clip_name1", "text_encoders"), ("clip_name2", "text_encoders")],
    "DualCLIPLoaderGGUF": [("clip_name1", "text_encoders"), ("clip_name2", "text_encoders")],
    "TripleCLIPLoader": [
        ("clip_name1", "text_encoders"),
        ("clip_name2", "text_encoders"),
        ("clip_name3", "text_encoders"),
    ],
    "QuadrupleCLIPLoader": [
        ("clip_name1", "text_encoders"),
        ("clip_name2", "text_encoders"),
        ("clip_name3", "text_encoders"),
        ("clip_name4", "text_encoders"),
    ],
    "CLIPVisionLoader": [("clip_name", "clip_vision")],
    "VAELoader": [("vae_name", "vae")],
    "LoraLoader": [("lora_name", "loras")],
    "LoraLoaderModelOnly": [("lora_name", "loras")],
    "ControlNetLoader": [("control_net_name", "controlnet")],
    "UpscaleModelLoader": [("model_name", "upscale_models")],
    "StyleModelLoader": [("style_model_name", "style_models")],
    "IPAdapterModelLoader": [("ipadapter_file", "ipadapter")],
    "AudioEncoderLoader": [("audio_encoder_name", "audio_encoders")],
}

_VIDEO_NODE_HINTS = (
    "video",
    "wan",
    "hunyuanvideo",
    "ltxv",
    "cogvideo",
    "minimaxh3",
    "vhs_videocombine",
)

_AUDIO_NODE_HINTS = (
    "acemusic", "acestep", "saveaudio", "vaedecodeaudio", "emptylatentaudio", "loadaudio", "music",
)
_MODALITY_LABELS = {"image": "图片", "video": "视频", "audio": "音乐"}

_PROMPT_NODES = {
    "CLIPTextEncode",
    "CLIPTextEncodeFlux",
    "CLIPTextEncodeSDXL",
    "CLIPTextEncodeSD3",
    "PrimitiveStringMultiline",
    "String",
    "Text Multiline",
}

_SIZE_NODES = {
    "EmptyLatentImage",
    "EmptySD3LatentImage",
    "EmptyFlux2LatentImage",
    "EmptyHunyuanLatentVideo",
    "EmptyLTXVLatentVideo",
    "EmptyMochiLatentVideo",
    "WanImageToVideo",
    "WanFirstLastFrameToVideo",
    "MiniMaxH3ImageToVideo",
    "MiniMaxH3ReferenceToVideo",
}

_SAMPLER_NODES = {
    "SeedNode",
    "KSampler",
    "KSamplerAdvanced",
    "BasicScheduler",
    "RandomNoise",
    "FluxGuidance",
    "CFGGuider",
    "SamplerCustom",
    "SamplerCustomAdvanced",
    "KSamplerSelect",
}


class ComfyImportError(ValueError):
    """Domain validation error surfaced cleanly to the UI."""


def _is_dangerous_class(class_type: str) -> bool:
    compact = class_type.lower().replace("_", "")
    return any(token in compact for token in _DANGEROUS)


def _extract_api_graph(raw: Any) -> dict[str, dict]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise ComfyImportError("JSON 格式无效，请检查内容是否完整") from exc
    if not isinstance(raw, Mapping):
        raise ComfyImportError("工作流 JSON 必须是对象")

    candidate = raw
    if isinstance(raw.get("api_graph"), Mapping):
        candidate = raw["api_graph"]
    elif isinstance(raw.get("prompt"), Mapping):
        candidate = raw["prompt"]
    elif isinstance(raw.get("nodes"), list):
        raise ComfyImportError(
            "检测到这是 ComfyUI 界面布局 JSON（UI Workflow）。请在 ComfyUI 设置中开启 Dev Mode，点击「Save (API Format) / 导出 API 格式」后再导入。"
        )

    graph: dict[str, dict] = {}
    for node_id, node in candidate.items():
        if not isinstance(node, Mapping) or not isinstance(node.get("class_type"), str):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, Mapping):
            continue
        graph[str(node_id)] = {
            "class_type": node["class_type"].strip(),
            "inputs": copy.deepcopy(dict(inputs)),
            **({"_meta": copy.deepcopy(dict(node["_meta"]))} if isinstance(node.get("_meta"), Mapping) else {}),
        }

    if not graph:
        raise ComfyImportError("未在 JSON 中找到有效的 ComfyUI API 节点（需要包含 class_type 和 inputs）")

    for node_id, node in graph.items():
        class_type = node["class_type"]
        if not class_type:
            raise ComfyImportError(f"节点 #{node_id} 缺少 class_type")
        if _is_dangerous_class(class_type):
            raise ComfyImportError(f"安全限制：不允许导入包含危险节点类型的工作流（{class_type}）")
    return graph


def _folder_hint(input_name: str) -> str:
    low = input_name.lower()
    if "ckpt" in low or "checkpoint" in low:
        return "checkpoints"
    if "unet" in low or "diffusion" in low:
        return "diffusion_models"
    if "clip_vision" in low:
        return "clip_vision"
    if "clip" in low or "encoder" in low or "t5" in low:
        return "text_encoders"
    if "vae" in low:
        return "vae"
    if "lora" in low:
        return "loras"
    if "control" in low:
        return "controlnet"
    if "upscale" in low:
        return "upscale_models"
    return "checkpoints"


def _detect_negative_nodes(graph: dict[str, dict]) -> set[str]:
    """Identify prompt/conditioning nodes feeding into a 'negative' input."""
    neg_nodes: set[str] = set()
    queue: list[str] = []
    for node in graph.values():
        neg = node["inputs"].get("negative")
        if _connected(neg):
            src = str(neg[0])
            if src not in neg_nodes:
                neg_nodes.add(src)
                queue.append(src)
    while queue:
        cur = queue.pop(0)
        cur_node = graph.get(cur)
        if not cur_node:
            continue
        for key in ("text", "conditioning", "clip_l", "t5xxl", "string"):
            val = cur_node["inputs"].get(key)
            if _connected(val):
                src = str(val[0])
                if src not in neg_nodes:
                    neg_nodes.add(src)
                    queue.append(src)
    return neg_nodes


_KNOWN_MODEL_SUBDIRS = frozenset({
    "checkpoints",
    "diffusion_models",
    "unet",
    "text_encoders",
    "clip",
    "clip_vision",
    "vae",
    "loras",
    "controlnet",
    "upscale_models",
    "style_models",
    "ipadapter",
    "audio_encoders",
    "latent_upscale_models",
})


def _weight_target(folder: str, clean_name: str) -> str:
    first = clean_name.split("/", 1)[0]
    if "/" in clean_name and first in _KNOWN_MODEL_SUBDIRS:
        return clean_name
    return f"{folder}/{clean_name}"
def _slugify(text: str) -> str:
    slug = _KEY_SLUG_RE.sub("-", text.lower().strip()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return slug[:48] or "custom-workflow"


def _modality(node_types) -> str:
    # Video workflows also decode an audio track.
    for modality, hints in (("video", _VIDEO_NODE_HINTS), ("audio", _AUDIO_NODE_HINTS)):
        if any(hint in ct.lower() for ct in node_types for hint in hints):
            return modality
    return "image"


def _default_commit(node_types) -> str:
    return _ACE_COMFYUI_COMMIT if any("AceMusicFlash" in ct for ct in node_types) else DEFAULT_COMFYUI_COMMIT


def analyze_comfy_api_graph(raw: Any) -> dict:
    """Analyze a standard ComfyUI API JSON graph into suggested weights, parameters, and metadata."""
    graph = _extract_api_graph(raw)
    node_types = sorted({n["class_type"] for n in graph.values()})

    modality = _modality(node_types)
    is_video = modality == "video"

    # 1. Detect model weight files referenced by loader nodes.
    weights_by_target: dict[str, dict] = {}
    for node_id, node in graph.items():
        ct = node["class_type"]
        inputs = node["inputs"]
        pairs = list(_WEIGHT_LOADERS.get(ct, []))
        if not pairs:
            for key, val in inputs.items():
                if isinstance(val, str) and val.lower().endswith(_WEIGHT_EXTS) and ("name" in key.lower() or "file" in key.lower() or "model" in key.lower()):
                    pairs.append((key, _folder_hint(key)))
        for inp_name, folder in pairs:
            val = inputs.get(inp_name)
            if not isinstance(val, str) or not val.strip() or _connected(val):
                continue
            clean_name = val.strip().replace("\\", "/").lstrip("/")
            if ".." in Path(clean_name).parts:
                continue
            target = _weight_target(folder, clean_name)
            if target not in weights_by_target:
                weights_by_target[target] = {
                    "target": target,
                    "filename": Path(clean_name).name,
                    "folder": folder,
                    "node_id": node_id,
                    "class_type": ct,
                    "input_name": inp_name,
                    "source": "huggingface",
                    "repo_id": "",
                    "revision": "",
                    "sha256": "",
                    "size": None,
                }

    # 2. Auto-detect user-facing Creation parameters.
    negative_nodes = _detect_negative_nodes(graph)
    parameters: list[dict] = []
    used_keys: set[str] = set()

    def add_param(
        key: str,
        label: str,
        ptype: str,
        default: Any,
        node_id: str,
        input_name: str,
        *,
        selected: bool = True,
        required: bool = False,
        min_val: float | int | None = None,
        max_val: float | int | None = None,
        step: float | int | None = None,
        description: str = "",
    ) -> None:
        final_key = key
        idx = 2
        while final_key in used_keys:
            final_key = f"{key}_{idx}"
            idx += 1
        used_keys.add(final_key)
        entry: dict[str, Any] = {
            "key": final_key,
            "label": label,
            "type": ptype,
            "default": default,
            "binding": {"node": node_id, "input": input_name},
            "selected": selected,
            "required": required,
            "node_class": graph[node_id]["class_type"],
        }
        if min_val is not None:
            entry["min"] = min_val
        if max_val is not None:
            entry["max"] = max_val
        if step is not None:
            entry["step"] = step
        if description:
            entry["description"] = description
        parameters.append(entry)

    # Official two-stage graphs share primitive inputs between ABC and music encoding.
    music_primitives = set()
    for node_id, node in graph.items():
        if node["class_type"] != "TextEncodeAceMusicFlash":
            continue
        for field, label in (
            ("caption", "音乐风格与编曲描述"), ("lyrics", "歌词"), ("duration", "时长（秒）"),
            ("use_abc", "启用 ABC 乐谱"), ("loop_depth", "循环深度"),
        ):
            target, inp = node_id, field
            val = node["inputs"].get(field)
            if _connected(val):
                primitive = graph.get(str(val[0]))
                if not primitive or primitive["class_type"] not in {"PrimitiveStringMultiline", "PrimitiveFloat"}:
                    continue
                target, inp = str(val[0]), "value"
                music_primitives.add(target)
                val = primitive["inputs"].get(inp)
            if field in {"caption", "lyrics"} and isinstance(val, str):
                add_param(field, label, "string", val, target, inp)
            elif field == "duration" and type(val) in (int, float):
                add_param(field, label, "number", val, target, inp, min_val=0.08, max_val=600, step=0.04)
            elif field == "use_abc" and isinstance(val, bool):
                add_param(field, label, "boolean", val, target, inp)
            elif field == "loop_depth" and type(val) is int:
                add_param(field, label, "integer", val, target, inp, min_val=1, max_val=20, step=1)

    # Prompts first
    for node_id, node in graph.items():
        if node_id in music_primitives:
            continue
        ct = node["class_type"]
        inputs = node["inputs"]
        if ct in _PROMPT_NODES or "textencode" in ct.lower():
            for field in ("text", "t5xxl", "clip_l", "value", "string"):
                val = inputs.get(field)
                if isinstance(val, str) and not _connected(val):
                    is_neg = node_id in negative_nodes or "neg" in str((node.get("_meta") or {}).get("title", "")).lower()
                    add_param(
                        "negative_prompt" if is_neg else "prompt",
                        "反向提示词" if is_neg else "提示词",
                        "string",
                        val,
                        node_id,
                        field,
                        selected=True,
                    )
                    break

    # Reference images (LoadImage)
    image_count = 0
    for node_id, node in graph.items():
        ct = node["class_type"]
        inputs = node["inputs"]
        if ct == "LoadImage" and isinstance(inputs.get("image"), str) and not _connected(inputs.get("image")):
            image_count += 1
            meta_title = str((node.get("_meta") or {}).get("title") or "").strip()
            key = "first_frame" if (is_video and image_count == 1) else (f"ref_{image_count}" if image_count > 1 else "image")
            label = meta_title or ("首帧图" if key == "first_frame" else f"参考图 {image_count}")
            add_param(key, label, "image", "", node_id, "image", selected=True, required=(image_count == 1))

    # Dimensions & video length
    for node_id, node in graph.items():
        ct = node["class_type"]
        inputs = node["inputs"]
        if ct in _SIZE_NODES or ("width" in inputs and "height" in inputs):
            for dim_key, dim_label in (("width", "宽"), ("height", "高")):
                val = inputs.get(dim_key)
                if isinstance(val, int) and not isinstance(val, bool):
                    add_param(dim_key, dim_label, "integer", val, node_id, dim_key, min_val=256, max_val=2048, step=16)
            length_val = inputs.get("length")
            if isinstance(length_val, int) and not isinstance(length_val, bool):
                add_param("length", "帧数", "integer", length_val, node_id, "length", min_val=9, max_val=481, step=4)

    # Sampler / guidance / seed
    for node_id, node in graph.items():
        ct = node["class_type"]
        inputs = node["inputs"]
        if ct not in _SAMPLER_NODES and "sampler" not in ct.lower():
            continue
        if isinstance(inputs.get("steps"), int) and not isinstance(inputs.get("steps"), bool):
            add_param("steps", "采样步数", "integer", inputs["steps"], node_id, "steps", min_val=1, max_val=100, step=1)
        if isinstance(inputs.get("cfg"), (int, float)) and not isinstance(inputs.get("cfg"), bool):
            add_param("cfg", "提示词相关性 (CFG)", "number", float(inputs["cfg"]), node_id, "cfg", min_val=0.0, max_val=20.0, step=0.5)
        if isinstance(inputs.get("guidance"), (int, float)) and not isinstance(inputs.get("guidance"), bool):
            add_param("guidance", "引导强度 (Guidance)", "number", float(inputs["guidance"]), node_id, "guidance", min_val=0.0, max_val=20.0, step=0.5)
        if isinstance(inputs.get("denoise"), (int, float)) and not isinstance(inputs.get("denoise"), bool):
            add_param("denoise", "去噪强度", "number", float(inputs["denoise"]), node_id, "denoise", selected=False, min_val=0.0, max_val=1.0, step=0.05)
        for seed_field in ("seed", "noise_seed"):
            val = inputs.get(seed_field)
            if isinstance(val, int) and not isinstance(val, bool):
                add_param("seed", "随机种子（-1 随机）", "integer", -1, node_id, seed_field, min_val=-1, max_val=2**31 - 1, step=1)
                break

    # Suggest readable title & key from primary diffusion/checkpoint model filename
    primary_weight = next(
        (w for w in weights_by_target.values() if w["folder"] in {"checkpoints", "diffusion_models"}),
        next(iter(weights_by_target.values()), None),
    )
    base_stem = Path(primary_weight["filename"]).stem if primary_weight else "custom-comfy"
    if modality == "audio":
        suggested_key = f"{_slugify(base_stem)[:44].rstrip('-')}-t2m"
    else:
        suffix = ("i" if image_count else "t") + ("2v" if is_video else "2i")
        suggested_key = _slugify(f"{base_stem}-{suffix}")
    suggested_title = f"{base_stem} ({_MODALITY_LABELS[modality]}生成)"

    prefer_l4 = modality in {"video", "audio"} or any(
        "flux" in w["filename"].lower() or "wan" in w["filename"].lower() for w in weights_by_target.values()
    )
    default_gpu = {"variant": "VARIANT_GPU", "accelerator": "L4" if prefer_l4 else "T4", "shape": "SHAPE_STANDARD"}

    return {
        "api_graph": graph,
        "node_count": len(graph),
        "node_types": node_types,
        "modality": modality,
        "suggested_key": suggested_key,
        "suggested_title": suggested_title,
        "default_gpu": default_gpu,
        "comfyui_commit": _default_commit(node_types),
        "weights": list(weights_by_target.values()),
        "parameters": parameters,
    }


def parse_hf_url(url_or_repo: str, filename: str | None = None, revision: str | None = None) -> tuple[str, str, str]:
    """Parse a Hugging Face blob/resolve URL or repo_id+filename into (repo_id, filename, revision)."""
    raw = (url_or_repo or "").strip()
    if not raw:
        raise ComfyImportError("请提供 Hugging Face 文件链接或 repo_id")
    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower()
        if host not in {"huggingface.co", "www.huggingface.co", "hf-mirror.com"}:
            raise ComfyImportError("只允许解析 huggingface.co（或 hf-mirror.com 镜像）的模型链接")
        parts = [unquote(p) for p in parsed.path.strip("/").split("/") if p]
        # /owner/repo/(blob|resolve)/rev/path/to/file.safetensors
        if len(parts) < 5 or parts[2] not in {"blob", "resolve"}:
            raise ComfyImportError(
                "链接格式需指向具体模型文件，例如 https://huggingface.co/owner/repo/blob/main/file.safetensors"
            )
        repo_id = f"{parts[0]}/{parts[1]}"
        rev = revision or parts[3]
        fpath = "/".join(parts[4:])
    else:
        repo_id = raw
        fpath = (filename or "").strip().lstrip("/")
        rev = (revision or "main").strip()
        if not fpath:
            raise ComfyImportError("使用 repo_id 解析时必须提供文件路径 filename")

    if not _REPO_ID_RE.fullmatch(repo_id):
        raise ComfyImportError(f"Hugging Face 仓库名格式无效：{repo_id}")
    if not fpath or ".." in Path(fpath).parts or fpath.startswith("/"):
        raise ComfyImportError("模型文件路径不安全")
    if not rev or "/" in rev:
        raise ComfyImportError("revision 格式无效")
    return repo_id, fpath, rev


def resolve_hf_weight(
    url_or_repo: str,
    filename: str | None = None,
    revision: str | None = None,
    *,
    client: httpx.Client | None = None,
) -> dict:
    """Resolve exact 40-char commit revision, 64-char sha256, size, and license from Hugging Face API."""
    repo_id, fpath, rev = parse_hf_url(url_or_repo, filename, revision)
    owns_client = client is None
    http = client or httpx.Client(timeout=httpx.Timeout(20.0), follow_redirects=True)
    try:
        meta_url = f"https://huggingface.co/api/models/{repo_id}/revision/{rev}"
        meta_resp = http.get(meta_url, headers={"Accept": "application/json"})
        if meta_resp.status_code == 404:
            raise ComfyImportError(f"Hugging Face 上找不到该仓库或分支：{repo_id}@{rev}")
        if meta_resp.status_code >= 400:
            raise ComfyImportError(f"查询 Hugging Face 仓库元数据失败（HTTP {meta_resp.status_code}）")
        meta = meta_resp.json()
        commit_sha = str(meta.get("sha") or "")
        if not _COMMIT_RE.fullmatch(commit_sha):
            raise ComfyImportError("Hugging Face 未返回有效的 40 位 commit SHA")

        card = meta.get("cardData") if isinstance(meta.get("cardData"), Mapping) else {}
        license_raw = card.get("license")
        if isinstance(license_raw, list) and license_raw:
            license_name = str(license_raw[0])
        elif isinstance(license_raw, str) and license_raw.strip():
            license_name = license_raw.strip()
        else:
            tags = meta.get("tags") or []
            lic_tag = next((str(t).removeprefix("license:") for t in tags if isinstance(t, str) and t.startswith("license:")), None)
            license_name = lic_tag or "other"

        paths_url = f"https://huggingface.co/api/models/{repo_id}/paths-info/{commit_sha}"
        paths_resp = http.post(
            paths_url,
            json={"paths": [fpath]},
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )
        if paths_resp.status_code >= 400:
            raise ComfyImportError(f"查询 Hugging Face 文件校验信息失败（HTTP {paths_resp.status_code}）")
        entries = paths_resp.json()
        if not isinstance(entries, list) or not entries or not isinstance(entries[0], Mapping):
            raise ComfyImportError(f"仓库 {repo_id} 中找不到文件：{fpath}")
        entry = entries[0]
        lfs = entry.get("lfs") if isinstance(entry.get("lfs"), Mapping) else {}
        sha256 = str(lfs.get("oid") or entry.get("oid") or "").lower()
        size = int(lfs.get("size") or entry.get("size") or 0)
        if not _SHA256_RE.fullmatch(sha256):
            raise ComfyImportError(
                f"该文件不是 LFS 大文件，Hugging Face 未直接提供 64 位 SHA256（oid={sha256[:16]}）"
            )
        if size <= 0:
            raise ComfyImportError("无法获取有效文件大小")

        return {
            "source": "huggingface",
            "repo_id": repo_id,
            "filename": fpath,
            "revision": commit_sha,
            "sha256": sha256,
            "size": size,
            "license": license_name,
            "source_url": f"https://huggingface.co/{repo_id}",
        }
    except httpx.HTTPError as exc:
        raise ComfyImportError(f"连接 Hugging Face API 失败：{type(exc).__name__}") from exc
    finally:
        if owns_client:
            http.close()


def _save_audio_inputs() -> dict:
    # Validate against the core node's actual branches, independent of the imported values.
    options = []
    for fmt, qualities in (
        ("flac", []), ("mp3", ["V0", "128k", "320k"]), ("opus", ["64k", "96k", "128k", "192k", "320k"]),
    ):
        required = {"quality": ["COMBO", {"options": qualities}]} if qualities else {}
        options.append({"key": fmt, "inputs": {"required": required}})
    return {
        "audio": ["AUDIO"], "filename_prefix": ["STRING"],
        "format": ["COMFY_DYNAMICCOMBO_V3", {"options": options}],
    }


def synthesize_object_info(api_graph: Mapping, parameters: Mapping) -> dict:
    """Build a canonical ComfyUI object_info covering every node, link slot, and parameter binding."""
    # Track highest referenced output slot for each source node class.
    max_slot_by_class: dict[str, int] = {}
    combo_parents = set()
    for node in api_graph.values():
        inputs = node.get("inputs") or {}
        for name, val in inputs.items():
            parent, dot, _ = name.partition(".")
            if dot and isinstance(inputs.get(parent), str):
                combo_parents.add((node["class_type"], parent))
            if _connected(val):
                src_node = api_graph.get(str(val[0]))
                if src_node:
                    src_ct = src_node["class_type"]
                    max_slot_by_class[src_ct] = max(max_slot_by_class.get(src_ct, 0), int(val[1]))

    # Index bound parameter specs by (class_type, input_name).
    bound_specs: dict[tuple[str, str], Mapping] = {}
    for pspec in parameters.values():
        if not isinstance(pspec, Mapping):
            continue
        binding = pspec.get("binding")
        if isinstance(binding, Mapping):
            nid = str(binding.get("node", binding.get("node_id", "")))
            inp = str(binding.get("input", binding.get("input_name", "")))
            node = api_graph.get(nid)
            if node and inp:
                bound_specs[(node["class_type"], inp)] = pspec

    object_info: dict[str, dict] = {}
    for node in api_graph.values():
        ct = node["class_type"]
        entry = object_info.setdefault(
            ct,
            {
                "input": {"required": {}},
                "output": ["*"] * (max_slot_by_class.get(ct, 0) + 1),
            },
        )
        req = entry["input"]["required"]
        if ct == "SaveAudioAdvanced":
            req.update(_save_audio_inputs())
            continue
        for inp_name, val in (node.get("inputs") or {}).items():
            parent, _, child = inp_name.partition(".")
            if (ct, parent) in combo_parents:
                # Merge observed branches across nodes of the same class.
                options = req.setdefault(parent, ["COMFY_DYNAMICCOMBO_V3", {"options": []}])[1]["options"]
                key = node["inputs"].get(parent)
                branch = next((opt for opt in options if opt["key"] == key), None)
                if branch is None:
                    branch = {"key": key, "inputs": {"required": {}}}
                    options.append(branch)
                if child:
                    kind = {str: "STRING", float: "FLOAT", int: "INT", bool: "BOOLEAN"}.get(type(val), "ANY")
                    branch["inputs"]["required"][child] = [kind]
                continue
            if inp_name in req:
                continue
            if _connected(val):
                req[inp_name] = ["ANY"]
                continue
            pspec = bound_specs.get((ct, inp_name))
            if pspec is not None:
                ptype = str(pspec.get("type", "string")).lower()
                if ptype == "integer":
                    opts = {k: pspec[k] for k in ("min", "max", "step", "default") if k in pspec}
                    req[inp_name] = ["INT", opts] if opts else ["INT"]
                elif ptype == "number":
                    opts = {k: pspec[k] for k in ("min", "max", "step", "default") if k in pspec}
                    req[inp_name] = ["FLOAT", opts] if opts else ["FLOAT"]
                elif ptype == "boolean":
                    req[inp_name] = ["BOOLEAN"]
                elif ptype in {"image", "video", "audio"}:
                    req[inp_name] = [ptype.upper()]
                elif ptype == "enum":
                    choices = pspec.get("choices") or pspec.get("enum") or pspec.get("options") or []
                    vals = [
                        (c["value"] if isinstance(c, Mapping) and "value" in c else c)
                        for c in choices
                    ]
                    req[inp_name] = [vals] if vals else ["STRING"]
                else:
                    req[inp_name] = ["STRING"]
            else:
                if isinstance(val, bool):
                    req[inp_name] = ["BOOLEAN"]
                elif isinstance(val, int):
                    req[inp_name] = ["INT"]
                elif isinstance(val, float):
                    req[inp_name] = ["FLOAT"]
                elif isinstance(val, str):
                    req[inp_name] = ["STRING"]
                elif isinstance(val, list):
                    req[inp_name] = ["ARRAY"]
                elif isinstance(val, dict):
                    req[inp_name] = ["OBJECT"]
                else:
                    req[inp_name] = ["ANY"]
    return object_info


def validate_custom_node_entries(items: Any) -> list[dict]:
    """Validate GitHub-pinned custom_nodes for safe admin import."""
    if not items:
        return []
    if not isinstance(items, list):
        raise ComfyImportError("custom_nodes 必须是列表")
    cleaned: list[dict] = []
    seen_dirs: set[str] = set()
    for item in items:
        if not isinstance(item, Mapping):
            raise ComfyImportError("custom_nodes 每一项必须是对象")
        repo = str(item.get("repo") or "").strip().rstrip("/")
        if repo.endswith(".git"):
            repo = repo[:-4]
        commit = str(item.get("commit") or "").strip()
        directory = str(item.get("dir") or "").strip() or (repo.rsplit("/", 1)[-1] if "/" in repo else "")
        if not _GITHUB_REPO_RE.fullmatch(repo):
            raise ComfyImportError(f"自定义节点仅支持 https://github.com/<owner>/<repo> 仓库：{repo}")
        if not _COMMIT_RE.fullmatch(commit):
            raise ComfyImportError(f"自定义节点 {directory} 必须锁定 40 位 Git commit SHA")
        if not _SAFE_DIR_RE.fullmatch(directory):
            raise ComfyImportError(f"自定义节点目录名不安全：{directory}")
        if directory in seen_dirs:
            raise ComfyImportError(f"重复的自定义节点目录名：{directory}")
        seen_dirs.add(directory)
        cleaned.append(
            {
                "repo": repo,
                "commit": commit.lower(),
                "dir": directory,
                **({"install_requirements": True} if item.get("install_requirements") is True else {}),
            }
        )
    return cleaned


def build_comfy_bundle(payload: Mapping) -> tuple[dict, dict]:
    """Build a validated (model_spec, workflow_bundle) pair from the guided ComfyUI importer payload."""
    if not isinstance(payload, Mapping):
        raise ComfyImportError("导入请求体必须是对象")
    api_graph = _extract_api_graph(payload.get("api_graph"))
    workflow_key = _slugify(str(payload.get("workflow_key") or ""))
    if not workflow_key or workflow_key == "demo-mock":
        raise ComfyImportError("请提供合法的 workflow_key（不能为 demo-mock）")
    model_id = _slugify(str(payload.get("model_id") or workflow_key))
    title = str(payload.get("title") or workflow_key).strip()[:120]
    description = str(payload.get("description") or "").strip()[:600]
    version = str(payload.get("version") or "1.0.0").strip()
    node_types = {node["class_type"] for node in api_graph.values()}
    modality = str(payload.get("modality") or _modality(node_types)).lower()
    if modality not in _MODALITY_LABELS:
        raise ComfyImportError("不支持的工作流模态")

    comfy_commit = str(payload.get("comfyui_commit") or _default_commit(node_types)).strip()
    if not _COMMIT_RE.fullmatch(comfy_commit):
        raise ComfyImportError("comfyui_commit 必须是 40 位 Git commit SHA")

    custom_nodes = validate_custom_node_entries(payload.get("custom_nodes") or [])

    raw_weights = payload.get("weights") or []
    if not isinstance(raw_weights, list) or not raw_weights:
        raise ComfyImportError("请至少配置 1 个模型权重文件（支持粘贴 Hugging Face 链接自动解析或填写 Drive 文件 ID）")
    weight_files: list[dict] = []
    first_hf: dict | None = None
    total_bytes = 0
    for item in raw_weights:
        if not isinstance(item, Mapping):
            raise ComfyImportError("权重条目必须是对象")
        source = str(item.get("source") or "huggingface").strip().lower()
        target = str(item.get("target") or "").strip().replace("\\", "/").lstrip("/")
        sha256 = str(item.get("sha256") or "").strip().lower()
        size = item.get("size")
        if not target or ".." in Path(target).parts:
            raise ComfyImportError(f"权重目标路径无效：{target}")
        if not _SHA256_RE.fullmatch(sha256):
            raise ComfyImportError(f"权重 {target} 缺少有效的 64 位 SHA256（请先点击「解析」或填入 SHA256）")
        if source == "drive":
            drive_file_id = str(item.get("drive_file_id") or "").strip()
            if not drive_file_id:
                raise ComfyImportError(f"Drive 权重 {target} 缺少 drive_file_id")
            if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
                raise ComfyImportError(f"Drive 权重 {target} 必须提供正整数 size（字节）")
            total_bytes += size
            weight_files.append(
                {
                    "source": "drive",
                    "drive_file_id": drive_file_id,
                    "target": target,
                    "sha256": sha256,
                    "size": size,
                }
            )
        elif source == "huggingface":
            repo_id = str(item.get("repo_id") or "").strip()
            filename = str(item.get("filename") or "").strip().lstrip("/")
            revision = str(item.get("revision") or "").strip()
            if not _REPO_ID_RE.fullmatch(repo_id):
                raise ComfyImportError(f"权重 {target} 的 Hugging Face repo_id 无效：{repo_id}")
            if not filename or ".." in Path(filename).parts:
                raise ComfyImportError(f"权重 {target} 的 filename 无效")
            if not _COMMIT_RE.fullmatch(revision):
                raise ComfyImportError(f"权重 {target} 缺少 40 位 revision（请点击「解析」）")
            size_int = int(size) if isinstance(size, int) and not isinstance(size, bool) and size > 0 else None
            if size_int:
                total_bytes += size_int
            entry = {
                "repo_id": repo_id,
                "filename": filename,
                "revision": revision,
                "sha256": sha256,
                "target": target,
                **({"size": size_int} if size_int is not None else {}),
            }
            weight_files.append(entry)
            if first_hf is None:
                first_hf = entry
        else:
            raise ComfyImportError(f"不支持的权重来源：{source}")

    # Build parameters map from selected parameters.
    raw_params = payload.get("parameters") or []
    params_dict: dict[str, dict] = {}
    if isinstance(raw_params, Mapping):
        for k, v in raw_params.items():
            if isinstance(v, Mapping):
                params_dict[str(k)] = copy.deepcopy(dict(v))
    elif isinstance(raw_params, list):
        for item in raw_params:
            if not isinstance(item, Mapping):
                continue
            if item.get("selected") is False:
                continue
            key = str(item.get("key") or item.get("name") or "").strip()
            if not key:
                continue
            spec: dict[str, Any] = {
                "type": str(item.get("type") or "string"),
                "label": str(item.get("label") or key),
                "binding": copy.deepcopy(item.get("binding")),
            }
            for opt_key in ("default", "min", "max", "step", "required", "description", "choices", "options", "slot_group"):
                if opt_key not in item or item[opt_key] is None:
                    continue
                if opt_key == "default" and str(spec["type"]).lower() == "image" and str(item[opt_key]).strip() == "":
                    continue
                spec[opt_key] = copy.deepcopy(item[opt_key])
            params_dict[key] = spec

    if not params_dict:
        # Guarantee at least one valid parameter so manifest validation passes even for fixed graphs.
        for node_id, node in api_graph.items():
            for inp_name, val in node["inputs"].items():
                if not _connected(val) and isinstance(val, (str, int, float)) and not isinstance(val, bool):
                    ptype = "string" if isinstance(val, str) else ("integer" if isinstance(val, int) else "number")
                    params_dict[inp_name] = {
                        "type": ptype,
                        "label": inp_name,
                        "default": val,
                        "binding": {"node": node_id, "input": inp_name},
                    }
                    break
            if params_dict:
                break
    if not params_dict:
        raise ComfyImportError("工作流中未找到任何可绑定的非连线输入参数，请至少勾选 1 个参数")

    raw_spec = payload.get("compute_spec") if isinstance(payload.get("compute_spec"), Mapping) else {}
    accel = str(raw_spec.get("accelerator") or ("T4" if modality == "image" else "L4")).upper()
    shape = str(raw_spec.get("shape") or "SHAPE_STANDARD").upper()
    compute_spec = {
        "variant": "VARIANT_GPU",
        "accelerator": accel if accel in {"T4", "L4", "A100", "H100", "V100"} else "T4",
        "shape": shape if shape in {"SHAPE_STANDARD", "SHAPE_HIGHMEM"} else "SHAPE_STANDARD",
    }

    max_runtime = payload.get("max_runtime_minutes")
    default_runtime = 30 if modality == "image" else 60
    try:
        max_runtime_int = max(5, min(240, int(max_runtime))) if max_runtime is not None else default_runtime
    except (TypeError, ValueError):
        max_runtime_int = default_runtime

    object_info = synthesize_object_info(api_graph, params_dict)
    manifest = {
        "manifest_version": 1,
        "workflow_key": workflow_key,
        "model_id": model_id,
        "version": version,
        "title": title,
        "description": description or f"从 ComfyUI API JSON 导入的{_MODALITY_LABELS[modality]}工作流。",
        "modality": modality,
        "executor": "comfyui",
        "compute_spec": compute_spec,
        "max_runtime_minutes": max_runtime_int,
        "parameters": params_dict,
        "dependencies": {
            "comfyui_commit": comfy_commit,
            "custom_nodes": custom_nodes,
            "weight_files": weight_files,
        },
    }
    try:
        validated_manifest = validate_manifest(manifest, api_graph, object_info)
    except ValueError as exc:
        raise ComfyImportError(f"工作流校验未通过：{exc}") from exc

    weights_gb = round(max(1.0, total_bytes / (1024**3)), 1) if total_bytes else 8.0
    source_url = str(payload.get("source_url") or "").strip()
    if not source_url and first_hf:
        source_url = f"https://huggingface.co/{first_hf['repo_id']}"
    if not source_url:
        source_url = "https://github.com/comfyanonymous/ComfyUI"
    model_revision = (first_hf["revision"] if first_hf else comfy_commit)
    license_name = str(payload.get("license") or "other").strip() or "other"
    min_vram = 24 if accel == "L4" else (40 if accel in {"A100", "H100"} else 16)
    min_ram = 50 if shape == "SHAPE_HIGHMEM" else (32 if accel == "L4" else 16)

    model_spec = {
        "model_id": model_id,
        "display_name": title,
        "name": title,
        "source": source_url,
        "revision": model_revision,
        "license": license_name,
        "modality": modality,
        "resource_profile": {
            "weights_gb": weights_gb,
            "disk_gb": math.ceil(weights_gb * 1.2 + 4),
            "min_vram_gb": min_vram,
            "min_ram_gb": min_ram,
        },
        "description": description or f"用户导入模型（{title}）",
    }
    workflow_bundle = {
        "workflow_key": workflow_key,
        "model_id": model_id,
        "manifest": validated_manifest,
        "api_graph": api_graph,
        "object_info": object_info,
        "editable_graph": copy.deepcopy(api_graph),
    }
    return model_spec, workflow_bundle
