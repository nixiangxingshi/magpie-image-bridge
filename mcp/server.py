#!/usr/bin/env python3
"""Standalone multi-agent stdio MCP server for Magpie image & video routing groups.

Pure Python standard library (zero pip installs).
- UTF-8 binary stdin/stdout I/O (avoids Windows cp936 surrogate errors).
- Explicit User-Agent header (avoids Cloudflare Error 1010).
- Reads endpoint/key from MAGPIE_BASE_URL / MAGPIE_API_KEY env vars or falls back
  to `~/.config/magpie/providers.json` (MAGPIE_PROVIDER_ID, default `nas`).
- Smooth weighted round-robin (SWRR) persisted in `rotation-state.json`.
- Same-group rotate retry, optional parameter downgrade on HTTP 400/422,
  180s temporary cooldown, and full OpenAI Videos API MP4 auto-download.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime
from pathlib import Path
from typing import Any

SERVER_NAME = "magpie-image-bridge"
SERVER_VERSION = "1.1.0"
TOOL_GENERATE = "generate_magpie_image"
TOOL_LIST = "list_magpie_image_models"
TOOL_VIDEO_GENERATE = "generate_magpie_video"
TOOL_VIDEO_LIST = "list_magpie_video_models"
TOOL_RESULT = "magpie_image_result"

POLL_SECONDS = 25
VIDEO_POLL_INTERVAL = 5
VIDEO_MAX_WAIT = 600
COOLDOWN_SECONDS = 180
SAME_GROUP_EXTRA_RETRIES = 2
MAX_N = 4
REQUEST_TIMEOUT_SECONDS = 600

HERE = Path(__file__).resolve().parent
MODELS_CONFIG = Path(os.environ.get("MAGPIE_MODELS_CONFIG") or (HERE / "models.json"))
MODELS_FALLBACK = HERE / "models.example.json"
ROTATION_STATE = Path(os.environ.get("MAGPIE_ROTATION_STATE") or (HERE / "rotation-state.json"))
PROVIDERS_CONFIG = Path(os.environ.get("MAGPIE_PROVIDERS_CONFIG") or (Path.home() / ".config" / "magpie" / "providers.json"))

executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="magpie-media")
pending_lock = threading.Lock()
pending: dict[str, Future[dict[str, Any]]] = {}

rotation_lock = threading.Lock()
cooldown_lock = threading.Lock()
cooldowns: dict[str, tuple[float, str]] = {}


def fail(message: str) -> RuntimeError:
    return RuntimeError(message)


def load_models_config() -> dict[str, Any]:
    path = MODELS_CONFIG if MODELS_CONFIG.exists() else MODELS_FALLBACK
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("presets"), list):
        raise fail(f"Invalid models config at {path}")
    return data


def resolve_endpoint() -> tuple[str, str]:
    env_url = os.environ.get("MAGPIE_BASE_URL", "").strip()
    env_key = os.environ.get("MAGPIE_API_KEY", "").strip()
    if env_url:
        return env_url.rstrip("/"), env_key
    provider_id = os.environ.get("MAGPIE_PROVIDER_ID", "nas").strip()
    try:
        state = json.loads(PROVIDERS_CONFIG.read_text(encoding="utf-8-sig"))
        row = next((p for p in state.get("providers", []) if p.get("id") == provider_id), None)
        if row:
            base = str(row.get("responses") or row.get("chat") or "").rstrip("/")
            key = str(row.get("key") or env_key)
            if base:
                return base, key
    except (OSError, json.JSONDecodeError):
        pass
    return "http://127.0.0.1:3425/v1", env_key


def get_active_cooldown(target: str) -> tuple[float, str] | None:
    now = time.monotonic()
    with cooldown_lock:
        entry = cooldowns.get(target)
        if not entry:
            return None
        expire, err = entry
        if now >= expire:
            cooldowns.pop(target, None)
            return None
        return expire - now, err


def set_cooldown(target: str, err_summary: str) -> None:
    with cooldown_lock:
        cooldowns[target] = (time.monotonic() + COOLDOWN_SECONDS, err_summary[:240])


def clear_cooldown(target: str) -> None:
    with cooldown_lock:
        cooldowns.pop(target, None)


def _extract_error_detail(raw_body: str) -> str:
    raw_body = raw_body.strip()
    if not raw_body:
        return "empty error response"
    try:
        parsed = json.loads(raw_body)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])
            if isinstance(err, str) and err:
                return err
            if parsed.get("message"):
                return str(parsed["message"])
    except json.JSONDecodeError:
        pass
    return raw_body[:600]


class MagpieHttpError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


def request_json(url: str, key: str, body: dict[str, Any] | None = None, method: str | None = None, timeout: int = REQUEST_TIMEOUT_SECONDS) -> dict[str, Any]:
    headers = {"Accept": "application/json", "User-Agent": f"{SERVER_NAME}/{SERVER_VERSION}"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = None
    http_method = method or ("POST" if body is not None else "GET")
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=http_method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            payload = response.read(64 * 1024 * 1024 + 1)
            if len(payload) > 64 * 1024 * 1024:
                raise fail("JSON response exceeded 64 MB limit.")
            parsed = json.loads(payload.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise fail("Gateway returned a non-object JSON response.")
            return parsed
    except urllib.error.HTTPError as exc:
        try:
            body_text = exc.read(6000).decode("utf-8", "replace")
        except Exception:
            body_text = str(exc)
        raise MagpieHttpError(exc.code, _extract_error_detail(body_text)) from exc
    except urllib.error.URLError as exc:
        raise fail(f"Network error reaching Magpie gateway: {exc.reason}") from exc
    except TimeoutError as exc:
        raise fail(f"Magpie request timed out after {timeout}s.") from exc


def download_binary(url: str, key: str, timeout: int = 300) -> bytes:
    headers = {"User-Agent": f"{SERVER_NAME}/{SERVER_VERSION}"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as response:
        payload = response.read(512 * 1024 * 1024 + 1)
        if len(payload) > 512 * 1024 * 1024:
            raise fail("Downloaded video exceeded 512 MB limit.")
        return payload


def _choices_for(presets: list[Any], extra_groups: list[Any]) -> list[str]:
    preset_ids = [str(p["id"]) for p in presets if isinstance(p, dict) and p.get("id")]
    extras = [str(t) for p in presets if isinstance(p, dict) for t in p.get("targets", []) if isinstance(t, str) and t]
    extras += [str(g["id"] if isinstance(g, dict) else g) for g in extra_groups if g]
    return preset_ids + sorted(set(extras) - set(preset_ids), key=str.casefold)


def build_smooth_schedule(targets: list[str], target_weights: dict[str, Any] | None) -> list[str]:
    if not targets:
        return []
    weights = {t: max(1, int((target_weights or {}).get(t, 1))) for t in targets}
    total = sum(weights.values())
    current = {t: 0 for t in targets}
    schedule: list[str] = []
    for _ in range(total):
        for t in targets:
            current[t] += weights[t]
        best = max(targets, key=lambda t: (current[t], weights[t], -targets.index(t)))
        current[best] -= total
        schedule.append(best)
    return schedule


def pick_target_order(preset_key: str, targets: list[str], target_weights: dict[str, Any] | None) -> tuple[list[str], str]:
    if len(targets) <= 1:
        return list(targets), ""
    schedule = build_smooth_schedule(targets, target_weights)
    with rotation_lock:
        try:
            state = json.loads(ROTATION_STATE.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            state = {}
        cursor = int(state.get(preset_key, 0))
        idx = cursor % len(schedule)
        state[preset_key] = cursor + 1
        try:
            ROTATION_STATE.parent.mkdir(parents=True, exist_ok=True)
            tmp = ROTATION_STATE.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(ROTATION_STATE)
        except OSError:
            pass
    primary = schedule[idx]
    return [primary] + [t for t in targets if t != primary], f"rotation cursor {idx + 1}/{len(schedule)} -> start with {primary}"


def resolve_targets(model: str, presets: list[Any], extra_groups: list[Any], group_prefix: str, list_name: str) -> tuple[str, list[str], dict[str, Any] | None]:
    for p in presets:
        if isinstance(p, dict) and p.get("id") == model:
            targets = [str(t) for t in p.get("targets", []) if isinstance(t, str) and t]
            if not targets:
                raise fail(f"Preset `{model}` has no target groups configured.")
            weights = p.get("target_weights") if isinstance(p.get("target_weights"), dict) else None
            return str(p.get("label") or model), list(dict.fromkeys(targets)), weights
    if model.startswith(group_prefix):
        return model, [model], None
    raise fail(f"Unknown model `{model}`. Call {list_name} to inspect available presets.")


def _encode_image_ref(ref: str) -> str:
    s = ref.strip()
    if s.startswith(("http://", "https://", "data:")):
        return s
    p = Path(s).expanduser()
    if not p.is_file():
        raise fail(f"Image file not found: {s}")
    mime, _ = mimetypes.guess_type(str(p))
    return f"data:{mime or 'image/png'};base64,{base64.b64encode(p.read_bytes()).decode('ascii')}"


def tool_schemas(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    img_presets = cfg.get("presets", [])
    img_extras = cfg.get("extra_groups", [])
    img_enum = _choices_for(img_presets, img_extras)
    vid_presets = cfg.get("video_presets", [])
    vid_extras = cfg.get("video_extra_groups", [])
    vid_enum = _choices_for(vid_presets, vid_extras)

    tools: list[dict[str, Any]] = [
        {
            "name": TOOL_GENERATE,
            "title": "Generate image via Magpie",
            "description": "Generate an image through Magpie image routing groups with SWRR, same-group retry, optional-parameter downgrade, and failover.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "What to draw."},
                    "model": {"type": "string", "enum": img_enum, "default": str(cfg.get("default") or (img_enum[0] if img_enum else "gpt-image-2.6"))},
                    "size": {"type": "string", "description": "Image dimensions or aspect ratio."},
                    "n": {"type": "integer", "minimum": 1, "maximum": MAX_N, "default": 1},
                    "quality": {"type": "string", "description": "Optional quality (auto-dropped on 400/422 retry)."},
                    "background": {"type": "string", "description": "Optional background (auto-dropped on 400/422 retry)."},
                    "path": {"type": "string", "description": "Optional output file or directory."},
                },
                "required": ["prompt"],
            },
        },
        {
            "name": TOOL_LIST,
            "title": "List Magpie image presets and groups",
            "description": "List curated image presets, weighted round-robin shares, extra groups, and active cooldowns.",
            "inputSchema": {"type": "object", "properties": {}},
        },
    ]
    if vid_presets or vid_extras:
        tools.extend([
            {
                "name": TOOL_VIDEO_GENERATE,
                "title": "Generate video via Magpie",
                "description": "Generate a short video (1-15s) through Magpie video routing groups using the OpenAI Videos API with SWRR, failover, and MP4 download.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "prompt": {"type": "string", "description": "Subject, motion, and camera description."},
                        "model": {"type": "string", "enum": vid_enum, "default": str(cfg.get("video_default") or (vid_enum[0] if vid_enum else "seedance-2.5"))},
                        "seconds": {"type": "integer", "minimum": 1, "maximum": 15},
                        "size": {"type": "string", "description": "Aspect ratio (16:9, 9:16, 1:1) or WIDTHxHEIGHT."},
                        "image": {"type": "string", "description": "Optional first frame URL, data URL, or local file path."},
                        "last_frame": {"type": "string", "description": "Optional last frame URL, data URL, or local file path."},
                        "reference_images": {"type": "array", "items": {"type": "string"}},
                        "path": {"type": "string", "description": "Optional output .mp4 file or directory."},
                    },
                    "required": ["prompt"],
                },
            },
            {
                "name": TOOL_VIDEO_LIST,
                "title": "List Magpie video presets and groups",
                "description": "List curated video presets, weighted round-robin shares, and active cooldowns.",
                "inputSchema": {"type": "object", "properties": {}},
            },
        ])
    tools.append({
        "name": TOOL_RESULT,
        "title": "Wait for Magpie image or video job",
        "description": "Wait for an image or video generation started by generate_magpie_image or generate_magpie_video.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "Job id returned by generate_magpie_image or generate_magpie_video."}},
            "required": ["id"],
        },
    })
    return tools


def _format_list(title: str, default_id: str, presets: list[Any], extra_groups: list[Any]) -> str:
    lines = [f"{title} — Default preset: {default_id}", ""]
    for p in presets:
        if isinstance(p, dict) and p.get("id"):
            tw = p.get("target_weights")
            wstr = f" | weights: {', '.join(f'{k}={v}' for k, v in tw.items())}" if isinstance(tw, dict) and tw else ""
            lines.append(f"- {p['id']} [{p.get('tier','secondary')}] — {p.get('label','')}: {p.get('description','')} | targets: {', '.join(p.get('targets',[]))}{wstr}")
    if extra_groups:
        lines.append("")
        lines.append("Extra route groups: " + ", ".join(str(g) for g in extra_groups))
    active = [f"- {t} ({int(info[0])}s left): {info[1]}" for t in list(cooldowns.keys()) if (info := get_active_cooldown(t))]
    lines.append("")
    lines.append("Active cooldowns: none" if not active else "Active cooldowns:\n" + "\n".join(active))
    return "\n".join(lines)


def save_binary(raw: bytes, ext: str, default_dir: str, path_arg: str | None, index: int, count: int, prompt: str) -> Path:
    stem = re.sub(r"[^\w-]+", "-", prompt[:60], flags=re.UNICODE).strip("-_")[:48] or "magpie-media"
    if path_arg:
        req = Path(path_arg).expanduser()
        if not req.is_absolute():
            req = Path.cwd() / req
        if (req.exists() and req.is_dir()) or path_arg.endswith(("/", "\\")):
            folder, name = req, stem
        elif req.suffix:
            folder, name, ext = req.parent, req.stem, req.suffix
        else:
            folder, name = req, stem
    else:
        folder, name = Path.cwd() / default_dir, stem
    folder.mkdir(parents=True, exist_ok=True)
    if count > 1:
        name += f"-{index + 1}"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    cand = folder / f"{name}-{stamp}{ext}"
    n = 2
    while cand.exists():
        cand = folder / f"{name}-{stamp}-{n}{ext}"
        n += 1
    with cand.open("xb") as f:
        f.write(raw)
    return cand.resolve()


def generate_image(args: dict[str, Any]) -> dict[str, Any]:
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise fail("`prompt` must be a non-empty string.")
    cfg = load_models_config()
    model = str(args.get("model") or cfg.get("default") or "gpt-image-2.6")
    label, targets, weights = resolve_targets(model, cfg.get("presets", []), cfg.get("extra_groups", []), "group/image-", TOOL_LIST)
    single_groups = {str(x) for x in cfg.get("single_member_groups", [])}
    base, key = resolve_endpoint()
    base_body: dict[str, Any] = {"prompt": prompt, "n": max(1, min(MAX_N, int(args.get("n", 1))))}
    for f in ("size", "quality", "background"):
        if isinstance(args.get(f), str) and args[f].strip():
            base_body[f] = args[f].strip()
    rotated, rot_note = pick_target_order(f"img:{model}", targets, weights)
    healthy = [t for t in rotated if get_active_cooldown(t) is None]
    ordered = healthy if healthy else list(rotated)
    notes = [rot_note] if rot_note else []
    for target in ordered:
        max_attempts = 1 if target in single_groups else (1 + SAME_GROUP_EXTRA_RETRIES)
        body = dict(base_body, model=target)
        dropped = False
        for attempt in range(1, max_attempts + 1):
            try:
                resp = request_json(base + "/images/generations", key, body)
                rows = resp.get("data") or []
                if not rows:
                    raise fail("Empty `data` in image response.")
                clear_cooldown(target)
                out, paths = [], []
                for i, row in enumerate(rows[:MAX_N]):
                    if isinstance(row, dict) and row.get("b64_json"):
                        ext = {"jpg": ".jpg", "jpeg": ".jpg", "webp": ".webp"}.get(str(resp.get("output_format") or "png").lower(), ".png")
                        mime = {".jpg": "image/jpeg", ".webp": "image/webp"}.get(ext, "image/png")
                        paths.append(str(save_binary(base64.b64decode(row["b64_json"]), ext, "generated-images", args.get("path"), i, len(rows), prompt)))
                        out.append({"type": "image", "data": row["b64_json"], "mimeType": mime})
                    elif isinstance(row, dict) and row.get("url"):
                        out.append({"type": "text", "text": f"Image URL: {row['url']}"})
                summary = [f"Generated image via Magpie.", f"Requested: {model} ({label})", f"Succeeded group: {target}", f"Returned model: {resp.get('model') or target}"]
                if notes:
                    summary.append("Notes / Fallback:")
                    summary.extend(f"- {n}" for n in notes)
                if paths:
                    summary.append("Saved file(s):")
                    summary.extend(paths)
                out.insert(0, {"type": "text", "text": "\n".join(summary)})
                return {"content": out}
            except MagpieHttpError as exc:
                if exc.status in (400, 422) and not dropped and any(k in body for k in ("quality", "background")):
                    dropped = True
                    body = {k: v for k, v in body.items() if k not in ("quality", "background")}
                    notes.append(f"{target}: dropped optional params after HTTP {exc.status}")
                    continue
                notes.append(f"{target}: attempt {attempt}/{max_attempts} failed -> {exc}")
                if attempt >= max_attempts:
                    set_cooldown(target, str(exc))
            except Exception as exc:
                notes.append(f"{target}: attempt {attempt}/{max_attempts} failed -> {exc}")
                if attempt >= max_attempts:
                    set_cooldown(target, str(exc))
    raise fail(f"All targets failed for image `{model}`:\n" + "\n".join(f"- {n}" for n in notes))


def generate_video(args: dict[str, Any]) -> dict[str, Any]:
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise fail("`prompt` must be a non-empty string.")
    cfg = load_models_config()
    model = str(args.get("model") or cfg.get("video_default") or "seedance-2.5")
    label, targets, weights = resolve_targets(model, cfg.get("video_presets", []), cfg.get("video_extra_groups", []), "group/video-", TOOL_VIDEO_LIST)
    single_groups = {str(x) for x in cfg.get("video_single_member_groups", [])}
    base, key = resolve_endpoint()
    base_body: dict[str, Any] = {"prompt": prompt}
    if args.get("seconds") is not None:
        base_body["seconds"] = max(1, min(15, int(args["seconds"])))
    if isinstance(args.get("size"), str) and args["size"].strip():
        base_body["size"] = args["size"].strip()
    if isinstance(args.get("image"), str) and args["image"].strip():
        base_body["input_reference"] = _encode_image_ref(args["image"])
    if isinstance(args.get("last_frame"), str) and args["last_frame"].strip():
        base_body["last_frame"] = _encode_image_ref(args["last_frame"])
    if isinstance(args.get("reference_images"), list) and args["reference_images"]:
        base_body["reference_images"] = [_encode_image_ref(str(x)) for x in args["reference_images"] if str(x).strip()]
    rotated, rot_note = pick_target_order(f"vid:{model}", targets, weights)
    healthy = [t for t in rotated if get_active_cooldown(t) is None]
    ordered = healthy if healthy else list(rotated)
    notes = [rot_note] if rot_note else []
    for target in ordered:
        max_attempts = 1 if target in single_groups else (1 + SAME_GROUP_EXTRA_RETRIES)
        for attempt in range(1, max_attempts + 1):
            try:
                created = request_json(base + "/videos", key, dict(base_body, model=target), method="POST", timeout=120)
                vid = created.get("id")
                if not vid:
                    raise fail(f"No task id returned: {created}")
                cur = created
                status = str(cur.get("status") or "").lower()
                deadline = time.monotonic() + VIDEO_MAX_WAIT
                while status not in ("completed", "succeeded", "done"):
                    if status in ("failed", "error", "cancelled", "canceled"):
                        raise fail(f"Video job {vid} failed: {cur.get('error') or cur.get('message') or status}")
                    if time.monotonic() >= deadline:
                        raise fail(f"Video job {vid} timed out (last status: {status}).")
                    time.sleep(VIDEO_POLL_INTERVAL)
                    cur = request_json(f"{base}/videos/{vid}", key, method="GET", timeout=60)
                    status = str(cur.get("status") or "").lower()
                data = download_binary(f"{base}/videos/{vid}/content", key)
                saved = save_binary(data, ".mp4", "generated-videos", args.get("path"), 0, 1, prompt)
                clear_cooldown(target)
                summary = [
                    "Generated video via Magpie.",
                    f"Requested: {model} ({label})",
                    f"Succeeded group: {target}",
                    f"Returned model: {cur.get('model') or created.get('model') or target}",
                    f"Video ID: {vid}",
                    f"Size: {len(data) / (1024 * 1024):.2f} MB",
                    f"Saved file:\n{saved}",
                ]
                return {"content": [{"type": "text", "text": "\n".join(summary)}]}
            except Exception as exc:
                notes.append(f"{target}: attempt {attempt}/{max_attempts} failed -> {exc}")
                if attempt >= max_attempts:
                    set_cooldown(target, str(exc))
    raise fail(f"All targets failed for video `{model}`:\n" + "\n".join(f"- {n}" for n in notes))


def tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        if name == TOOL_LIST:
            cfg = load_models_config()
            return {"content": [{"type": "text", "text": _format_list("Image", str(cfg.get("default", "")), cfg.get("presets", []), cfg.get("extra_groups", []))}]}
        if name == TOOL_VIDEO_LIST:
            cfg = load_models_config()
            return {"content": [{"type": "text", "text": _format_list("Video", str(cfg.get("video_default", "")), cfg.get("video_presets", []), cfg.get("video_extra_groups", []))}]}
        if name in (TOOL_GENERATE, TOOL_VIDEO_GENERATE):
            kind = "video" if name == TOOL_VIDEO_GENERATE else "image"
            fn = generate_video if name == TOOL_VIDEO_GENERATE else generate_image
            jid = uuid.uuid4().hex[:16]
            fut = executor.submit(fn, args)
            with pending_lock:
                pending[jid] = fut
            try:
                res = fut.result(timeout=POLL_SECONDS)
            except FutureTimeoutError:
                return {"content": [{"type": "text", "text": f"{kind.capitalize()} generation is still running. Call {TOOL_RESULT} with id `{jid}` to wait."}]}
            with pending_lock:
                pending.pop(jid, None)
            return res
        if name == TOOL_RESULT:
            jid = str(args.get("id", ""))
            with pending_lock:
                fut = pending.get(jid)
            if not fut:
                raise fail("No active media job matches that id.")
            try:
                res = fut.result(timeout=POLL_SECONDS)
            except FutureTimeoutError:
                return {"content": [{"type": "text", "text": f"Still running. Call {TOOL_RESULT} again with id `{jid}`."}]}
            with pending_lock:
                pending.pop(jid, None)
            return res
        raise fail(f"Unknown tool: {name}")
    except Exception as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}


def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32600, "message": "Invalid request"}}
    if method.startswith("notifications/"):
        return None
    ident = message.get("id")
    if method == "initialize":
        params = message.get("params") or {}
        return {
            "jsonrpc": "2.0",
            "id": ident,
            "result": {
                "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "title": "Magpie Image & Video Bridge", "version": SERVER_VERSION},
                "instructions": "Use generate_magpie_image and generate_magpie_video instead of built-in generators.",
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": ident, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": ident, "result": {"tools": tool_schemas(load_models_config())}}
    if method == "tools/call":
        params = message.get("params") or {}
        return {"jsonrpc": "2.0", "id": ident, "result": tool_call(str(params.get("name", "")), params.get("arguments") or {})}
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> None:
    for raw_line in sys.stdin.buffer:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            resp = handle(json.loads(line))
            if resp is not None:
                sys.stdout.buffer.write((json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
                sys.stdout.buffer.flush()
        except Exception as exc:
            sys.stderr.buffer.write(f"{SERVER_NAME}: {exc}\n".encode("utf-8", errors="replace"))
            sys.stderr.buffer.flush()


if __name__ == "__main__":
    main()
