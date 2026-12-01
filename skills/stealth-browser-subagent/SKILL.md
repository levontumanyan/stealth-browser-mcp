---
name: stealth-browser-subagent
description: Delegate multi-step, portal-heavy, or scraping browser tasks to an isolated subagent using stealth-browser with stable tab ownership (new_tab -> tab="tN" -> close_tab), keeping raw DOM/HTML/snapshot payloads out of the parent context.
user_invocable: true
---

# Stealth-Browser Subagent Delegation

Isolate multi-step portal navigation, paginated scraping, multi-screen forms, and statement downloads in a dedicated subagent so verbose `snapshot`, `get_content`, `extract`, `screenshot`, and `fetch` outputs stay out of parent context.

## Parent Delegation

Launch a subagent via `invoke_subagent` (`TypeName: "self"`, `Role: "Browser Subagent"`) with **model tiering**:
- Default to `Model: "flash"` for routine navigation, portal checks, form fills, downloads, and scraping.
- Reserve `Model: "inherit"` for complex reasoning or ambiguous multi-step decisions.

Give the subagent a self-contained brief specifying:
- Target URL(s) and exact data, actions, or file downloads required.
- Required return format (compact JSON, Markdown table, or saved file paths — no raw DOM/HTML dumps).
- Tab-isolation contract: open an owned tab, pin every call to its `tab_id`, leave sibling tabs untouched, and close only the owned tab (`close_tab(tab="tN")`) before replying. Under the shared daemon, subagents must never call `close_browser` (or `restart_browser` / `set_headless` unless explicitly asked).
- Human-handoff rule: invoke `wait_for_human` on any login, 2FA, or CAPTCHA gate.

## Subagent Execution Workflow

1. **Read the schema cheat-sheet once**:
   - Read the server's served `instructions` (or the `instructions://cheatsheet` resource) once instead of reading individual tool `.json` schemas. Some clients mirror this to a local instructions file.
2. **Open and pin an owned tab**:
   - Call `new_tab(url="<target>", block_media=True)` (omit `block_media` when charts, images, or visual verification are needed).
   - Record the returned `tab_id=tN` and pass `tab="tN"` on every subsequent `stealth-browser` call. Never switch to or modify other open tabs.
3. **Hand off gates cleanly without stealing focus**:
   - Chromium runs headed in the background by default and never takes focus; never call `set_headless()` unless explicitly asked.
   - If login, 2FA, or CAPTCHA blocks progress, call `wait_for_human(reason="<action needed>", url_contains="<post-auth path>", tab="tN")` (or `selector=...` / `url_not_contains=...`). It sends a macOS notification naming the tab (switching to headed only if the browser currently runs headless) and resumes once the condition matches.
4. **Prefer structured, compact, low-roundtrip tools**:
   - `extract(container_selector=..., fields={...}, tab="tN")` for repeated cards, listings, table rows, or reading form input values (`fields={"price": "@value #priceInput"}`) instead of `evaluate_js`.
   - `state(tab="tN")` for Next.js, Nuxt, Redux, React Fiber, Vue, Apollo, or React Query in-memory stores.
   - `snapshot(tab="tN")` (with optional `filter="..."` and/or `viewport_only=True` to narrow interactive refs `e0`, `e1`), followed by `batch(actions=[...], tab="tN")` for multi-step clicks/fills. The snapshot delta cache is per client session and tab: take the baseline `snapshot` once per owned tab, then use `diff=True` / `snap_diff=True` within the same session; a `diff fallback: no prior snapshot` note on a fresh client session just means no baseline was taken yet — it is not a failure or a sign that diffing is unavailable.
   - `get_content(tab="tN")` (with optional `filter="..."` and/or `offset=...` for filtered or paginated text reads instead of dumping full pages).
   - `fetch(url=..., save_path=..., tab="tN")` for authenticated JSON APIs or binary/PDF/blob downloads directly to disk.
   - `evaluate_js(expression=..., tab="tN")` for targeted DOM reads; pass `main_world=True` only for custom page-world globals not covered by `state()`.
   - `wait_for(selector=..., text=..., url_contains=..., tab="tN")` instead of JS polling loops.
5. **Clean up and report concisely**:
   - Call `close_tab(tab="tN")` when finished (skip only if the user explicitly asked to keep the tab open). Never call `close_browser` (and avoid `restart_browser` or `set_headless` unless explicitly asked) — the shared daemon serves sibling agents and parent sessions.
   - Return only the distilled structured data, action confirmation, and any saved file paths.
