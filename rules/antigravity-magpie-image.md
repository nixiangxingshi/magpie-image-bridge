# Magpie Image Generation Rule (Antigravity)

For any image generation / drawing / editing request:

1. **Do NOT use the built-in `image-generator` subagent** unless the user explicitly asks for it.
2. **Always use the `magpie-image-bridge` MCP** (`generate_magpie_image`; poll `magpie_image_result` if a job id is returned).
3. **If the user did not specify a model**, call `ask_question` first with your curated preset options (mark your default as `(Recommended)`) and wait for the user's click before calling `generate_magpie_image`.
4. **If the user already named a model or brand** (e.g., "with GPT", "with Gemini", "with Grok", "with Qwen"), map directly to the matching preset ID and generate without asking.
