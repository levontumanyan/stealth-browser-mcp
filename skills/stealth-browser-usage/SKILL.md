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

## When To Delegate

- Multi-step portal navigation, scraping, paginated reads, and forms go to the `stealth-browser-subagent` skill, so verbose snapshots and DOM payloads stay out of parent context.

## Act And Verify In One Round Trip

- After a state-changing action on a page you already snapshotted, prefer `click(snap_diff=True)` / `type(snap_diff=True)` over a full `snapshot(diff=True)` follow-up. The action response gains only the delta (`[+]`/`[~]`/`[-]` or `no changes`), so the act → verify loop costs one call instead of two.
- `batch(..., snap_diff=True)` runs the whole sequence and emits ONE combined delta after the final step, not a delta per step.
- `snap_diff` is off by default. It skips with a short note when no usable prior snapshot exists or the page/document changed; it never degrades into a full-tree dump. Snapshot the page first, then use diffs for incremental changes.

## Reaching Past The Basics

- `state(...)` for in-memory framework stores (Next.js, Nuxt, Redux, React, Vue, Apollo, React Query).
- `fetch(...)` for authenticated JSON APIs and direct-to-disk downloads.
- `wait_for(...)` instead of JS polling loops.
- `evaluate_js(...)` only for targeted reads not covered by `snapshot`/`extract`/`get_content`; `main_world=True` only for page-world globals.
