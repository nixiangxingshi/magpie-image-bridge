# magpie-image-bridge

[简体中文](./README.md) | [English](./README_EN.md)

面向 [Magpie](https://github.com/yetone/magpie) **图像与视频路由组（`group/image-*`、`group/video-*`）** 的增强桥接工具，同时提供：

1. **Magpie 原生工具插件**（`magpie plugin add github:nixiangxingshi/magpie-image-bridge`）
2. **多 Agent 通用 Python Stdio MCP**（支持 Antigravity、Codex、Claude Code 等）
3. **对话内弹窗选模型规则模板**（不用再背话术和长模型 ID）

> 相关上游 Issue：[yetone/magpie#3999](https://github.com/yetone/magpie/issues/3999)

---

## 核心特性

- **兼容仅放行 `group/*` 的远程网关 Key**：不依赖 `/v1/models?kind=image` 或 `?kind=video` 枚举路由组，解决 key 收紧后选择器变空的问题。
- **平滑加权轮询保活（SWRR）**：将每个预设的轮询游标持久化到 `rotation-state.json`，按权重均匀分散流量到各个渠道，提高账号活跃保活概率。
- **同组报错自动重试**：多渠道组遇到 `400 / 402 / 403 / 429 / 5xx` 时先在同组内额外重试 2 次（配合 Magpie 的 `rotate`/`weight` 绕过故障渠道）。
- **可选参数自动降级**：遇到 `400 / 422` 且携带 `quality` / `background` 时，自动去掉这两个非必需参数原组重试一次。
- **临时冷却熔断（180 秒）**：不删除任何故障渠道，只短暂冷却失败目标，到期自动恢复探测。
- **完整支持生视频（OpenAI Videos API）**：`POST /v1/videos` → 自动轮询状态 → 带鉴权自动下载 `.mp4` 到本地；支持首帧 `image`、尾帧 `last_frame` 和参考图 `reference_images`（本地图片路径自动转 base64 data URL）。
- **Windows UTF-8 安全 & 防 Cloudflare 1010**：MCP 使用 UTF-8 二进制读写，避免 Windows 默认编码报错；所有请求均显式携带自定义 `User-Agent`。

---

## 方式 A：作为 Magpie 原生工具插件安装

```bash
magpie plugin add github:nixiangxingshi/magpie-image-bridge
```

安装后导出 4 个工具：`list_magpie_image_models`、`generate_magpie_image`、`list_magpie_video_models`、`generate_magpie_video`。

可选插件配置（`magpie plugin options`）：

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

如果不填写 `baseUrl`，插件会自动读取 `~/.config/magpie/providers.json` 中的 `providerId`（找不到则回退到 `http://127.0.0.1:3425/v1`）。

---

## 方式 B：独立 Python Stdio MCP（Antigravity / Codex / Claude Code）

仅依赖 Python 3.10+ 标准库，无需 `pip install`。

```bash
cp mcp/models.example.json mcp/models.json
# 按你自己的 group/image-* 与 group/video-* 名称和权重编辑 mcp/models.json
```

常用环境变量（均可选）：

- `MAGPIE_BASE_URL` / `MAGPIE_API_KEY`：手动指定网关地址与 Key
- `MAGPIE_PROVIDER_ID`：读取 `~/.config/magpie/providers.json` 中的哪个供应商（默认 `nas`）
- `MAGPIE_MODELS_CONFIG`：自定义 `models.json` 路径

`mcp_config.json` 配置示例：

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

导出 5 个 MCP 工具：`generate_magpie_image`、`list_magpie_image_models`、`generate_magpie_video`、`list_magpie_video_models`、`magpie_image_result`。

---

## 对话内弹窗选模型规则

不用再每次手动叮嘱“用 Magpie MCP 不要用内置模型”：

- **Antigravity**：把 [rules/antigravity-magpie-image.md](./rules/antigravity-magpie-image.md) 复制到 `~/.gemini/config/rules/`。
- **Codex**：把 [rules/codex-AGENTS-snippet.md](./rules/codex-AGENTS-snippet.md) 追加到 `~/.codex/AGENTS.md`。

---

## 许可证

MIT
