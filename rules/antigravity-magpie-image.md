# Magpie 统一生图与生视频规则（Antigravity）

只要用户提出**生成图片 / 画图 / 生图 / 改图**或**生成视频 / 文生视频 / 图生视频**等需求：

## 一、图片生成
1. **禁止默认使用内置生图工具**：不要调用 Antigravity 内置 `image-generator` 子代理，除非用户明确要求。
2. **统一走 Magpie MCP**：调用 `magpie-image-bridge` 的 `generate_magpie_image`（返回 `id` 时用 `magpie_image_result` 等待，不要重复发起）。
3. **未指定模型时先弹窗选择**：调用 `ask_question` 弹出你在 `models.json` 中配置的生图预设（推荐项加 `(Recommended)`），等用户点击后再生成。
4. **已指定模型时直接生成**：按用户提到的模型简称直接映射对应预设 ID 调用。

## 二、视频生成
1. **统一走 Magpie MCP**：调用 `magpie-image-bridge` 的 `generate_magpie_video`（支持 `image` 首帧、`last_frame` 尾帧、`reference_images` 参考图，本地路径会自动转码；返回 `id` 时循环调用 `magpie_image_result` 等待 MP4 下载完成）。
2. **未指定模型时先弹窗选择**：调用 `ask_question` 弹出你在 `models.json` 中配置的 `video_presets` 选项，等用户点击后再生成。
3. **已指定模型时直接生成**：按用户提到的视频模型简称直接映射对应预设 ID 调用。
