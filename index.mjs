/**
 * magpie-image-bridge — Zero-dependency Magpie tool plugin.
 *
 * Exposes `list_magpie_image_models` and `generate_magpie_image` as Magpie
 * plugin tools with:
 * - Direct support for `group/image-*` routing groups (works around issue #3999
 *   when a gateway key only allows `group/*` and `/v1/models?kind=image` is empty)
 * - Smooth weighted round-robin (SWRR) persisted across calls for relay keep-alive
 * - Same-group rotate retries on multi-member groups
 * - Automatic optional-parameter (`quality`, `background`) downgrade on 400/422
 * - Per-target temporary cooldown circuit breaker (default 180s)
 * - Explicit User-Agent to avoid Cloudflare Error 1010
 */

import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, extname, isAbsolute, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const PLUGIN_DIR = dirname(fileURLToPath(import.meta.url));
const DEFAULT_COOLDOWN_MS = 180_000;
const SAME_GROUP_EXTRA_RETRIES = 2;
const MAX_N = 4;

const cooldowns = new Map(); // target -> { expireAt, error }

function readJson(path, fallback = null) {
  try {
    const raw = readFileSync(path, "utf8").replace(/^\uFEFF/, "");
    return JSON.parse(raw);
  } catch {
    return fallback;
  }
}

function getConfigDir(input) {
  if (input?.magpie && typeof input.directory === "string" && isAbsolute(input.directory)) {
    return input.directory;
  }
  return join(homedir(), ".config", "magpie");
}

function loadModelsConfig(options, configDir) {
  const candidates = [
    options?.modelsFile,
    join(configDir, "image-bridge", "models.json"),
    join(PLUGIN_DIR, "mcp", "models.json"),
    join(PLUGIN_DIR, "mcp", "models.example.json"),
  ].filter(Boolean);
  for (const p of candidates) {
    const data = readJson(p);
    if (data && Array.isArray(data.presets)) {
      return { data, path: p };
    }
  }
  throw new Error("Could not find a valid models.json configuration for magpie-image-bridge.");
}

function resolveEndpoint(options, configDir) {
  const optUrl = typeof options?.baseUrl === "string" ? options.baseUrl.trim() : "";
  const optKey = typeof options?.apiKey === "string" ? options.apiKey.trim() : "";
  if (optUrl) {
    return { baseUrl: optUrl.replace(/\/+$/, ""), apiKey: optKey };
  }
  const providerId = options?.providerId || "nas";
  const providersFile = join(configDir, "providers.json");
  const state = readJson(providersFile);
  const providers = Array.isArray(state?.providers) ? state.providers : [];
  const match = providers.find((p) => p && p.id === providerId);
  if (match) {
    const base = (match.responses || match.chat || "").replace(/\/+$/, "");
    const key = match.key || "";
    if (base) return { baseUrl: base, apiKey: key };
  }
  return { baseUrl: "http://127.0.0.1:3425/v1", apiKey: optKey };
}

export function buildSmoothSchedule(targets, targetWeights) {
  if (!targets.length) return [];
  const weights = new Map();
  for (const t of targets) {
    const raw = targetWeights?.[t] ?? 1;
    const w = Math.max(1, Number.parseInt(String(raw), 10) || 1);
    weights.set(t, w);
  }
  let total = 0;
  for (const w of weights.values()) total += w;
  const current = new Map(targets.map((t) => [t, 0]));
  const schedule = [];
  for (let i = 0; i < total; i++) {
    for (const t of targets) current.set(t, current.get(t) + weights.get(t));
    let best = targets[0];
    for (let j = 1; j < targets.length; j++) {
      const cand = targets[j];
      const cc = current.get(cand);
      const cb = current.get(best);
      if (cc > cb || (cc === cb && weights.get(cand) > weights.get(best))) {
        best = cand;
      }
    }
    current.set(best, current.get(best) - total);
    schedule.push(best);
  }
  return schedule;
}

function pickTargetOrder(presetId, targets, targetWeights, stateFile) {
  if (targets.length <= 1) return { ordered: [...targets], note: "" };
  const schedule = buildSmoothSchedule(targets, targetWeights);
  const state = readJson(stateFile, {}) || {};
  const cursor = Number.isInteger(state[presetId]) ? state[presetId] : 0;
  const idx = ((cursor % schedule.length) + schedule.length) % schedule.length;
  state[presetId] = cursor + 1;
  try {
    mkdirSync(dirname(stateFile), { recursive: true });
    const tmp = `${stateFile}.tmp`;
    writeFileSync(tmp, JSON.stringify(state, null, 2) + "\n", "utf8");
    renameSync(tmp, stateFile);
  } catch {
    // Non-fatal: continue with computed index
  }
  const primary = schedule[idx];
  const ordered = [primary, ...targets.filter((t) => t !== primary)];
  return { ordered, note: `rotation cursor ${idx + 1}/${schedule.length} -> start with ${primary}` };
}

function getCooldown(target) {
  const entry = cooldowns.get(target);
  if (!entry) return null;
  if (Date.now() >= entry.expireAt) {
    cooldowns.delete(target);
    return null;
  }
  return entry;
}

function extractErrorDetail(rawText) {
  const trimmed = (rawText || "").trim();
  if (!trimmed) return "empty error response";
  try {
    const parsed = JSON.parse(trimmed);
    if (parsed?.error?.message) return String(parsed.error.message);
    if (typeof parsed?.error === "string") return parsed.error;
    if (parsed?.message) return String(parsed.message);
  } catch {
    // fall through
  }
  return trimmed.slice(0, 500);
}

function resolveTargets(model, cfg) {
  for (const p of cfg.presets || []) {
    if (p && p.id === model && Array.isArray(p.targets) && p.targets.length) {
      return {
        label: p.label || p.id,
        targets: [...new Set(p.targets.map(String))],
        weights: p.target_weights && typeof p.target_weights === "object" ? p.target_weights : null,
      };
    }
  }
  if (typeof model === "string" && model.startsWith("group/image-")) {
    return { label: model, targets: [model], weights: null };
  }
  throw new Error(`Unknown model \`${model}\`. Call list_magpie_image_models to see valid ids.`);
}

function mimeExt(fmt) {
  const map = { png: ".png", jpg: ".jpg", jpeg: ".jpg", webp: ".webp", gif: ".gif" };
  return map[String(fmt || "png").toLowerCase()] || ".png";
}

function safeStem(prompt) {
  return String(prompt || "").slice(0, 60).replace(/[^\p{L}\p{N}_-]+/gu, "-").replace(/^[-_]+|[-_]+$/g, "").slice(0, 48) || "magpie-image";
}

function saveImage(rawBuf, ext, pathArg, outputDir, index, total, prompt) {
  let folder = outputDir || join(process.cwd(), "generated-images");
  let stem = safeStem(prompt);
  let finalExt = ext;
  if (pathArg) {
    const reqPath = isAbsolute(pathArg) ? pathArg : resolve(process.cwd(), pathArg);
    if (pathArg.endsWith("/") || pathArg.endsWith("\\")) {
      folder = reqPath;
    } else if (extname(reqPath)) {
      folder = dirname(reqPath);
      finalExt = extname(reqPath);
      stem = reqPath.slice(folder.length + 1, -finalExt.length) || stem;
    } else {
      folder = reqPath;
    }
  }
  mkdirSync(folder, { recursive: true });
  if (total > 1) stem += `-${index + 1}`;
  const stamp = new Date().toISOString().replace(/[-:T]/g, "").slice(0, 15);
  const fullPath = join(folder, `${stem}-${stamp}${finalExt}`);
  writeFileSync(fullPath, rawBuf);
  return fullPath;
}

async function postImage(baseUrl, apiKey, body) {
  const headers = {
    Accept: "application/json",
    "Content-Type": "application/json",
    "User-Agent": "magpie-image-bridge/1.0.0",
  };
  if (apiKey) headers.Authorization = `Bearer ${apiKey}`;
  const resp = await fetch(`${baseUrl}/images/generations`, {
    method: "POST",
    headers,
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(600_000),
  });
  const text = await resp.text();
  if (!resp.ok) {
    const err = new Error(`HTTP ${resp.status}: ${extractErrorDetail(text)}`);
    err.status = resp.status;
    throw err;
  }
  const parsed = JSON.parse(text);
  if (!parsed || typeof parsed !== "object") throw new Error("Upstream returned non-object JSON.");
  return parsed;
}

export const MagpieImageBridgePlugin = async (input, options = {}) => {
  const configDir = getConfigDir(input);
  const stateFile = join(configDir, "image-bridge", "rotation-state.json");
  const cooldownMs = Number.isFinite(Number(options?.cooldownMs)) ? Number(options.cooldownMs) : DEFAULT_COOLDOWN_MS;

  return {
    tool: {
      list_magpie_image_models: {
        description:
          "List curated Magpie image presets, target routing groups, weighted round-robin shares, extra groups, and active cooldowns.",
        args: { type: "object", properties: {}, additionalProperties: false },
        execute: async () => {
          const { data: cfg, path: cfgPath } = loadModelsConfig(options, configDir);
          const activeCooldowns = [];
          for (const target of [...cooldowns.keys()]) {
            const entry = getCooldown(target);
            if (entry) {
              activeCooldowns.push({
                target,
                secondsLeft: Math.ceil((entry.expireAt - Date.now()) / 1000),
                error: entry.error,
              });
            }
          }
          return {
            default: cfg.default || cfg.presets?.[0]?.id || "",
            configFile: cfgPath,
            presets: cfg.presets || [],
            extra_groups: cfg.extra_groups || [],
            activeCooldowns,
          };
        },
      },

      generate_magpie_image: {
        description:
          "Generate an image through Magpie image routing groups with smooth weighted round-robin, same-group retry, optional parameter downgrade, and automatic failover.",
        args: {
          type: "object",
          properties: {
            prompt: { type: "string", description: "What to draw." },
            model: { type: "string", description: "Preset id or explicit group/image-* id." },
            size: { type: "string", description: "Dimensions or aspect ratio, e.g. 1024x1024 or 16:9." },
            n: { type: "integer", minimum: 1, maximum: MAX_N, default: 1 },
            quality: { type: "string", description: "Optional quality (auto-dropped on 400/422 retry)." },
            background: { type: "string", description: "Optional background (auto-dropped on 400/422 retry)." },
            path: { type: "string", description: "Optional output file or directory." },
          },
          required: ["prompt"],
          additionalProperties: false,
        },
        execute: async (args) => {
          if (!args?.prompt || !String(args.prompt).trim()) {
            throw new Error("`prompt` must be a non-empty string.");
          }
          const { data: cfg } = loadModelsConfig(options, configDir);
          const { baseUrl, apiKey } = resolveEndpoint(options, configDir);
          const model = String(args.model || cfg.default || cfg.presets?.[0]?.id || "");
          const { label, targets, weights } = resolveTargets(model, cfg);
          const singleGroups = new Set(Array.isArray(cfg.single_member_groups) ? cfg.single_member_groups : []);

          const baseBody = {
            prompt: String(args.prompt),
            n: Math.max(1, Math.min(MAX_N, Number(args.n) || 1)),
          };
          for (const field of ["size", "quality", "background"]) {
            if (typeof args[field] === "string" && args[field].trim()) baseBody[field] = args[field].trim();
          }

          const { ordered: rotated, note: rotNote } = pickTargetOrder(model, targets, weights, stateFile);
          const healthy = rotated.filter((t) => !getCooldown(t));
          const cooling = rotated.filter((t) => !healthy.includes(t));
          const queue = healthy.length ? healthy : rotated;
          const notes = rotNote ? [rotNote] : [];
          if (healthy.length && cooling.length) {
            for (const c of cooling) notes.push(`skipped ${c} (cooldown)`);
          }

          let result = null;
          let succeededTarget = "";
          for (const target of queue) {
            const extraRetries = singleGroups.has(target) ? 0 : SAME_GROUP_EXTRA_RETRIES;
            const maxAttempts = 1 + extraRetries;
            let body = { ...baseBody, model: target };
            let droppedOptional = false;
            let lastErr = null;
            for (let attempt = 1; attempt <= maxAttempts; attempt++) {
              try {
                const resp = await postImage(baseUrl, apiKey, body);
                if (!Array.isArray(resp.data) || !resp.data.length) {
                  throw new Error("Empty `data` in image response.");
                }
                if (attempt > 1) notes.push(`${target}: succeeded on attempt ${attempt}/${maxAttempts}`);
                result = resp;
                succeededTarget = target;
                cooldowns.delete(target);
                break;
              } catch (err) {
                lastErr = err;
                if (
                  (err.status === 400 || err.status === 422) &&
                  !droppedOptional &&
                  ("quality" in body || "background" in body)
                ) {
                  droppedOptional = true;
                  const nextBody = { ...body };
                  delete nextBody.quality;
                  delete nextBody.background;
                  body = nextBody;
                  notes.push(`${target}: retried without optional quality/background after HTTP ${err.status}`);
                  try {
                    const resp2 = await postImage(baseUrl, apiKey, body);
                    if (Array.isArray(resp2.data) && resp2.data.length) {
                      result = resp2;
                      succeededTarget = target;
                      cooldowns.delete(target);
                      break;
                    }
                  } catch (err2) {
                    lastErr = err2;
                  }
                }
                notes.push(`${target}: attempt ${attempt}/${maxAttempts} failed -> ${lastErr.message}`);
              }
            }
            if (result) break;
            cooldowns.set(target, { expireAt: Date.now() + cooldownMs, error: String(lastErr?.message || "failed").slice(0, 240) });
          }

          if (!result) {
            throw new Error(`All targets failed for \`${model}\` (${label}):\n${notes.map((n) => `- ${n}`).join("\n")}`);
          }

          const savedFiles = [];
          const urls = [];
          const ext = mimeExt(result.output_format);
          const rows = result.data.slice(0, MAX_N);
          rows.forEach((row, i) => {
            if (row?.b64_json) {
              const raw = Buffer.from(row.b64_json, "base64");
              savedFiles.push(saveImage(raw, ext, args.path, options?.outputDir, i, rows.length, args.prompt));
            } else if (row?.url) {
              urls.push(row.url);
            }
          });
          return {
            requested: model,
            label,
            succeededGroup: succeededTarget,
            upstreamModel: result.model || succeededTarget,
            savedFiles,
            urls,
            notes,
          };
        },
      },
    },
  };
};

export default MagpieImageBridgePlugin;
