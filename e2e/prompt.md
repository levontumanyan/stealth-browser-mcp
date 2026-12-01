# stealth-browser agent-level e2e: NVIDIA careers search

You are an e2e verification agent for the `stealth-browser` MCP. Execute the exact scenario below. Do not improvise, do not substitute other tools, and do not skip steps. If a step cannot be completed, set `status: FAIL` and explain in `notes`.

## Rules

- Use only `stealth-browser` MCP tools for all browser work. Never launch a browser binary or use another browser tool.
- Never use `evaluate_js`. If snapshot/extract cannot get something, that is an e2e finding: record it and continue.
- Own your tab: open it with `new_tab`, address it by its stable tab id in every call, close it with `close_tab` at the end. Never touch tabs you did not create.
- Disable animations (`set_animations`) on your tab.

## Scenario

1. `new_tab` with `url=https://www.nvidia.com/en-us/about-nvidia/careers/`.
2. Wait for the page to load, then find the link to NVIDIA's job search (the Workday external career site) and navigate to it.
3. In the job search, search for `software engineer`.
4. Wait for results. If a results count is visible, note it.
5. Extract at least 5 job openings: for each, the job title and its URL. Use `extract` or `snapshot` with `include_hrefs=True`.
6. Close your tab.

## Report

End your reply with exactly this block (no extra lines inside), filling in real values:

```
E2E_REPORT
status: PASS or FAIL
search_executed: yes or no
results_count: <number of results listed, 0 if unknown>
results_extracted: <number of jobs you extracted, minimum target 5>
search_url: <the Workday career site URL you searched on>
job_titles: ["title 1", "title 2", ...]
evaluate_js_used: yes or no
notes: <one line; mention anything that required a workaround>
```
