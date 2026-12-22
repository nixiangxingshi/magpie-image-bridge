# magpie-image-bridge

[简体中文](./README.md) | [English](./README_EN.md)

A bridge for [Magpie](https://github.com/yetone/magpie) **image and video routing groups (`group/image-*`, `group/video-*`)**, shipping:

1. A **native Magpie tool plugin** (`magpie plugin add github:nixiangxingshi/magpie-image-bridge`)
2. A **standalone multi-agent Python stdio MCP server** (Antigravity, Codex, Claude Code, etc.)
3. **Popup model-selection rule templates** so agents ask which model to use before generating

> Related upstream issue: [yetone/magpie#3999](https://github.com/yetone/magpie/issues/3999)

---

## Features

- **Works with `group/*`-only gateway keys**: Does not depend on `/v1/models?kind=image` or `?kind=video` to discover routing groups.
- **Smooth weighted round-robin (SWRR)**: Persists cursors in `rotation-state.json` to keep relay accounts active according to configured weights.
- **Same-group rotate retries**: Retries multi-member groups up to 2 extra times on HTTP `400 / 402 / 403 / 429 / 5xx` so Magpie `rotate`/`weight` steps past temporarily failing channels.
- **Optional-parameter downgrade**: Drops `quality` / `background` once on HTTP `400` / `422` for strict relays.
- **Temporary cooldown (180s)**: Never deletes failing channels — temporarily cools down failed targets and probes them again later.
- **Full video generation (OpenAI Videos API)**: `POST /v1/videos` → polls until completion → downloads `.mp4` with Bearer auth; auto-encodes local file paths for `image`, `last_frame`, and `reference_images`.
- **Windows UTF-8 safe & Cloudflare friendly**: Uses binary UTF-8 stdio streams and sends an explicit `User-Agent` (avoids Cloudflare Error 1010).

---

## Option A: Install as a Magpie Plugin

```bash
magpie plugin add github:nixiangxingshi/magpie-image-bridge
```

Exposes 4 tools: `list_magpie_image_models`, `generate_magpie_image`, `list_magpie_video_models`, and `generate_magpie_video`.

Optional plugin options (`magpie plugin options`):

```json
{
  "baseUrl": "http://127.0.0.1:3425/v1",
  "apiKey": "",
  "providerId": "nas",
  "modelsFile": "/path/to/models.json",
  "outputDir": "/path/to/generated-media",
  "cooldownMs": 180000
}
```

---

## Option B: Standalone Python Stdio MCP

Requires only Python 3.10+ standard library (no `pip install`).

```bash
cp mcp/models.example.json mcp/models.json
# Edit mcp/models.json to match your own group/image-* and group/video-* names and weights
```

Optional environment variables:
- `MAGPIE_BASE_URL` / `MAGPIE_API_KEY`: explicit gateway URL and key
- `MAGPIE_PROVIDER_ID`: provider ID in `~/.config/magpie/providers.json` (default: `nas`)
- `MAGPIE_MODELS_CONFIG`: custom path to `models.json`

Exposes 5 tools: `generate_magpie_image`, `list_magpie_image_models`, `generate_magpie_video`, `list_magpie_video_models`, and `magpie_image_result`.

---

## Popup Selection Rules

- **Antigravity**: Copy [rules/antigravity-magpie-image.md](./rules/antigravity-magpie-image.md) into `~/.gemini/config/rules/`.
- **Codex**: Append [rules/codex-AGENTS-snippet.md](./rules/codex-AGENTS-snippet.md) to `~/.codex/AGENTS.md`.

---

## License

MIT
