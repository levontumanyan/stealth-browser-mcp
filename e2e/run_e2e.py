#!/usr/bin/env python3
"""Agent-level e2e runner for the stealth-browser MCP.

Spawns a fresh OpenCode subagent with the frozen prompt in e2e/prompt.md,
parses its structured E2E_REPORT, audits the session transcript with
stealth-browser-audit, and writes a scorecard JSON to e2e/runs/.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
AUDIT = REPO / "bin" / "stealth-browser-audit"
E2E_DIR = REPO / "e2e"
RUNS_DIR = E2E_DIR / "runs"

MIN_RESULTS = 5
DEFAULT_TIMEOUT = 1800

REPORT_KEYS = [
    "status",
    "search_executed",
    "results_count",
    "results_extracted",
    "search_url",
    "terms_results",
    "job_titles",
    "notes",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="Subagent wall-clock budget in seconds (default: %(default)s)")
    parser.add_argument("--prompt", type=Path, default=Path("prompt.md"), help="Frozen prompt file inside e2e/ to run (default: %(default)s)")
    parser.add_argument("--baseline", type=Path, help="Scorecard JSON to diff audit counters against")
    parser.add_argument("--save-baseline", type=Path, help="Also write this run's scorecard to PATH as the new baseline")
    parser.add_argument("--keep-transcript", action="store_true", help="Print the full subagent reply before the verdict")
    parser.add_argument("--model", help="opencode run --model override (defaults to opencode config default)")
    return parser.parse_args()


def run_subagent(prompt: str, timeout: int, model: str | None) -> tuple[str, str]:
    cmd = [
        "opencode", "run", "--format", "json", "--auto", "--archived",
        "--title", "stealth-browser-e2e", prompt,
    ]
    if model:
        cmd[2:2] = ["--model", model]
    proc = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"opencode run failed (rc={proc.returncode}): {proc.stderr[-2000:]}")
    session_ids = re.findall(r"ses_[0-9A-Za-z]+", proc.stdout)
    texts = []
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "text":
            texts.append(event.get("part", {}).get("text", ""))
    return (session_ids[0] if session_ids else ""), "\n".join(texts)


def parse_report(reply: str) -> dict:
    match = re.search(r"E2E_REPORT\n(.+?)(?:\n```|\n\n|\Z)", reply, re.DOTALL)
    if match is None:
        return {}
    report = {}
    for line in match.group(1).splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if key not in REPORT_KEYS:
            continue
        value = value.strip()
        if key in ("results_count", "results_extracted"):
            try:
                value = int(value)
            except ValueError:
                value = 0
        if key == "terms_results":
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                value = {}
        if key == "job_titles":
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                value = []
        report[key] = value
    return report


def child_sessions(parent_id: str) -> list[str]:
    import glob
    import sqlite3
    child_ids: list[str] = []
    for db_path in glob.glob(str(Path.home() / ".local" / "share" / "opencode" / "opencode*.db")):
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        except sqlite3.Error:
            continue
        try:
            rows = con.execute("SELECT id FROM session_v2 WHERE parent_id = ?", (parent_id,)).fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            con.close()
        child_ids.extend(row[0] for row in rows)
    return child_ids


def audit_session(session_id: str) -> dict:
    ids = ",".join([session_id, *child_sessions(session_id)])
    proc = subprocess.run(
        [str(AUDIT), "--session", ids, "--json"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"stealth-browser-audit failed: {proc.stderr[-2000:]}")
    return json.loads(proc.stdout)


def check(report: dict, audit: dict, session_id: str) -> tuple[list[dict], bool]:
    checks = []
    def add(name, ok, detail):
        checks.append({"check": name, "ok": ok, "detail": detail})

    add("session_captured", bool(session_id), f"session_id={session_id or 'MISSING'}")
    add("report_block", bool(report), "E2E_REPORT block present" if report else "missing from reply")
    add("status_pass", report.get("status") == "PASS", f"status={report.get('status', 'MISSING')}")
    add("search_executed", report.get("search_executed") == "yes", f"search_executed={report.get('search_executed', 'MISSING')}")
    extracted = report.get("results_extracted") or 0
    add("min_results_extracted", isinstance(extracted, int) and extracted >= MIN_RESULTS, f"results_extracted={extracted}")
    titles = report.get("job_titles")
    add("job_titles_populated", bool(titles), f"{len(titles) if titles else 0} titles")
    terms = report.get("terms_results")
    if isinstance(terms, dict) and terms:
        missing = [t for t, n in terms.items() if not isinstance(n, int) or n < 1]
        add("all_terms_matched", not missing, f"{len(terms)} terms; no results for: {missing or 'none'}")
    else:
        add("all_terms_matched", True, "terms_results not part of this scenario")
    summary = audit.get("summary", {})
    add("audit_captured_calls", summary.get("total_calls", 0) > 0, f"total_calls={summary.get('total_calls')}")
    errors = audit.get("errors", {}).get("by_type", {})
    hard_errors = {k: v for k, v in errors.items() if k != "wait_timeout"}
    add("no_hard_errors", not hard_errors, f"errors={hard_errors or 'none'} wait_timeout={errors.get('wait_timeout', 0)} (soft)")
    add("no_mcp_timeouts", summary.get("mcp_timeouts_3m", 0) == 0, f"mcp_timeouts_3m={summary.get('mcp_timeouts_3m')}")
    add("no_evaluate_js_calls", summary.get("evaluate_js_calls", 0) == 0, f"evaluate_js_calls={summary.get('evaluate_js_calls')}")
    return checks, all(c["ok"] for c in checks)


def main() -> int:
    args = parse_args()
    prompt_path = E2E_DIR / args.prompt
    prompt = prompt_path.read_text()
    prompt_sha = hashlib.sha256(prompt.encode()).hexdigest()

    print(f"Dispatching subagent (prompt sha256 {prompt_sha[:12]}, timeout {args.timeout}s)...", flush=True)
    try:
        session_id, reply = run_subagent(prompt, args.timeout, args.model)
    except subprocess.TimeoutExpired:
        print(f"FAIL: subagent exceeded {args.timeout}s", file=sys.stderr)
        return 2

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc)
    report = parse_report(reply)
    audit = audit_session(session_id) if session_id else {}
    checks, passed = check(report, audit, session_id)

    scorecard = {
        "schema_version": 1,
        "timestamp": started.isoformat(),
        "prompt_sha256": prompt_sha,
        "session_id": session_id,
        "verdict": "PASS" if passed else "FAIL",
        "checks": checks,
        "report": report,
        "audit_summary": audit.get("summary", {}),
        "audit_hard_errors": sum(v for k, v in audit.get("errors", {}).get("by_type", {}).items() if k != "wait_timeout"),
    }
    out_path = RUNS_DIR / f"{started.strftime('%Y%m%dT%H%M%SZ')}-{session_id[:12] or 'nosession'}.json"
    out_path.write_text(json.dumps(scorecard, indent=2) + "\n")
    if args.save_baseline:
        args.save_baseline.write_text(json.dumps(scorecard, indent=2) + "\n")

    if args.keep_transcript:
        print("\n===== SUBAGENT REPLY =====")
        print(reply)

    print("\n===== SCORECARD =====")
    for check_ in checks:
        mark = "ok" if check_["ok"] else "FAIL"
        print(f"  [{mark}] {check_['check']}: {check_['detail']}")
    summary = audit.get("summary", {})
    print(f"  audit: calls={summary.get('total_calls')} errors={summary.get('total_errors')} "
          f"evaluate_js={summary.get('evaluate_js_calls')} slow={summary.get('slow_non_timeout_calls')} "
          f"timeouts={summary.get('mcp_timeouts_3m')}")
    print(f"  scorecard: {out_path}")

    if args.baseline:
        base = json.loads(args.baseline.read_text())
        for key in ("audit_hard_errors", "evaluate_js_calls", "mcp_timeouts_3m"):
            base_val, run_val = base.get(key, 0), scorecard.get(key, 0)
            if run_val > base_val:
                passed = False
                print(f"  [FAIL] baseline regression {key}: {run_val} > {base_val}")
        for key in ("slow_non_timeout_calls",):
            base_val, run_val = base.get("audit_summary", {}).get(key, 0), scorecard["audit_summary"].get(key, 0)
            if run_val > base_val:
                passed = False
                print(f"  [FAIL] baseline regression {key}: {run_val} > {base_val}")

    print(f"\nVERDICT: {scorecard['verdict']}" if passed else "\nVERDICT: FAIL")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
