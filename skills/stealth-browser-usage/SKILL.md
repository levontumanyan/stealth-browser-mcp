---
name: stealth-browser-usage
description: Workflow decisions for the stealth-browser MCP that are not in the served cheat-sheet — shared-daemon etiquette, owned tabs, subagent delegation, and when to reach past snapshot/extract. Read the server's instructions first for tool signatures and universal rules.
user_invocable: true
---

# Stealth-Browser Usage

The server delivers a tool cheat-sheet as its `instructions` and via `instructions://cheatsheet`. Read that once for signatures and universal rules: browser posture, `wait_for_human` at auth gates, `tab=-1`, `status()` for tab IDs, and the `snapshot`/`extract`/`batch` preference. This skill covers only what the cheat-sheet does not.

## Shared Daemon Etiquette

- The daemon is shared with sibling agents and parent sessions. Do not call `close_browser` or `restart_browser` unless the user explicitly asks.
- Keep work in an owned tab: `new_tab` → pin every call to its returned `tab_id` → `close_tab` only that tab.

## Ref Lifetime

- `snapshot()` assigns `data-sb-ref` values (`e0`, `e1`, ...) that persist for the document lifetime: surviving elements keep the same ref across calls, filter/selector changes, and SPA route changes. Newly inserted elements get fresh, monotonic refs.
- Refs are sparse and non-positional. An element first seen under a narrow `filter` or `viewport_only` scope may have a high number; document order of rows does not imply ref order. Never infer DOM position from `eN`.
- Navigation and reload destroy the document, so refs reset; take a fresh snapshot after either. `window.__sbDocId` holds the per-document nonce used to detect that reset.

## When To Delegate

- Multi-step portal navigation, scraping, paginated reads, and forms go to the `stealth-browser-subagent` skill, so verbose snapshots and DOM payloads stay out of parent context.

## Act And Verify In One Round Trip

- After a state-changing action, the action response already carries the delta (`[+]`/`[~]`/`[-]` or `no changes`) — `snap_diff` defaults ON for `click`/`type`/`batch`, so the act → verify loop costs one call instead of two. Snapshot the page once to set the baseline, then act.
- `batch(...)` runs the whole sequence and emits ONE combined delta after the final step, not a delta per step.
- When no usable prior snapshot exists or the page/document changed, the action skips the delta with a short distinct note (`no cached snapshot in this session`, `unstable page / document rewrite`, ...) and never degrades into a full-tree dump. Pass `snap_diff=False` to disable the delta entirely.

## Repeat Snapshots

- `snapshot()` is delta-by-default: a repeat snapshot on the same (client session, tab) returns only `[+]` added, `[~]` changed, and `[-]` removed elements with a self-describing header (`vs baseline Ns ago, tab tN`) and a `[context: baseline Ns old, M snapshots this session]` trailer. Pass `diff=False` for a full snapshot.
- The first snapshot, a URL/document change, a scope change, or a near-total rewrite falls back to a full snapshot with a short `diff fallback:` note. Keep the same selector/filter/viewport flags across calls so the cache stays comparable.
- If you need the full text again (for example before a handoff), call `snapshot(diff=False)`; both paths refresh the per-tab cache.

## Reaching Past The Basics

- `state(...)` for in-memory framework stores (Next.js, Nuxt, Redux, React, Vue, Apollo, React Query).
- `fetch(...)` for authenticated JSON APIs and direct-to-disk downloads.
- `wait_for(...)` instead of JS polling loops.
- `evaluate_js(...)` only for targeted reads not covered by `snapshot`/`extract`/`get_content`; `main_world=True` only for page-world globals.
- Form writes via `batch`: `set_checked` for checkboxes/radios, `select_option`/`select` for dropdowns (native `<select>` and custom aria comboboxes/listboxes). Never evaluate_js to write form state.
