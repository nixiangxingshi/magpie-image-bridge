# magpie-image-bridge

A **Magpie tool plugin** + **standalone multi-agent stdio MCP server** + **popup model-selection rule templates** for generating images through [Magpie](https://github.com/yetone/magpie) `group/image-*` routing groups.

一套面向 Magpie 图像路由组（`group/image-*`）的增强工具，同时提供 **Magpie 原生工具插件**、**多 Agent 通用 Python MCP** 和 **Antigravity / Codex 弹窗选模型规则模板**。

> Related upstream issue: [yetone/magpie#3999](https://github.com/yetone/magpie/issues/3999)

---

## Features / 核心特性

- **Works with `group/*`-only gateway keys**: Does not rely on `/v1/models?kind=image` (which returns empty when only `group/*` is allowed).
- **Smooth weighted round-robin (SWRR) keep-alive**: Persists rotation cursors in `rotation-state.json` so requests rotate across healthy relay groups according to configured weights.
- **Same-group rotate retry**: Retries multi-member groups up to 2 extra times on HTTP `400/402/403/429/5xx` so NAS `rotate`/`weight` steps past temporarily failing channels inside the same group.
- **Automatic optional-parameter downgrade**: Drops `quality` / `background` once on HTTP `400`/`422` for strict relays.
- **Temporary cooldown (180s)**: Never deletes failing channels — cools down failing target groups briefly and automatically probes them again later.
- **Windows UTF-8 safe & Cloudflare friendly**: Uses UTF-8 binary stdio streams and sends an explicit `User-Agent` (avoiding Cloudflare Error 1010).

---

## Option A: Install as a Magpie Plugin / 作为 Magpie 插件安装

```bash
magpie plugin add github:nixiangxingshi/magpie-image-bridge
```

Optional plugin options (`magpie plugin options`):

```json
{
  "baseUrl": "http://127.0.0.1:3425/v1",
  "apiKey": "",
  "providerId": "nas",
  "modelsFile": "/path/to/models.json",
  "outputDir": "/path/to/generated-images",
  "cooldownMs": 180000
}
```

When `baseUrl` is omitted, it auto-discovers `providerId` from `~/.config/magpie/providers.json` (falling back to `http://127.0.0.1:3425/v1`).

---

## Option B: Standalone Python Stdio MCP (Antigravity / Codex / Claude Code)

Requires only Python 3.10+ standard library (no `pip install`).

```bash
cp mcp/models.example.json mcp/models.json
# Edit mcp/models.json to match your own group/image-* names and weights
```

Environment variables (all optional):
- `MAGPIE_BASE_URL` / `MAGPIE_API_KEY`: explicit gateway URL and key
- `MAGPIE_PROVIDER_ID`: provider ID in `~/.config/magpie/providers.json` (default: `nas`)
- `MAGPIE_MODELS_CONFIG`: custom path to `models.json`

Example MCP config (`mcp_config.json`):

```json
{
  "mcpServers": {
    "magpie-image-bridge": {
      "command": "python3",
      "args": ["/path/to/magpie-image-bridge/mcp/server.py"],
      "env": {
        "MAGPIE_BASE_URL": "http://127.0.0.1:3425/v1",
        "MAGPIE_API_KEY": "your-gateway-key"
      }
    }
  }
}
```

---

## Popup Selection Rules / 对话弹窗选模型规则

Instead of memorizing model IDs or typing "use Magpie MCP, not the built-in generator" every time:
- **Antigravity**: Copy `rules/antigravity-magpie-image.md` to `~/.gemini/config/rules/`.
- **Codex**: Append `rules/codex-AGENTS-snippet.md` to `~/.codex/AGENTS.md`.

---

## License

MIT
