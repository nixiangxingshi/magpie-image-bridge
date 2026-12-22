#!/usr/bin/env python3
"""Standalone multi-agent stdio MCP server for Magpie image routing groups.

Features:
- Pure Python standard library (zero pip installs required).
- UTF-8 binary stdin/stdout handling (prevents Windows cp936 surrogate errors).
- Explicit User-Agent header (prevents Cloudflare Error 1010).
- Reads endpoint/key from env vars (MAGPIE_BASE_URL / MAGPIE_API_KEY) or falls
  back to `~/.config/magpie/providers.json` (MAGPIE_PROVIDER_ID, default `nas`).
- Smooth weighted round-robin (SWRR) persisted in `rotation-state.json`.
- Same-group rotate retries on multi-member groups, optional parameter downgrade
  on HTTP 400/422, and 180s temporary cooldown circuit breaker.
"""

from __future__ import annotations

import base64
import json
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
SERVER_VERSION = "1.0.0"
TOOL_GENERATE = "generate_magpie_image"
TOOL_LIST = "list_magpie_image_models"
TOOL_RESULT = "magpie_image_result"

POLL_SECONDS = 25
COOLDOWN_SECONDS = 180
SAME_GROUP_EXTRA_RETRIES = 2
MAX_N = 4
REQUEST_TIMEOUT_SECONDS = 600

HERE = Path(__file__).resolve().parent
MODELS_CONFIG = Path(os.environ.get("MAGPIE_MODELS_CONFIG") or (HERE / "models.json"))
MODELS_FALLBACK = HERE / "models.example.json"
ROTATION_STATE = Path(os.environ.get("MAGPIE_ROTATION_STATE") or (HERE / "rotation-state.json"))
PROVIDERS_CONFIG = Path(os.environ.get("MAGPIE_PROVIDERS_CONFIG") or (Path.home() / ".config" / "magpie" / "providers.json"))

executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="magpie-img")
pending_lock = threading.Lock()
pending: dict[str, Future[dict[str, Any]]] = {}

rotation_lock = threading.Lock()
cooldown_lock = threading.Lock()
cooldowns: dict[str, tuple[float, str]] = {}


def fail(message: str) -> RuntimeError:
    return RuntimeError(message)


def load_models_config() -> dict[str, Any]:
    path = MODELS_CONFIG if MODELS_CONFIG.exists() else MODELS_FALLBACK
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or not isinstance(data.get("presets"), list):
            raise fail(f"Invalid models config at {path}")
        return data
    except OSError as exc:
        raise fail(f"Cannot read models config {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise fail(f"Models config is not valid JSON ({path}): {exc}") from exc


def resolve_endpoint() -> tuple[str, str]:
    env_url = os.environ.get("MAGPIE_BASE_URL", "").strip()
    env_key = os.environ.get("MAGPIE_API_KEY", "").strip()
    if env_url:
        return env_url.rstrip("/"), env_key
    provider_id = os.environ.get("MAGPIE_PROVIDER_ID", "nas").strip()
    try:
        state = json.loads(PROVIDERS_CONFIG.read_text(encoding="utf-8-sig"))
        providers = state.get("providers", [])
        row = next((p for p in providers if p.get("id") == provider_id), None)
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


def request_json(url: str, key: str, body: dict[str, Any], timeout: int = REQUEST_TIMEOUT_SECONDS) -> dict[str, Any]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": f"{SERVER_NAME}/{SERVER_VERSION}",
    }
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            payload = response.read(64 * 1024 * 1024 + 1)
            if len(payload) > 64 * 1024 * 1024:
                raise fail("Image response exceeded 64 MB limit.")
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
        raise fail(f"Magpie image request timed out after {timeout}s.") from exc
    except json.JSONDecodeError as exc:
        raise fail(f"Magpie gateway did not return valid JSON: {exc}") from exc


def all_choices(cfg: dict[str, Any]) -> list[str]:
    preset_ids = [str(p["id"]) for p in cfg.get("presets", []) if isinstance(p, dict) and p.get("id")]
    extras: list[str] = []
    for p in cfg.get("presets", []):
        if isinstance(p, dict):
            for t in p.get("targets", []):
                if isinstance(t, str) and t:
                    extras.append(t)
    for g in cfg.get("extra_groups", []):
        if isinstance(g, str) and g:
            extras.append(g)
        elif isinstance(g, dict) and g.get("id"):
            extras.append(str(g["id"]))
    dedup_extras = sorted(set(extras) - set(preset_ids), key=str.casefold)
    return preset_ids + dedup_extras


def build_smooth_schedule(targets: list[str], target_weights: dict[str, Any] | None) -> list[str]:
    if not targets:
        return []
    weights: dict[str, int] = {}
    for t in targets:
        raw_w = (target_weights or {}).get(t, 1)
        try:
            w = max(1, int(raw_w))
        except (TypeError, ValueError):
            w = 1
        weights[t] = w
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


def _load_rotation_state() -> dict[str, int]:
    try:
        data = json.loads(ROTATION_STATE.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            return {str(k): int(v) for k, v in data.items() if isinstance(v, (int, float))}
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return {}


def _save_rotation_state(state: dict[str, int]) -> None:
    try:
        ROTATION_STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = ROTATION_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(ROTATION_STATE)
    except OSError:
        pass


def pick_target_order(preset_id: str, targets: list[str], target_weights: dict[str, Any] | None) -> tuple[list[str], str]:
    if len(targets) <= 1:
        return list(targets), ""
    schedule = build_smooth_schedule(targets, target_weights)
    with rotation_lock:
        state = _load_rotation_state()
        cursor = state.get(preset_id, 0)
        idx = cursor % len(schedule)
        state[preset_id] = cursor + 1
        _save_rotation_state(state)
    primary = schedule[idx]
    ordered = [primary] + [t for t in targets if t != primary]
    return ordered, f"rotation cursor {idx + 1}/{len(schedule)} -> start with {primary}"


def resolve_targets(model: str, cfg: dict[str, Any]) -> tuple[str, list[str], dict[str, Any] | None]:
    for p in cfg.get("presets", []):
        if isinstance(p, dict) and p.get("id") == model:
            targets = [str(t) for t in p.get("targets", []) if isinstance(t, str) and t]
            if not targets:
                raise fail(f"Preset `{model}` has no target groups configured.")
            weights = p.get("target_weights") if isinstance(p.get("target_weights"), dict) else None
            return str(p.get("label") or model), list(dict.fromkeys(targets)), weights
    if model.startswith("group/image-"):
        return model, [model], None
    raise fail(f"Unknown model `{model}`. Call {TOOL_LIST} to inspect available presets and route groups.")


def tool_schemas(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    enum = all_choices(cfg)
    default_model = str(cfg.get("default") or (enum[0] if enum else "gpt-image-2.6"))
    preset_summary = "; ".join(
        f"{p['id']} ({p.get('label', p['id'])})"
        for p in cfg.get("presets", [])
        if isinstance(p, dict) and p.get("id")
    )
    return [
        {
            "name": TOOL_GENERATE,
            "title": "Generate image via Magpie",
            "description": (
                "Generate an image through Magpie image routing groups with smooth weighted "
                "round-robin, same-group retry, optional-parameter downgrade, and automatic failover. "
                f"Presets: {preset_summary}."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "What to draw."},
                    "model": {
                        "type": "string",
                        "title": "Magpie image preset or route group",
                        "enum": enum,
                        "default": default_model,
                    },
                    "size": {"type": "string", "description": "Image dimensions or aspect ratio, e.g. 1024x1024 or 16:9."},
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
            "description": "List curated presets, weighted round-robin shares, extra route groups, and active cooldowns.",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": TOOL_RESULT,
            "title": "Wait for Magpie image job",
            "description": "Wait for an image generation started by generate_magpie_image. Reuse the returned id.",
            "inputSchema": {
                "type": "object",
                "properties": {"id": {"type": "string", "description": "The job id returned by generate_magpie_image."}},
                "required": ["id"],
            },
        },
    ]


def list_result(cfg: dict[str, Any]) -> dict[str, Any]:
    lines: list[str] = [f"Default preset: {cfg.get('default', '')}", ""]

    def _fmt(p: dict[str, Any]) -> str:
        tlist = ", ".join(p.get("targets", []))
        tw = p.get("target_weights")
        wstr = f" | weights: {', '.join(f'{k}={v}' for k, v in tw.items())}" if isinstance(tw, dict) and tw else ""
        return f"- {p['id']} — {p.get('label', '')}: {p.get('description', '')} | targets: {tlist}{wstr}"

    primaries = [p for p in cfg.get("presets", []) if isinstance(p, dict) and p.get("tier") == "primary"]
    secondaries = [p for p in cfg.get("presets", []) if isinstance(p, dict) and p.get("tier") != "primary"]
    lines.append(f"Primary presets (Top {len(primaries)}):")
    lines.extend(_fmt(p) for p in primaries)
    if secondaries:
        lines.append("")
        lines.append(f"Additional presets ({len(secondaries)}):")
        lines.extend(_fmt(p) for p in secondaries)
    extras = cfg.get("extra_groups", [])
    if extras:
        lines.append("")
        lines.append(f"Extra Magpie image route groups ({len(extras)}):")
        lines.extend(f"- {g}" for g in extras if isinstance(g, str))
    active_cd = []
    for target in list(cooldowns.keys()):
        info = get_active_cooldown(target)
        if info:
            rem, err = info
            active_cd.append(f"- {target} ({int(rem)}s left): {err}")
    lines.append("")
    lines.append("Active cooldowns: none" if not active_cd else "Active cooldowns:\n" + "\n".join(active_cd))
    return {"content": [{"type": "text", "text": "\n".join(lines)}]}


def mime_ext(mime: str) -> str:
    return {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
        "image/gif": ".gif",
    }.get(mime.split(";", 1)[0].strip().lower(), ".png")


def safe_stem(prompt: str) -> str:
    stem = re.sub(r"[^\w-]+", "-", prompt[:60], flags=re.UNICODE).strip("-_")
    return stem[:48] or "magpie-image"


def save_image(raw: bytes, mime: str, path_arg: str | None, index: int, count: int, prompt: str) -> Path:
    ext = mime_ext(mime)
    if path_arg:
        requested = Path(path_arg).expanduser()
        if not requested.is_absolute():
            requested = Path.cwd() / requested
        if (requested.exists() and requested.is_dir()) or path_arg.endswith(("/", "\\")):
            folder, name = requested, safe_stem(prompt)
        elif requested.suffix:
            folder, name, ext = requested.parent, requested.stem, requested.suffix
        else:
            folder, name = requested, safe_stem(prompt)
    else:
        folder, name = Path.cwd() / "generated-images", safe_stem(prompt)
    folder.mkdir(parents=True, exist_ok=True)
    if count > 1:
        name += f"-{index + 1}"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = folder / f"{name}-{stamp}{ext}"
    suffix = 2
    while candidate.exists():
        candidate = folder / f"{name}-{stamp}-{suffix}{ext}"
        suffix += 1
    with candidate.open("xb") as f:
        f.write(raw)
    return candidate.resolve()


def _try_target(
    base: str,
    key: str,
    target: str,
    base_body: dict[str, Any],
    extra_retries: int = SAME_GROUP_EXTRA_RETRIES,
) -> tuple[dict[str, Any], list[str]]:
    notes: list[str] = []
    current_body = dict(base_body, model=target)
    dropped_optional = False
    max_attempts = 1 + max(0, extra_retries)
    last_exc: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            resp = request_json(base + "/images/generations", key, current_body)
            if not (resp.get("data") or []):
                raise fail("Magpie image API returned empty `data`.")
            if attempt > 1:
                notes.append(f"{target}: succeeded on attempt {attempt}/{max_attempts}")
            return resp, notes
        except MagpieHttpError as exc:
            last_exc = exc
            if exc.status in (400, 422) and not dropped_optional and any(k in current_body for k in ("quality", "background")):
                dropped = [k for k in ("quality", "background") if k in current_body]
                current_body = {k: v for k, v in current_body.items() if k not in ("quality", "background")}
                dropped_optional = True
                notes.append(f"{target}: retried without {','.join(dropped)} after HTTP {exc.status}")
                try:
                    resp = request_json(base + "/images/generations", key, current_body)
                    if not (resp.get("data") or []):
                        raise fail("Empty `data` after parameter downgrade.")
                    return resp, notes
                except MagpieHttpError as exc2:
                    last_exc = exc2
            notes.append(f"{target}: attempt {attempt}/{max_attempts} failed -> {last_exc}")
            if attempt >= max_attempts:
                raise last_exc
        except Exception as exc:
            notes.append(f"{target}: attempt {attempt}/{max_attempts} failed -> {exc}")
            raise
    assert last_exc is not None
    raise last_exc


def generate(args: dict[str, Any]) -> dict[str, Any]:
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise fail("`prompt` must be a non-empty string.")
    cfg = load_models_config()
    model = str(args.get("model") or cfg.get("default") or "gpt-image-2.6")
    label, targets, target_weights = resolve_targets(model, cfg)
    single_groups = {str(x) for x in cfg.get("single_member_groups", []) if isinstance(x, str)}
    base, key = resolve_endpoint()

    base_body: dict[str, Any] = {
        "prompt": prompt,
        "n": max(1, min(MAX_N, int(args.get("n", 1)))),
    }
    for field in ("size", "quality", "background"):
        val = args.get(field)
        if isinstance(val, str) and val.strip():
            base_body[field] = val.strip()

    rotated, rot_note = pick_target_order(model, targets, target_weights)
    healthy = [t for t in rotated if get_active_cooldown(t) is None]
    cooling = [t for t in rotated if t not in healthy]
    ordered = healthy if healthy else list(rotated)
    attempts = [rot_note] if rot_note else []
    if healthy and cooling:
        attempts.extend(f"skipped {t} (cooldown)" for t in cooling)

    succeeded_target = ""
    result: dict[str, Any] | None = None
    for target in ordered:
        extra_retries = 0 if target in single_groups else SAME_GROUP_EXTRA_RETRIES
        try:
            resp, retry_notes = _try_target(base, key, target, base_body, extra_retries=extra_retries)
            attempts.extend(retry_notes)
            clear_cooldown(target)
            succeeded_target = target
            result = resp
            break
        except Exception as exc:
            set_cooldown(target, str(exc))
            attempts.append(f"{target}: EXHAUSTED -> {exc}")

    if result is None:
        raise fail(f"All targets failed for `{model}` ({label}):\n" + "\n".join(f"- {a}" for a in attempts))

    rows = result.get("data") or []
    output: list[dict[str, Any]] = []
    paths: list[str] = []
    for i, row in enumerate(rows[:MAX_N]):
        if not isinstance(row, dict):
            continue
        b64 = row.get("b64_json")
        if isinstance(b64, str) and b64:
            raw = base64.b64decode(b64)
            mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(
                str(result.get("output_format") or "png").lower(), "image/png"
            )
            saved = save_image(raw, mime, args.get("path"), i, len(rows), prompt)
            paths.append(str(saved))
            output.append({"type": "image", "data": b64, "mimeType": mime})
        elif isinstance(row.get("url"), str):
            output.append({"type": "text", "text": f"Image URL: {row['url']}"})

    summary = [
        "Generated via Magpie.",
        f"Requested: {model} ({label})",
        f"Succeeded group: {succeeded_target}",
        f"Returned model: {result.get('model') or succeeded_target}",
    ]
    if attempts:
        summary.append("Notes / Fallback:")
        summary.extend(f"- {a}" for a in attempts)
    if paths:
        summary.append("Saved file(s):")
        summary.extend(paths)
    output.insert(0, {"type": "text", "text": "\n".join(summary)})
    return {"content": output}


def tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        if name == TOOL_LIST:
            return list_result(load_models_config())
        if name == TOOL_GENERATE:
            job_id = uuid.uuid4().hex[:16]
            future = executor.submit(generate, args)
            with pending_lock:
                pending[job_id] = future
            try:
                res = future.result(timeout=POLL_SECONDS)
            except FutureTimeoutError:
                return {"content": [{"type": "text", "text": f"Still running. Call {TOOL_RESULT} with id `{job_id}`."}]}
            with pending_lock:
                pending.pop(job_id, None)
            return res
        if name == TOOL_RESULT:
            job_id = str(args.get("id", ""))
            with pending_lock:
                future = pending.get(job_id)
            if not future:
                raise fail("No active image job matches that id.")
            try:
                res = future.result(timeout=POLL_SECONDS)
            except FutureTimeoutError:
                return {"content": [{"type": "text", "text": f"Still running. Call {TOOL_RESULT} again with id `{job_id}`."}]}
            with pending_lock:
                pending.pop(job_id, None)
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
                "serverInfo": {"name": SERVER_NAME, "title": "Magpie Image Bridge", "version": SERVER_VERSION},
                "instructions": "Use generate_magpie_image instead of built-in image generators.",
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": ident, "result": {}}
    if method == "tools/list":
        try:
            return {"jsonrpc": "2.0", "id": ident, "result": {"tools": tool_schemas(load_models_config())}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32000, "message": str(exc)}}
    if method == "tools/call":
        params = message.get("params") or {}
        return {"jsonrpc": "2.0", "id": ident, "result": tool_call(str(params.get("name", "")), params.get("arguments") or {})}
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> None:
    stdin_bin = sys.stdin.buffer
    stdout_bin = sys.stdout.buffer
    stderr_bin = sys.stderr.buffer
    for raw_line in stdin_bin:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            resp = handle(msg if isinstance(msg, dict) else {})
            if resp is not None:
                stdout_bin.write((json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
                stdout_bin.flush()
        except Exception as exc:
            stderr_bin.write(f"{SERVER_NAME}: {exc}\n".encode("utf-8", errors="replace"))
            stderr_bin.flush()


if __name__ == "__main__":
    main()
