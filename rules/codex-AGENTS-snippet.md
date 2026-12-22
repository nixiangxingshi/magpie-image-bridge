# Magpie 统一生图与生视频规则（Codex AGENTS.md 片段）

只要用户提出**生成图片 / 画图 / 生图 / 改图**或**生成视频 / 文生视频 / 图生视频**等需求：

## 图片生成
1. **禁止默认使用 Codex 内置 `image_gen`**，除非用户明确要求。
2. **统一走 `magpie-image-bridge` MCP** 的 `generate_magpie_image`（超时返回 `id` 时用 `magpie_image_result` 等待，不要重复发起）。
3. **未指定模型时先让用户选择**：
   - 可用 `request_user_input` 弹窗时：弹出前 3 个主力预设（保留 UI 自带的“其他”输入框）。
   - 不支持弹窗时：输出简短编号列表等待用户选择。
4. **已指定模型时直接生成**。

## 视频生成
1. **统一走 `magpie-image-bridge` MCP** 的 `generate_magpie_video`（支持首帧/尾帧/参考图；超时返回 `id` 时用 `magpie_image_result` 等待下载 MP4）。
2. **未指定模型时先让用户选择**：
   - 可用 `request_user_input` 弹窗时：弹出前 3 个主力视频预设（保留“其他”输入框）。
   - 不支持弹窗时：输出简短编号列表等待用户选择。
3. **已指定模型时直接生成**。
