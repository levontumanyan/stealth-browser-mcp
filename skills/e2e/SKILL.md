---
name: e2e
description: Run the stealth-browser agent-level e2e (resume-aligned NVIDIA careers searches via frozen prompt → OpenCode subagent → transcript audit → scorecard). Use before pushing stealth-browser changes, when asked to "run the e2e" or verify the browser end-to-end, or to compare a run against a stored baseline scorecard.
---

# stealth-browser agent-level e2e

Run from the repo root (or anywhere; paths are resolved relative to the script):

```sh
uv run e2e/run_e2e.py
uv run e2e/run_e2e.py --timeout 900
uv run e2e/run_e2e.py --baseline e2e/baseline.json --save-baseline e2e/baseline.json
uv run e2e/run_e2e.py --keep-transcript
```

- The prompt is frozen in `e2e/prompt.md` (resume-aligned NVIDIA careers searches); never paraphrase or inline it. Edit the file (and commit) when the scenario changes — each scorecard records its sha256.
- The runner spawns a fresh archived OpenCode session with `--auto`, parses the structured `E2E_REPORT` block, audits the session transcript with `bin/stealth-browser-audit --session <id> --json`, and writes `e2e/runs/<timestamp>-<session>.json`.
- Verdict requires: session captured, report parsed, status PASS, search executed, ≥5 jobs extracted, zero `evaluate_js` (both self-reported and audited), zero audit errors and MCP timeouts.
- `--baseline` fails the run if error/timeout/slow counters regress above the stored baseline.
- Typical wall time is several minutes; the default timeout is 1800s. An exit code 2 means the subagent timed out, not that checks failed.
- Scorecards are plain JSON — diff two `e2e/runs/` files to see drift across sessions.
