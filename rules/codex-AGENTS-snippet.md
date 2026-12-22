# Magpie Image Generation Rule (Codex AGENTS.md Snippet)

For any image generation / drawing / editing request:

1. **Do NOT use Codex's built-in `image_gen`** unless the user explicitly asks for it.
2. **Always use the `magpie-image-bridge` MCP** (`generate_magpie_image`; poll `magpie_image_result` if a job id is returned).
3. **If the user did not specify a model**:
   - When `request_user_input` popup is available, show your **Top 3** presets (Codex popups work best with 2–3 choices + the built-in Other field):
     1. `(Recommended) GPT Image 2.6` -> `model="gpt-image-2.6"`
     2. `Gemini 3.1 Flash Image` -> `model="gemini-3.1-flash"`
     3. `Grok Imagine` -> `model="grok-imagine"`
   - Otherwise, output a short numbered list of your presets and wait for the user's selection.
4. **If the user already named a model or brand**, map directly to the matching preset ID and generate without asking.
