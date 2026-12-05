#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Audit local AGY transcripts and OpenCode databases for stealth-browser usage, errors, latency, and workarounds."""

import argparse
import collections
import concurrent.futures
import datetime
import json
import os
import re
import sqlite3
import statistics
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Optional

SCHEMA_VERSION = 1
CACHE_SCHEMA_VERSION = 4

BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"
SUMMARY_DB = Path.home() / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
OPENCODE_DIR = Path.home() / ".local" / "share" / "opencode"
CACHE_DIR = Path.home() / ".cache" / "stealth-browser-audit"

KNOWN_TOOLS = (
	"status",
	"keep_alive",
	"navigate",
	"new_tab",
	"set_media",
	"set_animations",
	"snapshot",
	"batch",
	"get_content",
	"click",
	"type",
	"press_key",
	"scroll",
	"screenshot",
	"fetch",
	"state",
	"evaluate_js",
	"switch_tab",
	"close_tab",
	"close_browser",
	"restart_browser",
	"set_headless",
	"extract",
	"wait_for",
	"wait_for_human",
	"downloads",
	"network_requests",
	"console_logs",
	"cli:kill_all",
	"cli:daemon_stop",
)

SOFT_OUTCOMES = frozenset({"set_headless_refused", "snapshot_empty", "state_empty"})

AUTH_KEYWORDS = (
	"2fa",
	"mfa",
	"log in",
	"login",
	"sign in",
	"captcha",
	"passcode",
	"apple passwords",
)
AUTH_RE = re.compile("|".join(re.escape(k) for k in AUTH_KEYWORDS), re.IGNORECASE)
AGY_FILE_NEEDLES = (
	b"stealth-browser",
	b"chrome-devtools",
	b"playwright",
	b'"browser"',
	b'\\"browser\\"',
)

HEADER_LINE_RE = re.compile(r"^(Created At|Completed At):\s*(\S+)\s*$")
NET_ERR_RE = re.compile(r"(net::ERR_[A-Z0-9_]+)")
VALIDATION_RE = re.compile(
	r"validation error for\s+(\S+)\s*\n\s*([^\n]+)",
	re.IGNORECASE,
)
INVALID_ARGS_TOOL_RE = re.compile(r'invalid arguments for tool \\?"([^"\\]+)\\?"', re.IGNORECASE)
OPENCODE_VALIDATION_RE = re.compile(
	r'invalid arguments for tool \\?"[^"\\]+\\?"\s*:\s*(?:\\n|\s)*-\s*([A-Za-z0-9_.-]+)\s*:\s*([^\n]+)',
	re.IGNORECASE,
)
URL_HOST_RE = re.compile(r"https?://([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})")
STEALTH_OPENCODE_RE = re.compile(
	r"^(?:mcp__)?stealth[-_]browser(?:__|:|_|\.)([a-z0-9_]+)$",
	re.IGNORECASE,
)
NESTED_EXECUTE_RE = re.compile(r'tools\[\s*["\']stealth[-_]browser["\']\s*\]\.\s*([a-zA-Z0-9_]+)\s*\(')
CLI_RUNNER_RE = r"(?:python\d*|uv\s+run\s+(?:--with\s+\S+\s+)*(?:python\d*|--script)?)"
NESTED_SHELL_RE = re.compile(
	r"(?:^|[;&|(]\s*|\n\s*)(?:" + CLI_RUNNER_RE + r"\s+)?(?:\S*/)?stealth[-_]browser(?:[-_](?:job|batch)|_cli\.py|_batch\.py)?(?![\w-])(?P<rest>[^\n;&|]*)",
	re.MULTILINE,
)
CLI_STOP_FLAGS_RE = re.compile(r"--(kill-all|daemon-stop)\b", re.IGNORECASE)
JOB_CLI_CALLS_PATH_RE = re.compile(r"""--calls[= ](?:"([^"]+)"|'([^']+)'|([^\s;&|'"]+))""")
JOB_CLI_CD_RE = re.compile(r"""(?:^|[;&|]\s*)cd\s+(?:"([^"]+)"|'([^']+)'|(\S+))""")
JSONRPC_TOOLS_CALL_RE = re.compile(r'"method"\s*:\s*"tools/call"')
JSONRPC_TOOL_NAME_RE = re.compile(r'"name"\s*:\s*"([a-zA-Z0-9_]+)"')
SNAPSHOT_ROW_RE = re.compile(r"\|\s*e?\d+\s*\|")
AGY_OVERFLOW_RE = re.compile(
	r"(?:output was large and was saved to:|full output in a file at)\s*(file://\S+)",
	re.IGNORECASE,
)


def parse_since(spec: Optional[str]) -> Optional[datetime.datetime]:
	if not spec:
		return None
	s = spec.strip()
	now = datetime.datetime.now(datetime.timezone.utc)
	m = re.fullmatch(r"(\d+)\s*([dhmw])", s.lower())
	if m:
		val = int(m.group(1))
		unit = m.group(2)
		delta = {
			"m": datetime.timedelta(minutes=val),
			"h": datetime.timedelta(hours=val),
			"d": datetime.timedelta(days=val),
			"w": datetime.timedelta(weeks=val),
		}[unit]
		return now - delta
	try:
		dt = datetime.datetime.fromisoformat(s)
		if dt.tzinfo is None:
			dt = dt.replace(tzinfo=datetime.datetime.now().astimezone().tzinfo)
		return dt.astimezone(datetime.timezone.utc)
	except ValueError as exc:
		raise argparse.ArgumentTypeError(
			f"Invalid --since value {spec!r}. Use e.g. 7d, 30d, 24h, or YYYY-MM-DD."
		) from exc


def parse_ts(value: Any) -> Optional[datetime.datetime]:
	if value is None or value == "":
		return None
	if isinstance(value, (int, float)):
		ts = value / 1000.0 if value > 1e11 else float(value)
		try:
			return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
		except (OSError, OverflowError, ValueError):
			return None
	if isinstance(value, str):
		s = value.strip()
		if s.endswith("Z"):
			s = s[:-1] + "+00:00"
		try:
			dt = datetime.datetime.fromisoformat(s)
			if dt.tzinfo is None:
				dt = dt.replace(tzinfo=datetime.datetime.now().astimezone().tzinfo)
			return dt.astimezone(datetime.timezone.utc)
		except ValueError:
			return None
	return None


def unquote(val: Any) -> Any:
	if isinstance(val, str):
		try:
			return json.loads(val)
		except Exception:
			return val
	return val


def unwrap_result_json(body: str) -> str:
	s = body.strip()
	if not (s.startswith("{") and s.endswith("}") and '"result"' in s):
		return body
	try:
		obj = json.loads(s)
	except Exception:
		return body
	result = obj.get("result") if isinstance(obj, dict) else None
	return result if isinstance(result, str) and result else body


def expand_agy_overflow(body: str) -> tuple[str, bool]:
	m = AGY_OVERFLOW_RE.search(body)
	if not m:
		return body, False
	raw = m.group(1).rstrip(".,;:)]}'\">")
	parsed = urllib.parse.urlparse(raw)
	path = Path(urllib.parse.unquote(parsed.path)) if parsed.scheme == "file" else Path(raw)
	try:
		resolved = path.resolve()
		if not (resolved.is_file() and resolved.is_relative_to(BRAIN_DIR.resolve())):
			return body, False
		content = resolved.read_text(encoding="utf-8", errors="ignore").strip()
	except OSError:
		return body, False
	if not content:
		return body, False
	return content, True


def normalize_args(raw: Any) -> dict[str, Any]:
	val = unquote(raw)
	if isinstance(val, str):
		try:
			val = json.loads(val)
		except Exception:
			return {}
	return val if isinstance(val, dict) else {}


def strip_agy_headers(text: str) -> tuple[str, Optional[datetime.datetime], Optional[datetime.datetime]]:
	if not text:
		return "", None, None
	created: Optional[datetime.datetime] = None
	completed: Optional[datetime.datetime] = None
	pos = 0
	n = len(text)
	while pos < n and (text.startswith("Created At:", pos) or text.startswith("Completed At:", pos)):
		nl = text.find("\n", pos)
		line = text[pos:] if nl == -1 else text[pos:nl]
		m = HEADER_LINE_RE.match(line)
		if not m:
			break
		label, ts_str = m.group(1), m.group(2)
		if label == "Created At" and created is None:
			created = parse_ts(ts_str)
		elif label == "Completed At" and completed is None:
			completed = parse_ts(ts_str)
		pos = n if nl == -1 else nl + 1
	body = text[pos:].strip()
	if "\r" in body:
		body = body.replace("\r\n", "\n")
	return body, created, completed


def matches_any_prefix(session_id: str, prefixes: list[str]) -> bool:
	for prefix in prefixes:
		if session_id == prefix or session_id.startswith(prefix):
			return True
	return False


def should_audit_session(session_id: str, includes: list[str], excludes: list[str]) -> bool:
	if includes and not matches_any_prefix(session_id, includes):
		return False
	if excludes and matches_any_prefix(session_id, excludes):
		return False
	return True


def load_agy_titles() -> dict[str, str]:
	titles: dict[str, str] = {}
	if not SUMMARY_DB.exists():
		return titles
	try:
		conn = sqlite3.connect(f"file:{SUMMARY_DB}?mode=ro", uri=True)
		cur = conn.cursor()
		tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")]
		ordered: list[str] = []
		if "conversation_summaries" in tables:
			ordered.append("conversation_summaries")
		for table in tables:
			if table == "conversation_summaries" or "_fts_" in table:
				continue
			ordered.append(table)
		for table in ordered:
			cols = [r[1] for r in cur.execute(f"PRAGMA table_info({table})")]
			id_col = "conversation_id" if "conversation_id" in cols else ("id" if "id" in cols else None)
			if id_col and "title" in cols:
				for cid, title in cur.execute(f"SELECT {id_col}, title FROM {table}"):
					if cid and title:
						key = str(cid)
						if key not in titles:
							titles[key] = str(title)
		conn.close()
	except Exception:
		pass
	return titles


def _iter_agy_transcripts(brain_dir: Path) -> list[tuple[str, str]]:
	entries: list[tuple[str, str]] = []
	try:
		with os.scandir(brain_dir) as it:
			for entry in it:
				if not entry.is_dir(follow_symlinks=False):
					continue
				logs_dir = os.path.join(entry.path, ".system_generated", "logs")
				full_path = os.path.join(logs_dir, "transcript_full.jsonl")
				if os.path.isfile(full_path):
					entries.append((entry.name, full_path))
					continue
				compact_path = os.path.join(logs_dir, "transcript.jsonl")
				if os.path.isfile(compact_path):
					entries.append((entry.name, compact_path))
	except OSError:
		return []
	entries.sort(key=lambda pair: pair[0])
	return entries


def _parse_agy_file(
	cid: str,
	path_str: str,
	since: Optional[datetime.datetime],
) -> Optional[tuple[str, datetime.datetime, list[tuple[dict[str, Any], list[str]]], bytes]]:
	try:
		st = os.stat(path_str)
	except OSError:
		return None
	file_dt = datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc)
	if since is not None and file_dt < since:
		return None
	try:
		raw_bytes = Path(path_str).read_bytes()
	except OSError:
		return None
	if not any(needle in raw_bytes for needle in AGY_FILE_NEEDLES):
		return None

	lines = raw_bytes.splitlines()
	turns: list[tuple[dict[str, Any], list[str]]] = []
	n = len(lines)
	for i in range(n):
		line = lines[i]
		if b'"tool_calls"' not in line:
			continue
		if b'"call_mcp_tool"' not in line and b'"read_file"' not in line and b'"invoke_subagent"' not in line:
			continue
		try:
			step = json.loads(line)
		except Exception:
			continue
		tcs = step.get("tool_calls")
		if not tcs:
			continue
		generics: list[str] = []
		j = i + 1
		while j < n:
			l2 = lines[j]
			if b'"PLANNER_RESPONSE"' in l2:
				try:
					s2 = json.loads(l2)
				except Exception:
					j += 1
					continue
				stype = s2.get("type")
				if stype == "PLANNER_RESPONSE":
					break
				if stype == "GENERIC":
					generics.append(str(s2.get("content", "")))
			elif b'"GENERIC"' in l2:
				try:
					s2 = json.loads(l2)
				except Exception:
					j += 1
					continue
				if s2.get("type") == "GENERIC":
					generics.append(str(s2.get("content", "")))
			j += 1
		turns.append((step, generics))
	return cid, file_dt, turns, raw_bytes


def _build_opencode_filters(
	cur: sqlite3.Cursor,
	table: str,
	includes: list[str],
	since: Optional[datetime.datetime],
	sess_table: Optional[str] = None,
) -> tuple[str, list[Any]]:
	clauses: list[str] = []
	params: list[Any] = []
	if includes and len(includes) <= 200:
		inc_parts: list[str] = []
		for prefix in includes:
			if not prefix:
				continue
			upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
			inc_parts.append("(session_id >= ? AND session_id < ?)")
			params.extend((prefix, upper))
		if inc_parts:
			clauses.append("(" + " OR ".join(inc_parts) + ")")
	if since is not None:
		pushed_session_time = False
		if sess_table:
			sess_cols = {r[1] for r in cur.execute(f"PRAGMA table_info({sess_table})")}
			if "time_updated" in sess_cols:
				sample = cur.execute(
					f"SELECT time_updated FROM {sess_table} WHERE time_updated IS NOT NULL LIMIT 1"
				).fetchone()
				if sample is not None and isinstance(sample[0], (int, float)):
					cutoff_s = since.timestamp() - 3600.0
					cutoff = cutoff_s * 1000.0 if sample[0] > 1e11 else cutoff_s
					clauses.append(
						f"session_id IN (SELECT id FROM {sess_table} WHERE time_updated IS NULL OR time_updated >= ?)"
					)
					params.append(cutoff)
					pushed_session_time = True
		if not pushed_session_time:
			sample = cur.execute(
				f"SELECT time_created FROM {table} WHERE time_created IS NOT NULL LIMIT 1"
			).fetchone()
			if sample is not None and isinstance(sample[0], (int, float)):
				cutoff_s = since.timestamp() - 3600.0
				cutoff = cutoff_s * 1000.0 if sample[0] > 1e11 else cutoff_s
				clauses.append("(time_created IS NULL OR time_created >= ?)")
				params.append(cutoff)
	return (" AND ".join(clauses), params)


def harness_validation_tool(body: str) -> Optional[str]:
	"""Return the tool named by a harness-side `Invalid arguments for tool "<name>"` payload, if any.

	Search is bounded to the head window like every other classify_outcome heuristic, so a body
	that merely quotes an invalid-args payload deep inside is not reclassified on the quote.
	"""
	m = INVALID_ARGS_TOOL_RE.search(body[:350])
	if not m:
		return None
	named = m.group(1).strip()
	nested = STEALTH_OPENCODE_RE.match(named)
	return (nested.group(1) if nested else named).lower()


def classify_outcome(tool: str, body: str, explicit_error: bool = False) -> Optional[str]:
	if not body:
		return "other_error" if explicit_error else None
	named = harness_validation_tool(body)
	if named is not None:
		# Harness-side schema errors (e.g. a malformed opencode execute call) get attached to the
		# nearest browser tool call; only count them when they name a stealth-browser tool.
		return "validation_error" if named in KNOWN_TOOLS else None
	bl = body.lower()
	head = bl[:350]

	if ("mcp tool call" in head and "timed out after" in head) or (
		"encountered error in step execution" in head and "context deadline exceeded" in head
	):
		return "mcp_timeout_3m"
	if "validation error for" in head:
		return "validation_error"
	if (
		"mcp server connection closed unexpectedly" in head
		or "failed to load: mcp server" in head
		or "server name stealth-browser failed to load" in head
	):
		return "mcp_server_disconnect"
	if bl.startswith("refusing to restart browser"):
		return "set_headless_refused"
	if bl.startswith("no interactive elements found"):
		return "snapshot_empty"
	if bl.startswith("no in-memory state stores"):
		return "state_empty"
	if bl.startswith("invalid tab index"):
		return "invalid_tab_index"
	if bl.startswith("element ") and "not found on page" in head:
		return "selector_not_found"
	if bl.startswith("disconnected:"):
		return "browser_disconnected"
	if bl.startswith("error clicking"):
		return "click_error"
	if bl.startswith("error typing"):
		return "type_error"
	if bl.startswith("wait timed out"):
		return "wait_timeout"
	if bl.startswith("navigation error:"):
		return "navigation_error"
	if bl.startswith("javascript execution error:"):
		return "js_error"
	if bl.startswith("batch failed"):
		return "batch_error"
	if bl.startswith(("error executing fetch:", "fetch error")):
		return "fetch_error"
	if bl.startswith("error capturing snapshot:"):
		return "snapshot_error"
	if bl.startswith("error detecting state:"):
		return "state_error"
	if bl.startswith(("error switching tab:", "error closing tab:", "error closing browser:", "error restarting browser:")):
		return "lifecycle_error"
	if bl.startswith(("error managing keep-alive:", "error updating media state:", "error pressing key", "error scrolling:", "error taking screenshot:", "error extracting content:", "error in wait_for:", "error extracting rows:", "error listing downloads:", "error listing network requests:", "error listing console logs:", "error during human handoff:")):
		return "tool_error"
	if tool == "status" and "(unresponsive / busy)" in bl:
		return "tab_unresponsive"
	if bl.startswith(("encountered error", "error ", "error:", "failed ")):
		if "disconnected" in head or "target page, context or browser has been closed" in head or "connection refused" in head:
			return "browser_disconnected"
		if "timed out" in head or "timeout" in head:
			return "tool_timeout"
		return "other_error"
	if explicit_error:
		if "timed out" in head or "timeout" in head:
			return "tool_timeout"
		return "other_error"
	return None


def parse_validation_signature(tool: str, body: str, raw_args: dict[str, Any]) -> str:
	passed = ",".join(sorted(str(k) for k in raw_args.keys())) if raw_args else "none"
	m = VALIDATION_RE.search(body)
	if m:
		field = m.group(2).strip().split()[0]
		return f"{tool}: field '{field}' (passed: {passed})"
	om = OPENCODE_VALIDATION_RE.search(body)
	if om:
		field = om.group(1).strip()
		reason = re.split(r"\s{2,}Arguments provided|\\n", om.group(2), maxsplit=1)[0].strip()
		if field == "root":
			return f"{tool}: root ({reason})"
		return f"{tool}: field '{field}' (passed: {passed})"
	return f"{tool}: field 'unknown_field' (passed: {passed})"


def detect_silent_param_mismatch(tool: str, raw_args: dict[str, Any]) -> Optional[str]:
	if "tab_index" in raw_args:
		return f"{tool}: unknown 'tab_index' (use 'tab')"
	return None


def classify_click_reason(outcome: str, body: str) -> str:
	if outcome in ("mcp_timeout_3m", "validation_error", "browser_disconnected", "mcp_server_disconnect"):
		return outcome
	bl = body.lower()
	if "invalid tab index" in bl:
		return "invalid_tab_index"
	if "timeout" in bl or "timed out" in bl:
		if "element is not visible" in bl or "not visible" in bl or "hidden" in bl:
			return "hidden_or_not_visible"
		if "intercepts pointer" in bl:
			return "intercepted_by_overlay"
		if "waiting for locator" in bl:
			return "locator_not_found_timeout"
		return "other_timeout"
	if "detached" in bl or "execution context was destroyed" in bl:
		return "detached_or_navigated"
	if "strict mode violation" in bl:
		return "strict_mode_violation"
	if "target page, context or browser has been closed" in bl or "disconnected" in bl:
		return "browser_disconnected"
	return "other"


def classify_status_reason(outcome: str, body: str) -> str:
	if outcome in ("mcp_timeout_3m", "validation_error", "tab_unresponsive", "browser_disconnected", "mcp_server_disconnect"):
		return outcome
	bl = body.lower()
	if "timed out" in bl:
		return "mcp_timeout_3m"
	if "unresponsive" in bl:
		return "tab_unresponsive"
	if "connection closed unexpectedly" in bl or "failed to load" in bl:
		return "mcp_server_disconnect"
	if "disconnected" in bl or "connection refused" in bl:
		return "browser_disconnected"
	return "other"


def classify_navigate_reason(outcome: str, body: str) -> str:
	if outcome in ("mcp_timeout_3m", "validation_error", "browser_disconnected", "mcp_server_disconnect"):
		return outcome
	m = NET_ERR_RE.search(body)
	if m:
		return m.group(1)
	bl = body.lower()
	if "service worker" in bl:
		return "service_worker_frame_error"
	if "timeout" in bl or "timed out" in bl:
		return "nav_timeout"
	if "target page, context or browser has been closed" in bl or "disconnected" in bl:
		return "browser_disconnected"
	return "other"


def classify_js_intent(expr: str) -> tuple[str, list[str]]:
	el = (expr or "").lower()
	flags: list[str] = []
	if "iframe" in el or "contentdocument" in el or "contentwindow" in el:
		flags.append("iframe")
	if "shadowroot" in el:
		flags.append("shadow_root")
	if "settimeout" in el or "new promise" in el or "mutationobserver" in el or "setinterval" in el:
		flags.append("wait_or_poll")
	if "download" in el or "blob:" in el or "createobjecturl" in el or "pdf" in el:
		flags.append("download_or_pdf")
	if "performance.getentries" in el or "console." in el:
		flags.append("console_or_perf")
	if "document.cookie" in el or "localstorage" in el or "sessionstorage" in el:
		flags.append("storage_or_cookies")

	if ".click(" in el or "new mouseevent" in el:
		intent = "js_click_workaround"
	elif ".value" in el and ("dispatchevent" in el or "input" in el or "change" in el or ".focus(" in el):
		intent = "js_fill_workaround"
	elif "fetch(" in el or "xmlhttprequest" in el:
		intent = "js_fetch_or_xhr"
	elif "shadowroot" in el or "contentdocument" in el or "iframe" in el:
		intent = "shadow_or_iframe"
	elif "blob:" in el or "createobjecturl" in el or ("download" in el and ("a." in el or "href" in el or "pdf" in el)):
		intent = "download_or_pdf_hack"
	elif "performance.getentries" in el or "console." in el:
		intent = "console_perf_network"
	elif "settimeout" in el or "new promise" in el or "mutationobserver" in el:
		intent = "wait_or_poll_hack"
	elif ("queryselectorall" in el or "document.links" in el) and ("href" in el or "a[" in el or "'a'" in el or '"a"' in el):
		intent = "extract_links"
	elif "innertext" in el or "textcontent" in el or "innerhtml" in el or "outerhtml" in el:
		intent = "extract_text_targeted"
	elif "scrollto" in el or "scrollinto" in el or "scrollby" in el or "scrollheight" in el or "scrolly" in el:
		intent = "scroll_control"
	elif "document.cookie" in el or "localstorage" in el or "sessionstorage" in el:
		intent = "storage_or_cookies"
	elif "location.href" in el or "document.title" in el or "window.location" in el or "history." in el:
		intent = "page_info_url_title"
	elif "queryselector" in el or "getelement" in el or "getboundingclientrect" in el or "getcomputedstyle" in el:
		intent = "dom_inspect_other"
	else:
		intent = "other"
	return intent, flags


def extract_domain(url: Any) -> Optional[str]:
	if not isinstance(url, str) or not url:
		return None
	u = url.strip()
	if u.startswith(("about:", "chrome:", "javascript:", "data:")):
		return None
	if "://" not in u and "." in u and " " not in u:
		u = "https://" + u
	host = urllib.parse.urlparse(u).netloc.lower()
	if ":" in host:
		host = host.split(":", 1)[0]
	if host in ("", "127.0.0.1", "localhost"):
		return None
	return host


def percentile(values: list[float], pct: float) -> float:
	if not values:
		return 0.0
	s = sorted(values)
	if len(s) == 1:
		return float(s[0])
	idx = (len(s) - 1) * (pct / 100.0)
	lo = int(idx)
	hi = min(lo + 1, len(s) - 1)
	frac = idx - lo
	return float(s[lo] * (1.0 - frac) + s[hi] * frac)


def extract_opencode_tool_name(raw_name: str) -> tuple[Optional[str], Optional[str]]:
	m = STEALTH_OPENCODE_RE.match(raw_name.strip())
	if m:
		return "stealth-browser", m.group(1)
	nl = raw_name.lower()
	if any(k in nl for k in ("playwright", "chrome-devtools", "chrome_devtools", "puppeteer", "browser_")):
		return "other", raw_name
	return None, None


def extract_opencode_output(item: dict[str, Any]) -> tuple[str, bool]:
	state = item.get("state") if isinstance(item.get("state"), dict) else {}
	err = state.get("error") or item.get("error") or ""
	status = str(state.get("status") or "").lower()
	parts: list[str] = []
	if err:
		parts.append(str(err))
	content = state.get("content")
	if isinstance(content, list):
		for chunk in content:
			if isinstance(chunk, dict) and chunk.get("text"):
				parts.append(str(chunk["text"]))
			elif isinstance(chunk, str):
				parts.append(chunk)
	elif isinstance(content, str) and content:
		parts.append(content)
	out = state.get("output") or item.get("output")
	if isinstance(out, dict):
		parts.append(json.dumps(out))
	elif isinstance(out, str) and out:
		parts.append(out)
	return "\n".join(parts).strip(), bool(err or status == "error")


def extract_opencode_item_time(item: dict[str, Any]) -> tuple[Optional[datetime.datetime], Optional[datetime.datetime]]:
	state = item.get("state") if isinstance(item.get("state"), dict) else {}
	t = state.get("time") if isinstance(state.get("time"), dict) else item.get("time")
	t = t if isinstance(t, dict) else {}
	start = parse_ts(t.get("start") or t.get("ran") or t.get("created"))
	end = parse_ts(t.get("end") or t.get("completed"))
	return start, end


def parse_job_cli_lines(output: str) -> list[dict[str, Any]]:
	lines: list[dict[str, Any]] = []
	for raw in output.splitlines():
		s = raw.strip()
		if not s.startswith("{") or not s.endswith("}"):
			continue
		try:
			obj = json.loads(s)
		except ValueError:
			continue
		if isinstance(obj, dict) and isinstance(obj.get("name"), str) and isinstance(obj.get("ok"), bool):
			lines.append(obj)
	return lines


def _expand_shell_path(value: str) -> str:
	return os.path.expanduser(re.sub(r"\$(\w+)", lambda m: os.environ.get(m.group(1), ""), value))


def _resolve_job_calls_path(code: str) -> Optional[str]:
	m = JOB_CLI_CALLS_PATH_RE.search(code)
	if not m:
		return None
	path = m.group(1) or m.group(2) or m.group(3)
	if not os.path.isabs(path):
		cm = JOB_CLI_CD_RE.search(code)
		if not cm:
			return None
		path = os.path.join(_expand_shell_path(cm.group(1) or cm.group(2) or cm.group(3)), path)
	return path


def extract_job_cli_calls(code: str, output: str) -> list[tuple[str, dict[str, Any], bool]]:
	if "--calls" not in code:
		return []
	lines = parse_job_cli_lines(output)
	if not lines:
		return []
	calls: list[dict[str, Any]] = []
	calls_path = _resolve_job_calls_path(code)
	if calls_path:
		try:
			with open(calls_path, encoding="utf-8") as f:
				data = json.load(f)
		except (OSError, ValueError):
			data = None
		if isinstance(data, list):
			calls = [c for c in data if isinstance(c, dict)]
	nested: list[tuple[str, dict[str, Any], bool]] = []
	for i, line in enumerate(lines):
		entry = calls[i] if i < len(calls) and calls[i].get("name") == line["name"] else {}
		args = entry.get("args") if isinstance(entry.get("args"), dict) else {}
		nested.append((line["name"], dict(args), not line["ok"]))
	return nested


def extract_nested_shell_calls(code: str, output: str = "") -> list[tuple[str, dict[str, Any], bool]]:
	rpc_calls: list[tuple[str, dict[str, Any], bool]] = []
	for m in JSONRPC_TOOLS_CALL_RE.finditer(code):
		nm = JSONRPC_TOOL_NAME_RE.search(code, m.end(), m.end() + 300)
		tool = nm.group(1) if nm else "unknown"
		rpc_calls.append((tool, {}, False))
	if rpc_calls:
		return rpc_calls
	stop_calls: list[tuple[str, dict[str, Any], bool]] = []
	for m in NESTED_SHELL_RE.finditer(code):
		flags = {flag.lower() for flag in CLI_STOP_FLAGS_RE.findall(m.group("rest"))}
		if "daemon-stop" in flags:
			stop_calls.append(("cli:daemon_stop", {}, False))
		elif "kill-all" in flags:
			stop_calls.append(("cli:kill_all", {}, False))
	if stop_calls:
		return stop_calls
	if NESTED_SHELL_RE.search(code):
		job_calls = extract_job_cli_calls(code, output)
		if job_calls:
			return job_calls
		return [("stdio", {}, False)]
	return []


def _new_sess_state() -> dict[str, Any]:
	return {
		"calls": 0,
		"errors": 0,
		"schema_reads": 0,
		"chars": 0,
		"input_chars": 0,
		"schema_chars": 0,
		"overflows": 0,
		"shared_execute_outputs": 0,
		"domains": set(),
		"tools": collections.Counter(),
		"date": "",
		"prev_tool": None,
		"prev_errored": False,
		"prev_was_screenshot": False,
		"first_call_at": None,
		"last_call_at": None,
		"snapshot_calls": 0,
		"snapshot_chars": 0,
		"snapshot_rows": 0,
		"snap_diff_calls": 0,
		"snap_diff_chars": 0,
		"snapshot_diff_calls": 0,
		"snapshot_diff_chars": 0,
		"snapshot_diff_fallbacks": 0,
		"last_js_intent": "",
	}


class SessionCache:
	def __init__(self, cache_dir: Path):
		self.cache_dir = cache_dir
		self.db_path = cache_dir / f"cache-v{CACHE_SCHEMA_VERSION}.sqlite"
		self.conn: Optional[sqlite3.Connection] = None
		try:
			cache_dir.mkdir(parents=True, exist_ok=True)
			conn = sqlite3.connect(str(self.db_path), timeout=5.0)
			conn.execute("PRAGMA journal_mode=WAL")
			conn.execute("PRAGMA synchronous=NORMAL")
			conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
			conn.execute(
				"CREATE TABLE IF NOT EXISTS sessions ("
				"source TEXT NOT NULL, "
				"session_id TEXT NOT NULL, "
				"file_path TEXT NOT NULL, "
				"mtime_ns INTEGER NOT NULL, "
				"size INTEGER NOT NULL, "
				"payload TEXT NOT NULL, "
				"PRIMARY KEY (source, session_id))"
			)
			row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
			if row is None or row[0] != str(CACHE_SCHEMA_VERSION):
				conn.execute("DELETE FROM sessions")
				conn.execute(
					"INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
					(str(CACHE_SCHEMA_VERSION),),
				)
			conn.commit()
			self.conn = conn
		except (OSError, sqlite3.Error, ValueError):
			self.conn = None

	def load_source(self, source: str) -> dict[str, tuple[str, int, int, str]]:
		if self.conn is None:
			return {}
		try:
			rows = self.conn.execute(
				"SELECT session_id, file_path, mtime_ns, size, payload FROM sessions WHERE source = ?",
				(source,),
			).fetchall()
			return {sid: (fp, mtime_ns, size, payload) for sid, fp, mtime_ns, size, payload in rows}
		except (OSError, sqlite3.Error):
			self.close()
			return {}

	def upsert_many(self, rows: list[tuple[str, str, str, int, int, str]]) -> None:
		if self.conn is None or not rows:
			return
		try:
			with self.conn:
				self.conn.executemany(
					"INSERT OR REPLACE INTO sessions (source, session_id, file_path, mtime_ns, size, payload) "
					"VALUES (?, ?, ?, ?, ?, ?)",
					rows,
				)
		except (OSError, sqlite3.Error):
			self.close()

	def prune_missing(self, source: str, valid_keys: set[str]) -> int:
		if self.conn is None:
			return 0
		try:
			existing = {
				row[0]
				for row in self.conn.execute("SELECT session_id FROM sessions WHERE source = ?", (source,))
			}
			stale = existing - valid_keys
			if not stale:
				return 0
			with self.conn:
				self.conn.executemany(
					"DELETE FROM sessions WHERE source = ? AND session_id = ?",
					[(source, sid) for sid in stale],
				)
			return len(stale)
		except (OSError, sqlite3.Error):
			self.close()
			return 0

	def close(self) -> None:
		if self.conn is not None:
			try:
				self.conn.close()
			except sqlite3.Error:
				pass
			self.conn = None


def _extract_call_event(
	tool: str,
	raw_args: dict[str, Any],
	body: str,
	explicit_error: bool,
	duration_s: Optional[float],
	nested: bool = False,
	output_chars: Optional[int] = None,
	classify_body: Optional[str] = None,
	called_at: Optional[datetime.datetime] = None,
	overflow: bool = False,
	shared_exec: bool = False,
) -> dict[str, Any]:
	chars = len(body) if output_chars is None else output_chars
	args_json = json.dumps(raw_args) if raw_args else ""
	input_chars = len(args_json)
	ev: dict[str, Any] = {
		"k": "c",
		"t": called_at.isoformat() if called_at is not None else None,
		"tool": tool,
		"ch": chars,
		"ich": input_chars,
	}
	if args_json:
		ev["ap"] = args_json[:140]
	if overflow:
		ev["ov"] = 1
	if nested:
		ev["ne"] = 1
	if shared_exec:
		ev["se"] = 1
	if tool != "snapshot" and raw_args.get("snap_diff"):
		ev["sd"] = 1
	if tool == "snapshot":
		srows = len(SNAPSHOT_ROW_RE.findall(body))
		if srows:
			ev["sr"] = srows
		is_delta_output = body.startswith("Snapshot diff ")
		if str(raw_args.get("diff", "")).lower() in ("1", "true") or is_delta_output:
			ev["sd"] = 1
			if "diff fallback:" in body:
				ev["sdf"] = 1
	if tool == "set_headless":
		ev["hargs"] = raw_args
		ev["hout"] = body[:160].replace("\n", " ")

	host = extract_domain(raw_args.get("url"))
	if host:
		ev["dom"] = host
	body_domains: list[str] = []
	seen_bdom: set[str] = set()
	for m in URL_HOST_RE.findall(body[:4000]):
		h = m.lower()
		if h not in ("127.0.0.1", "localhost", "errors.pydantic.dev") and h not in seen_bdom:
			seen_bdom.add(h)
			body_domains.append(h)
	if body_domains:
		ev["bdom"] = body_domains

	if tool == "evaluate_js" and (not nested or raw_args):
		expr = str(raw_args.get("expression") or raw_args.get("script") or (raw_args.get("code") if nested else "") or "")
		intent, flags = classify_js_intent(expr)
		ev["ji"] = intent
		if flags:
			ev["jf"] = flags
		ev["je"] = expr[:200].replace("\n", " ")

	cbody = unwrap_result_json(body) if classify_body is None else classify_body
	outcome = classify_outcome(tool, cbody, explicit_error=explicit_error)
	if outcome:
		ev["out"] = outcome
		ev["ep"] = cbody[:220].replace("\n", " ")
		if outcome == "validation_error":
			ev["vsig"] = parse_validation_signature(tool, cbody, raw_args)
		elif outcome not in SOFT_OUTCOMES:
			if tool == "click":
				ev["er"] = classify_click_reason(outcome, cbody)
				ev["sel"] = str(raw_args.get("selector", ""))[:80]
			elif tool == "status":
				ev["er"] = classify_status_reason(outcome, cbody)
			elif tool == "navigate":
				ev["er"] = classify_navigate_reason(outcome, cbody)
	if outcome != "validation_error":
		silent_mismatch = detect_silent_param_mismatch(tool, raw_args)
		if silent_mismatch:
			ev["sm"] = silent_mismatch

	if duration_s is not None:
		ev["dur"] = duration_s
		if duration_s >= 0 and outcome != "mcp_timeout_3m":
			body_lines = body.splitlines()
			if body_lines:
				tail = body_lines[-1][:140]
				if tail:
					ev["tail"] = tail
	return ev


def _extract_agy_session_payload(
	file_dt: datetime.datetime,
	turns: list[tuple[dict[str, Any], list[str]]],
	raw_bytes: bytes,
) -> dict[str, Any]:
	events: list[dict[str, Any]] = []
	has_calls = False
	for step, generic_outputs in turns:
		tcs = step.get("tool_calls") or []
		step_dt: Optional[datetime.datetime] = None
		for idx, tc in enumerate(tcs):
			name = tc.get("name", "")
			if name not in ("call_mcp_tool", "read_file", "invoke_subagent"):
				continue
			args = tc.get("args") or {}

			if name == "read_file":
				p = str(unquote(args.get("Path", "")))
				is_schema = "/mcp/stealth-browser/" in p
				pl = p.lower()
				is_ss_path = "screenshot" in pl or pl.endswith(".png")
				if not (is_schema or is_ss_path):
					continue
				out = generic_outputs[idx] if idx < len(generic_outputs) else ""
				body, created_dt, _ = strip_agy_headers(out)
				if step_dt is None:
					step_dt = parse_ts(step.get("created_at")) or file_dt
				call_dt = created_dt or step_dt
				events.append({
					"k": "rf",
					"t": call_dt.isoformat(),
					"ch": len(body) if is_schema else 0,
					"sc": 1 if is_schema else 0,
					"ss": 1 if is_ss_path else 0,
				})
				continue

			if name == "invoke_subagent":
				tn = str(unquote(args.get("TypeName", "")))
				if "browser" not in tn.lower():
					continue
				out = generic_outputs[idx] if idx < len(generic_outputs) else ""
				_, created_dt, _ = strip_agy_headers(out)
				if step_dt is None:
					step_dt = parse_ts(step.get("created_at")) or file_dt
				call_dt = created_dt or step_dt
				events.append({
					"k": "sa",
					"t": call_dt.isoformat(),
					"tp": tn,
					"rl": str(unquote(args.get("Role", ""))),
				})
				continue

			srv = str(unquote(args.get("ServerName", "")))
			tool = str(unquote(args.get("ToolName", "")))
			if srv != "stealth-browser":
				if any(k in srv.lower() for k in ("browser", "chrome", "playwright")):
					out = generic_outputs[idx] if idx < len(generic_outputs) else ""
					_, created_dt, _ = strip_agy_headers(out)
					if step_dt is None:
						step_dt = parse_ts(step.get("created_at")) or file_dt
					call_dt = created_dt or step_dt
					events.append({
						"k": "om",
						"t": call_dt.isoformat(),
						"n": f"{srv}:{tool}",
					})
				continue

			out = generic_outputs[idx] if idx < len(generic_outputs) else ""
			body, created_dt, completed_dt = strip_agy_headers(out)
			if step_dt is None:
				step_dt = parse_ts(step.get("created_at")) or file_dt
			call_dt = created_dt or step_dt
			raw_args = normalize_args(args.get("Arguments", {}))
			body, overflowed = expand_agy_overflow(body)
			duration_s = (completed_dt - created_dt).total_seconds() if (created_dt and completed_dt) else None
			ev = _extract_call_event(
				tool=tool,
				raw_args=raw_args,
				body=body,
				explicit_error=False,
				duration_s=duration_s,
				called_at=call_dt,
				overflow=overflowed,
			)
			events.append(ev)
			has_calls = True

	if not events:
		return {}
	has_auth = bool(AUTH_RE.search(raw_bytes.decode("utf-8", errors="ignore"))) if has_calls else False
	return {"e": events, "a": 1 if has_auth else 0}


def _extract_opencode_item_events(
	row_ts: Any,
	item: dict[str, Any],
) -> list[dict[str, Any]]:
	call_id = str(item.get("id") or item.get("callID") or item.get("call_id") or "")
	raw_name = str(item.get("name") or item.get("toolName") or item.get("tool") or "")
	if raw_name not in ("read", "read_file", "shell", "execute", "bash"):
		kind, tool = extract_opencode_tool_name(raw_name)
		if kind is None or not tool:
			return []
	else:
		kind, tool = None, None

	state = item.get("state") if isinstance(item.get("state"), dict) else {}
	start_dt, end_dt = extract_opencode_item_time(item)
	if start_dt is None:
		start_dt = parse_ts(row_ts)
	ts_iso = start_dt.isoformat() if start_dt is not None else None

	if kind == "other" and tool:
		return [{"k": "om", "t": ts_iso, "n": f"opencode:{tool}", "cid": call_id}]

	inp = normalize_args(item.get("args") or item.get("input") or state.get("input") or {})

	if raw_name in ("read", "read_file"):
		p = str(inp.get("path") or inp.get("filePath") or inp.get("Path") or "")
		is_schema = "/mcp/stealth-browser/" in p
		pl = p.lower()
		is_ss_path = "screenshot" in pl or pl.endswith(".png")
		if not (is_schema or is_ss_path):
			return []
		return [{
			"k": "rf",
			"t": ts_iso,
			"ch": len(extract_opencode_output(item)[0]) if is_schema else 0,
			"sc": 1 if is_schema else 0,
			"ss": 1 if is_ss_path else 0,
			"cid": call_id,
		}]

	if raw_name in ("shell", "execute", "bash"):
		code = str(inp.get("command") or inp.get("code") or "")
		if not code or "stealth" not in code.lower():
			return []
		body, explicit_err = extract_opencode_output(item)
		meta = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
		nested: list[tuple[str, dict[str, Any], bool]] = []
		out_events: list[dict[str, Any]] = []
		tool_calls = meta.get("toolCalls")
		if isinstance(tool_calls, list) and tool_calls:
			for tc in tool_calls:
				if not isinstance(tc, dict):
					continue
				t_kind, ntool = extract_opencode_tool_name(str(tc.get("tool") or ""))
				if t_kind == "other" and ntool:
					out_events.append({"k": "om", "t": ts_iso, "n": f"opencode:{ntool}", "cid": call_id})
					continue
				if t_kind != "stealth-browser" or not ntool:
					continue
				nested.append((ntool, normalize_args(tc.get("input") or {}), str(tc.get("status") or "").lower() == "error"))
		elif raw_name == "execute":
			nested = [(m.group(1), {}, False) for m in NESTED_EXECUTE_RE.finditer(code)]
		elif raw_name == "shell":
			nested = extract_nested_shell_calls(code, body)
		if not nested:
			return out_events
		if raw_name == "shell" and meta.get("exit") not in (None, 0):
			explicit_err = True
		duration_s = (end_dt - start_dt).total_seconds() if (start_dt and end_dt) else None
		share = len(body) // len(nested)
		last_share = share + (len(body) - share * len(nested))
		errored_calls = [c for c in nested if c[2]]
		for i, (ntool, raw_args, call_errored) in enumerate(nested):
			is_last = i == len(nested) - 1
			if len(nested) == 1:
				call_err = explicit_err or call_errored
				call_classify_body = None
			elif call_errored:
				call_err = True
				call_classify_body = None if len(errored_calls) == 1 else ""
			elif is_last and explicit_err and not errored_calls:
				call_err = True
				call_classify_body = None
			elif is_last:
				call_err = False
				call_classify_body = None if not errored_calls else ""
			else:
				call_err = False
				call_classify_body = ""
			ev = _extract_call_event(
				tool=ntool,
				raw_args=raw_args,
				body=body,
				explicit_error=call_err,
				duration_s=duration_s,
				nested=True,
				output_chars=last_share if is_last else share,
				classify_body=call_classify_body,
				called_at=start_dt,
				shared_exec=(i == 0 and len(nested) > 1),
			)
			if call_id:
				ev["cid"] = call_id
			out_events.append(ev)
		return out_events

	if kind != "stealth-browser" or not tool:
		return []
	duration_s = (end_dt - start_dt).total_seconds() if (start_dt and end_dt) else None
	body, explicit_err = extract_opencode_output(item)
	ev = _extract_call_event(
		tool=tool,
		raw_args=inp,
		body=body,
		explicit_error=explicit_err,
		duration_s=duration_s,
		called_at=start_dt,
	)
	if call_id:
		ev["cid"] = call_id
	return [ev]


class AuditCollector:
	def __init__(
		self,
		since: Optional[datetime.datetime],
		includes: list[str],
		excludes: list[str],
		slow_threshold: float,
		max_samples: int,
		cache_dir: Optional[Path] = None,
		use_cache: bool = True,
	):
		self.since = since
		self.includes = includes
		self.excludes = excludes
		self.slow_threshold = slow_threshold
		self.max_samples = max_samples
		if cache_dir is not None:
			self.cache_dir = cache_dir
		else:
			env_cache = os.environ.get("STEALTH_BROWSER_AUDIT_CACHE_DIR", "").strip()
			self.cache_dir = Path(env_cache).expanduser() if env_cache else CACHE_DIR
		self.use_cache = use_cache

		self.sessions: list[dict[str, Any]] = []
		self.call_records: list[dict[str, Any]] = []
		self.by_source = collections.Counter()
		self.sessions_by_source = collections.Counter()
		self.tool_counts = collections.Counter()
		self.tool_errors = collections.defaultdict(collections.Counter)
		self.tool_soft = collections.defaultdict(collections.Counter)
		self.error_counts = collections.Counter()
		self.soft_counts = collections.Counter()
		self.error_samples: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
		self.validation_errors = collections.Counter()
		self.silent_param_mismatches = collections.Counter()
		self.click_reasons = collections.Counter()
		self.click_samples: list[dict[str, Any]] = []
		self.status_reasons = collections.Counter()
		self.status_samples: list[dict[str, Any]] = []
		self.navigate_reasons = collections.Counter()
		self.js_intents = collections.Counter()
		self.js_flags = collections.Counter()
		self.js_samples: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
		self.domains = collections.Counter()
		self.call_chars: dict[str, list[int]] = collections.defaultdict(list)
		self.call_input_chars: dict[str, list[int]] = collections.defaultdict(list)
		self.snapshot_diff_chars: list[int] = []
		self.snapshot_diff_calls = 0
		self.snapshot_diff_fallbacks = 0
		self.call_latencies: dict[str, list[float]] = collections.defaultdict(list)
		self.snap_diff_calls = 0
		self.snap_diff_chars: list[int] = []
		self.snap_diff_call_chars: dict[str, list[int]] = collections.defaultdict(list)
		self.slow_calls: list[dict[str, Any]] = []
		self.approval_wait_calls: list[dict[str, Any]] = []
		self.mcp_timeouts: list[dict[str, Any]] = []
		self.consecutive_same_tool = collections.Counter()
		self.error_then_retry = 0
		self.schema_reads_total = 0
		self.schema_reads_in_browser_sessions = 0
		self.schema_chars_total = 0
		self.input_chars_total = 0
		self.agy_overflow_expansions = 0
		self.screenshot_total = 0
		self.screenshot_followed_by_read = 0
		self.headless_switches: list[dict[str, Any]] = []
		self.other_browser_mcps = collections.Counter()
		self.browser_subagents: list[dict[str, Any]] = []
		self.auth_sessions = 0
		self._sources_collected: set[str] = set()
		self._matched_ids_by_source: dict[str, set[str]] = collections.defaultdict(set)
		self._titles_by_source: dict[str, dict[str, str]] = {}

	def _apply_call_event(
		self,
		source: str,
		sid: str,
		title: str,
		ev: dict[str, Any],
		sess_state: dict[str, Any],
	) -> None:
		tool = ev["tool"]
		chars = ev["ch"]
		input_chars = ev["ich"]
		called_at = parse_ts(ev.get("t"))
		duration_s = ev.get("dur")
		outcome = ev.get("out") or None
		error_reason = ev.get("er", "")
		overflow = bool(ev.get("ov"))
		nested = bool(ev.get("ne"))
		args_preview = ev.get("ap", "")
		args_display = args_preview or "{}"
		error_preview = ev.get("ep", "")
		snap_rows = ev.get("sr", 0)

		if not sess_state["date"] and called_at is not None:
			sess_state["date"] = called_at.astimezone().strftime("%Y-%m-%d")
		if overflow:
			sess_state["overflows"] += 1
		if ev.get("se"):
			sess_state["shared_execute_outputs"] += 1

		self.by_source[source] += 1
		self.tool_counts[tool] += 1
		self.call_chars[tool].append(chars)
		self.call_input_chars[tool].append(input_chars)

		sess_state["calls"] += 1
		sess_state["chars"] += chars
		sess_state["input_chars"] += input_chars
		sess_state["tools"][tool] += 1
		for key, default in (
			("first_call_at", None), ("last_call_at", None),
			("snapshot_calls", 0), ("snapshot_chars", 0), ("snapshot_rows", 0),
			("snap_diff_calls", 0), ("snap_diff_chars", 0),
			("snapshot_diff_calls", 0), ("snapshot_diff_chars", 0), ("snapshot_diff_fallbacks", 0),
			("last_js_intent", ""),
		):
			sess_state.setdefault(key, default)
		if called_at is not None:
			if sess_state["first_call_at"] is None:
				sess_state["first_call_at"] = called_at
			sess_state["last_call_at"] = called_at
		if tool == "snapshot":
			sess_state["snapshot_calls"] += 1
			sess_state["snapshot_chars"] += chars
			sess_state["snapshot_rows"] += snap_rows
			if ev.get("sd"):
				self.snapshot_diff_calls += 1
				self.snapshot_diff_chars.append(chars)
				sess_state["snapshot_diff_calls"] += 1
				sess_state["snapshot_diff_chars"] += chars
				if ev.get("sdf"):
					self.snapshot_diff_fallbacks += 1
					sess_state["snapshot_diff_fallbacks"] += 1
		if tool != "snapshot" and ev.get("sd"):
			self.snap_diff_calls += 1
			self.snap_diff_chars.append(chars)
			self.snap_diff_call_chars[tool].append(chars)
			sess_state["snap_diff_calls"] += 1
			sess_state["snap_diff_chars"] += chars

		if sess_state["prev_tool"] == tool:
			self.consecutive_same_tool[tool] += 1
			if sess_state["prev_errored"]:
				self.error_then_retry += 1

		if tool == "screenshot":
			self.screenshot_total += 1
		if tool == "set_headless":
			self.headless_switches.append({
				"source": source,
				"sid": sid[:12],
				"title": title[:40],
				"args": ev.get("hargs", {}),
				"out": ev.get("hout", ""),
			})

		host = ev.get("dom") or ""
		if host:
			self.domains[host] += 1
			sess_state["domains"].add(host)
		for h in ev.get("bdom", ()):
			sess_state["domains"].add(h)

		if "ji" in ev:
			intent = ev["ji"]
			sess_state["last_js_intent"] = intent
			self.js_intents[intent] += 1
			for fl in ev.get("jf", ()):
				self.js_flags[fl] += 1
			if len(self.js_samples[intent]) < max(self.max_samples, 3):
				self.js_samples[intent].append({
					"sid": sid[:10],
					"title": title[:35],
					"expr": ev.get("je", ""),
				})

		is_hard_error = bool(outcome and outcome not in SOFT_OUTCOMES)
		silent_mismatch = ev.get("sm")
		if silent_mismatch:
			self.silent_param_mismatches[silent_mismatch] += 1

		if duration_s is not None and duration_s >= 0:
			if outcome == "mcp_timeout_3m":
				self.mcp_timeouts.append({
					"duration_s": round(duration_s, 1),
					"source": source,
					"sid": sid[:10],
					"title": title[:35],
					"tool": tool,
					"args": args_display[:100],
				})
			elif duration_s > 180.0:
				self.approval_wait_calls.append({
					"duration_s": round(duration_s, 1),
					"source": source,
					"sid": sid[:10],
					"title": title[:35],
					"tool": tool,
					"args": args_display[:100],
					"tail": ev.get("tail", ""),
				})
			else:
				self.call_latencies[tool].append(duration_s)
				if duration_s >= self.slow_threshold:
					self.slow_calls.append({
						"duration_s": round(duration_s, 1),
						"source": source,
						"sid": sid[:10],
						"title": title[:35],
						"tool": tool,
						"args": args_display[:100],
						"tail": ev.get("tail", ""),
					})
		elif outcome == "mcp_timeout_3m":
			self.mcp_timeouts.append({
				"duration_s": None,
				"source": source,
				"sid": sid[:10],
				"title": title[:35],
				"tool": tool,
				"args": args_display[:100],
			})

		if outcome in SOFT_OUTCOMES:
			self.soft_counts[outcome] += 1
			self.tool_soft[tool][outcome] += 1
		elif outcome:
			self.error_counts[outcome] += 1
			self.tool_errors[tool][outcome] += 1
			sess_state["errors"] += 1
			if len(self.error_samples[outcome]) < max(self.max_samples, 4):
				self.error_samples[outcome].append({
					"source": source,
					"sid": sid[:10],
					"title": title[:35],
					"tool": tool,
					"args": args_display[:140],
					"out": error_preview,
				})
			if outcome == "validation_error" and ev.get("vsig"):
				self.validation_errors[ev["vsig"]] += 1
			if tool == "click":
				self.click_reasons[error_reason] += 1
				if len(self.click_samples) < max(self.max_samples, 5):
					self.click_samples.append({
						"sid": sid[:10],
						"selector": ev.get("sel", ""),
						"reason": error_reason,
						"out": error_preview[:180],
					})
			elif tool == "status":
				self.status_reasons[error_reason] += 1
				if len(self.status_samples) < max(self.max_samples, 5):
					self.status_samples.append({
						"sid": sid[:10],
						"reason": error_reason,
						"out": error_preview[:180],
					})
			elif tool == "navigate":
				self.navigate_reasons[error_reason] += 1

		self.call_records.append({
			"source": source,
			"session_id": sid,
			"call_seq": sess_state["calls"] - 1,
			"called_at": called_at,
			"tool": tool,
			"outcome": outcome or "",
			"is_error": is_hard_error,
			"is_soft": outcome in SOFT_OUTCOMES,
			"error_detail": error_reason,
			"js_intent": sess_state.get("last_js_intent", "") if tool == "evaluate_js" else "",
			"domain": host,
			"output_chars": chars,
			"input_chars": input_chars,
			"is_overflow": overflow,
			"snapshot_rows": snap_rows if tool == "snapshot" else 0,
			"duration_s": duration_s,
			"is_approval_wait": bool(
				duration_s is not None and outcome != "mcp_timeout_3m" and duration_s > 180.0
			),
			"nested": nested,
			"args_preview": args_preview,
			"error_preview": error_preview if outcome else "",
		})

		sess_state["prev_tool"] = tool
		sess_state["prev_errored"] = is_hard_error
		sess_state["prev_was_screenshot"] = tool == "screenshot"

	def _record_call(
		self,
		source: str,
		sid: str,
		title: str,
		tool: str,
		raw_args: dict[str, Any],
		body: str,
		explicit_error: bool,
		duration_s: Optional[float],
		sess_state: dict[str, Any],
		nested: bool = False,
		output_chars: Optional[int] = None,
		classify_body: Optional[str] = None,
		called_at: Optional[datetime.datetime] = None,
		overflow: bool = False,
	) -> None:
		ev = _extract_call_event(
			tool=tool,
			raw_args=raw_args,
			body=body,
			explicit_error=explicit_error,
			duration_s=duration_s,
			nested=nested,
			output_chars=output_chars,
			classify_body=classify_body,
			called_at=called_at,
			overflow=overflow,
		)
		if overflow:
			ev["ov"] = 0
		self._apply_call_event(source, sid, title, ev, sess_state)
		if overflow:
			self.call_records[-1]["is_overflow"] = True

	def _finalize_session(
		self,
		source: str,
		sid: str,
		title: str,
		sess_state: dict[str, Any],
		raw_text_lower: str = "",
		*,
		has_auth: Optional[bool] = None,
	) -> None:
		self.schema_reads_total += sess_state["schema_reads"]
		self.schema_chars_total += sess_state["schema_chars"]
		self.input_chars_total += sess_state["input_chars"]
		if sess_state["calls"] <= 0:
			return
		self.sessions_by_source[source] += 1
		self.schema_reads_in_browser_sessions += sess_state["schema_reads"]
		self.agy_overflow_expansions += sess_state["overflows"]
		if has_auth is None:
			has_auth = bool(AUTH_RE.search(raw_text_lower)) if raw_text_lower else False
		if has_auth:
			self.auth_sessions += 1
		self.sessions.append({
			"source": source,
			"sid": sid,
			"date": sess_state["date"],
			"title": title or "(untitled)",
			"calls": sess_state["calls"],
			"errors": sess_state["errors"],
			"schema_reads": sess_state["schema_reads"],
			"chars": sess_state["chars"],
			"input_chars": sess_state["input_chars"],
			"schema_chars": sess_state["schema_chars"],
			"overflows": sess_state["overflows"],
			"shared_execute_outputs": sess_state["shared_execute_outputs"],
			"domains": sorted(sess_state["domains"])[:5],
			"top_tools": sess_state["tools"].most_common(4),
			"first_call_at": sess_state.get("first_call_at"),
			"last_call_at": sess_state.get("last_call_at"),
			"snapshot_calls": sess_state.get("snapshot_calls", 0),
			"snapshot_chars": sess_state.get("snapshot_chars", 0),
			"snapshot_rows": sess_state.get("snapshot_rows", 0),
			"snap_diff_calls": sess_state.get("snap_diff_calls", 0),
			"snap_diff_chars": sess_state.get("snap_diff_chars", 0),
			"is_subagent": any(b["sid"] == sid for b in self.browser_subagents),
		})

	def _replay_session_event(
		self,
		source: str,
		sid: str,
		title: str,
		ev: dict[str, Any],
		sess_state: dict[str, Any],
	) -> None:
		ev_dt = parse_ts(ev.get("t"))
		if self.since is not None and ev_dt is not None and ev_dt < self.since:
			return
		kind = ev["k"]
		if kind == "rf":
			if ev.get("sc"):
				sess_state["schema_reads"] += 1
				sess_state["schema_chars"] += ev.get("ch", 0)
			if ev.get("ss") and sess_state["prev_was_screenshot"]:
				self.screenshot_followed_by_read += 1
				sess_state["prev_was_screenshot"] = False
			return
		if kind == "sa":
			self.browser_subagents.append({
				"sid": sid[:10],
				"title": title[:40],
				"type": ev["tp"],
				"role": ev.get("rl", ""),
			})
			return
		if kind == "om":
			self.other_browser_mcps[ev["n"]] += 1
			return
		if kind == "c":
			self._apply_call_event(source, sid, title, ev, sess_state)

	def collect_agy(self) -> None:
		if not BRAIN_DIR.exists():
			return
		self._sources_collected.add("agy")
		titles = load_agy_titles()
		self._titles_by_source["agy"] = titles
		paths = _iter_agy_transcripts(BRAIN_DIR)
		matched_ids: set[str] = set()

		cache = SessionCache(self.cache_dir) if self.use_cache else None
		cached_agy = cache.load_source("agy") if cache is not None else {}

		ordered_work: list[tuple[str, str, Any]] = []
		dirty_entries: list[tuple[str, str, int, int]] = []

		for cid, path_str in paths:
			if self.includes and matches_any_prefix(cid, self.includes):
				matched_ids.add(cid)
			if not should_audit_session(cid, self.includes, self.excludes):
				continue
			try:
				st = os.stat(path_str)
			except OSError:
				continue
			if self.since is not None:
				file_dt = datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc)
				if file_dt < self.since:
					continue
			hit = cached_agy.get(cid)
			if hit is not None and hit[0] == path_str and hit[1] == st.st_mtime_ns and hit[2] == st.st_size:
				ordered_work.append(("hit", cid, hit[3]))
			else:
				ordered_work.append(("miss", cid, len(dirty_entries)))
				dirty_entries.append((cid, path_str, st.st_mtime_ns, st.st_size))

		def parse_and_extract(entry: tuple[str, str, int, int]) -> tuple[str, str, int, int, dict[str, Any]]:
			cid_val, p_str, mtime_ns, size = entry
			parsed = _parse_agy_file(cid_val, p_str, None)
			if parsed is None or not parsed[2]:
				return cid_val, p_str, mtime_ns, size, {}
			_, file_dt_val, turns, raw_bytes = parsed
			payload_obj = _extract_agy_session_payload(file_dt_val, turns, raw_bytes)
			return cid_val, p_str, mtime_ns, size, payload_obj

		if len(dirty_entries) > 16:
			with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
				dirty_results = list(pool.map(parse_and_extract, dirty_entries))
		else:
			dirty_results = [parse_and_extract(entry) for entry in dirty_entries]

		if cache is not None and dirty_results:
			cache.upsert_many([
				(
					"agy",
					cid_val,
					p_str,
					mtime_ns,
					size,
					json.dumps(payload_obj, separators=(",", ":")) if payload_obj else "",
				)
				for cid_val, p_str, mtime_ns, size, payload_obj in dirty_results
			])
		if cache is not None and not self.includes and self.since is None:
			cache.prune_missing("agy", {cid for cid, _ in paths})
		if cache is not None:
			cache.close()

		for kind, cid, data in ordered_work:
			if kind == "hit":
				if not data:
					continue
				try:
					payload_obj = json.loads(data)
				except Exception:
					continue
			else:
				payload_obj = dirty_results[data][4]
				if not payload_obj:
					continue

			events = payload_obj.get("e") or []
			if not events:
				continue
			sess_state = _new_sess_state()
			title = titles.get(cid, "")
			for ev in events:
				self._replay_session_event("agy", cid, title, ev, sess_state)
			self._finalize_session("agy", cid, title, sess_state, has_auth=bool(payload_obj.get("a")))

		self._matched_ids_by_source["agy"] = matched_ids

	def _record_nested_calls(
		self,
		sid: str,
		title: str,
		kind: str,
		code: str,
		item: dict[str, Any],
		start_dt: Optional[datetime.datetime],
		end_dt: Optional[datetime.datetime],
		sess_state: dict[str, Any],
	) -> None:
		if not code or "stealth" not in code.lower():
			return
		state = item.get("state") if isinstance(item.get("state"), dict) else {}
		meta = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
		body, explicit_err = extract_opencode_output(item)
		nested: list[tuple[str, dict[str, Any], bool]] = []
		tool_calls = meta.get("toolCalls")
		if isinstance(tool_calls, list) and tool_calls:
			for tc in tool_calls:
				if not isinstance(tc, dict):
					continue
				t_kind, tool = extract_opencode_tool_name(str(tc.get("tool") or ""))
				if t_kind == "other" and tool:
					self.other_browser_mcps[f"opencode:{tool}"] += 1
					continue
				if t_kind != "stealth-browser" or not tool:
					continue
				nested.append((tool, normalize_args(tc.get("input") or {}), str(tc.get("status") or "").lower() == "error"))
		elif kind == "execute":
			nested = [(m.group(1), {}, False) for m in NESTED_EXECUTE_RE.finditer(code)]
		elif kind == "shell":
			nested = extract_nested_shell_calls(code, body)
		if not nested:
			return

		if kind == "shell" and meta.get("exit") not in (None, 0):
			explicit_err = True
		duration_s: Optional[float] = None
		if start_dt and end_dt:
			duration_s = (end_dt - start_dt).total_seconds()

		if not sess_state["date"] and start_dt:
			sess_state["date"] = start_dt.astimezone().strftime("%Y-%m-%d")

		if len(nested) > 1:
			sess_state["shared_execute_outputs"] += 1

		share = len(body) // len(nested)
		last_share = share + (len(body) - share * len(nested))
		errored_calls = [c for c in nested if c[2]]
		for i, (tool, raw_args, call_errored) in enumerate(nested):
			is_last = i == len(nested) - 1
			if len(nested) == 1:
				call_err = explicit_err or call_errored
				call_classify_body = None
			elif call_errored:
				call_err = True
				call_classify_body = None if len(errored_calls) == 1 else ""
			elif is_last and explicit_err and not errored_calls:
				call_err = True
				call_classify_body = None
			elif is_last:
				call_err = False
				call_classify_body = None if not errored_calls else ""
			else:
				call_err = False
				call_classify_body = ""
			self._record_call(
				source="opencode",
				sid=sid,
				title=title,
				tool=tool,
				raw_args=raw_args,
				body=body,
				explicit_error=call_err,
				duration_s=duration_s,
				sess_state=sess_state,
				nested=True,
				output_chars=last_share if is_last else share,
				classify_body=call_classify_body,
				called_at=start_dt,
			)

	def collect_opencode(self) -> None:
		if not OPENCODE_DIR.exists():
			return
		self._sources_collected.add("opencode")
		db_paths = sorted(p for p in OPENCODE_DIR.glob("opencode*.db") if p.is_file())
		seen_call_ids: set[str] = set()
		cache = SessionCache(self.cache_dir) if self.use_cache else None
		cached_oc = cache.load_source("opencode") if cache is not None else {}
		seen_oc_keys: set[str] = set()
		all_dbs_cacheable = True

		try:
			for db_path in db_paths:
				try:
					conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
				except sqlite3.Error:
					all_dbs_cacheable = False
					continue

				try:
					cur = conn.cursor()
					tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
					sess_table = "session_v2" if "session_v2" in tables else ("session" if "session" in tables else None)
					titles: dict[str, str] = {}
					sess_updated: dict[str, Any] = {}
					has_time_updated = False
					if sess_table:
						sess_cols = {r[1] for r in cur.execute(f"PRAGMA table_info({sess_table})")}
						has_time_updated = "time_updated" in sess_cols
						if has_time_updated:
							for sid, title, tu in cur.execute(f"SELECT id, title, time_updated FROM {sess_table}"):
								sid_s = str(sid)
								titles[sid_s] = str(title or "")
								sess_updated[sid_s] = tu
						else:
							for sid, title in cur.execute(f"SELECT id, title FROM {sess_table}"):
								titles[str(sid)] = str(title or "")
					self._titles_by_source["opencode"] = titles
					if self.includes and sess_table:
						for sidv in titles:
							if matches_any_prefix(sidv, self.includes):
								self._matched_ids_by_source["opencode"].add(sidv)

					if cache is not None and sess_table and has_time_updated:
						db_key = str(db_path)
						for sid in sess_updated:
							seen_oc_keys.add(f"{db_path.name}:{sid}")
						active_payloads: dict[str, dict[str, Any]] = {}
						dirty_sids: list[str] = []
						total_eligible = 0
						for sid, tu in sess_updated.items():
							if not should_audit_session(sid, self.includes, self.excludes):
								continue
							if self.since is not None and isinstance(tu, (int, float)):
								cutoff_s = self.since.timestamp() - 3600.0
								cutoff = cutoff_s * 1000.0 if tu > 1e11 else cutoff_s
								if tu < cutoff:
									continue
							total_eligible += 1
							ckey = f"{db_path.name}:{sid}"
							hit = cached_oc.get(ckey)
							if tu is not None and hit is not None and hit[0] == db_key and hit[1] == int(tu) and hit[2] == 0:
								if hit[3]:
									try:
										active_payloads[sid] = json.loads(hit[3])
									except Exception:
										dirty_sids.append(sid)
							else:
								dirty_sids.append(sid)

						if dirty_sids:
							dirty_set = set(dirty_sids)
							dirty_events: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
							dirty_text: dict[str, list[str]] = collections.defaultdict(list)
							query_all = len(dirty_sids) >= max(total_eligible, 1) and not self.includes

							def fetch_table_rows(tbl: str, base_where: str) -> list[tuple[int, str, Any, str]]:
								if query_all:
									return cur.execute(
										f"SELECT rowid, session_id, time_created, data FROM {tbl} WHERE {base_where} ORDER BY rowid"
									).fetchall()
								out_rows: list[tuple[int, str, Any, str]] = []
								for start in range(0, len(dirty_sids), 400):
									chunk = dirty_sids[start:start + 400]
									placeholders = ",".join("?" for _ in chunk)
									out_rows.extend(
										cur.execute(
											f"SELECT rowid, session_id, time_created, data FROM {tbl} "
											f"WHERE {base_where} AND session_id IN ({placeholders}) ORDER BY rowid",
											chunk,
										).fetchall()
									)
								out_rows.sort(key=lambda r: r[0])
								return out_rows

							if "session_message" in tables:
								rows = fetch_table_rows(
									"session_message",
									"(data LIKE '%stealth%' OR data LIKE '%playwright%' OR data LIKE '%chrome%')",
								)
								for rowid, sid, tc, raw in rows:
									sid_s = str(sid)
									if sid_s not in dirty_set:
										continue
									dirty_text[sid_s].append(raw[:2000])
									try:
										obj = json.loads(raw)
									except Exception:
										continue
									content = obj.get("content")
									if not isinstance(content, list):
										continue
									for ii, item in enumerate(content):
										if isinstance(item, dict) and item.get("type") in ("tool", "tool-call", "tool_use"):
											evs = _extract_opencode_item_events(tc, item)
											for sub_i, ev in enumerate(evs):
												ev["db"] = 0
												ev["r"] = rowid
												ev["ii"] = ii
												ev["si"] = sub_i
												dirty_events[sid_s].append(ev)

							for tbl_idx, part_table in enumerate(("session_part", "part"), start=1):
								if part_table not in tables:
									continue
								rows = fetch_table_rows(
									part_table,
									"type = 'tool' AND (data LIKE '%stealth%' OR data LIKE '%playwright%' OR data LIKE '%chrome%')",
								)
								for rowid, sid, tc, raw in rows:
									sid_s = str(sid)
									if sid_s not in dirty_set:
										continue
									dirty_text[sid_s].append(raw[:2000])
									try:
										item = json.loads(raw)
									except Exception:
										continue
									if isinstance(item, dict):
										evs = _extract_opencode_item_events(tc, item)
										for sub_i, ev in enumerate(evs):
											ev["db"] = tbl_idx
											ev["r"] = rowid
											ev["ii"] = 0
											ev["si"] = sub_i
											dirty_events[sid_s].append(ev)

							to_upsert: list[tuple[str, str, str, int, int, str]] = []
							for sid in dirty_sids:
								evs = dirty_events.get(sid) or []
								if evs:
									has_calls = any(ev["k"] == "c" for ev in evs)
									has_auth = bool(AUTH_RE.search(" ".join(dirty_text.get(sid, [])))) if has_calls else False
									payload_obj = {"e": evs, "a": 1 if has_auth else 0}
									active_payloads[sid] = payload_obj
									payload_str = json.dumps(payload_obj, separators=(",", ":"))
								else:
									payload_str = ""
								tu = sess_updated.get(sid)
								if tu is not None:
									to_upsert.append(("opencode", f"{db_path.name}:{sid}", db_key, int(tu), 0, payload_str))
							if to_upsert:
								cache.upsert_many(to_upsert)

						merged: list[tuple[int, int, int, int, str, dict[str, Any]]] = []
						for sid, payload_obj in active_payloads.items():
							for ev in payload_obj.get("e") or ():
								merged.append((ev.get("db", 0), ev.get("r", 0), ev.get("ii", 0), ev.get("si", 0), sid, ev))
						merged.sort(key=lambda x: (x[0], x[1], x[2], x[3]))

						per_session: dict[str, dict[str, Any]] = {}
						seen_call_item: dict[str, tuple[int, int, int]] = {}
						for db_i, rowid, ii, _si, sid, ev in merged:
							cid_val = ev.get("cid") or ""
							if cid_val:
								item_key = (db_i, rowid, ii)
								prev_key = seen_call_item.get(cid_val)
								if prev_key is not None:
									if prev_key != item_key:
										continue
								elif cid_val in seen_call_ids:
									continue
								else:
									seen_call_item[cid_val] = item_key
									seen_call_ids.add(cid_val)
							if sid not in per_session:
								per_session[sid] = _new_sess_state()
							self._replay_session_event("opencode", sid, titles.get(sid, ""), ev, per_session[sid])

						for sid, sess_state in per_session.items():
							self._finalize_session(
								"opencode",
								sid,
								titles.get(sid, ""),
								sess_state,
								has_auth=bool(active_payloads[sid].get("a")),
							)
						continue

					all_dbs_cacheable = False
					per_session = {}
					per_session_text: dict[str, list[str]] = collections.defaultdict(list)

					def get_sess(sid: str) -> dict[str, Any]:
						if sid not in per_session:
							per_session[sid] = _new_sess_state()
						return per_session[sid]

					def handle_tool_item(sid: str, row_ts: Any, item: dict[str, Any]) -> None:
						if not should_audit_session(sid, self.includes, self.excludes):
							return
						call_id = str(item.get("id") or item.get("callID") or item.get("call_id") or "")
						if call_id:
							if call_id in seen_call_ids:
								return
							seen_call_ids.add(call_id)

						raw_name = str(item.get("name") or item.get("toolName") or item.get("tool") or "")
						if raw_name not in ("read", "read_file", "shell", "execute", "bash"):
							kind, tool = extract_opencode_tool_name(raw_name)
							if kind is None or not tool:
								return
						else:
							kind, tool = None, None

						state = item.get("state") if isinstance(item.get("state"), dict) else {}
						start_dt, end_dt = extract_opencode_item_time(item)
						if start_dt is None:
							start_dt = parse_ts(row_ts)
						if self.since is not None and start_dt is not None and start_dt < self.since:
							return

						if kind == "other" and tool:
							self.other_browser_mcps[f"opencode:{tool}"] += 1
							return

						inp = normalize_args(item.get("args") or item.get("input") or state.get("input") or {})
						sess_state = get_sess(sid)

						if raw_name in ("read", "read_file"):
							p = str(inp.get("path") or inp.get("filePath") or inp.get("Path") or "")
							if "/mcp/stealth-browser/" in p:
								sess_state["schema_reads"] += 1
								sess_state["schema_chars"] += len(extract_opencode_output(item)[0])
							if sess_state["prev_was_screenshot"] and ("screenshot" in p.lower() or p.lower().endswith(".png")):
								self.screenshot_followed_by_read += 1
								sess_state["prev_was_screenshot"] = False
							return

						if raw_name in ("shell", "execute", "bash"):
							self._record_nested_calls(
								sid=sid,
								title=titles.get(sid, ""),
								kind=raw_name,
								code=str(inp.get("command") or inp.get("code") or ""),
								item=item,
								start_dt=start_dt,
								end_dt=end_dt,
								sess_state=sess_state,
							)
							return

						if kind != "stealth-browser" or not tool:
							return

						if not sess_state["date"] and start_dt:
							sess_state["date"] = start_dt.astimezone().strftime("%Y-%m-%d")

						duration_s: Optional[float] = None
						if start_dt and end_dt:
							duration_s = (end_dt - start_dt).total_seconds()

						body, explicit_err = extract_opencode_output(item)
						self._record_call(
							source="opencode",
							sid=sid,
							title=titles.get(sid, ""),
							tool=tool,
							raw_args=inp,
							body=body,
							explicit_error=explicit_err,
							duration_s=duration_s,
							sess_state=sess_state,
							called_at=start_dt,
						)

					if "session_message" in tables:
						extra_where, extra_params = _build_opencode_filters(
							cur, "session_message", self.includes, self.since, sess_table
						)
						sql = (
							"SELECT session_id, time_created, data FROM session_message "
							"WHERE (data LIKE '%stealth%' OR data LIKE '%playwright%' OR data LIKE '%chrome%')"
						)
						if extra_where:
							sql += f" AND {extra_where} ORDER BY rowid"
						rows = cur.execute(sql, extra_params).fetchall()
						for sid, tc, raw in rows:
							sid = str(sid)
							if not should_audit_session(sid, self.includes, self.excludes):
								continue
							per_session_text[sid].append(raw[:2000])
							try:
								obj = json.loads(raw)
							except Exception:
								continue
							content = obj.get("content")
							if not isinstance(content, list):
								continue
							for item in content:
								if isinstance(item, dict) and item.get("type") in ("tool", "tool-call", "tool_use"):
									handle_tool_item(sid, tc, item)

					for part_table in ("session_part", "part"):
						if part_table not in tables:
							continue
						extra_where, extra_params = _build_opencode_filters(
							cur, part_table, self.includes, self.since, sess_table
						)
						sql = (
							f"SELECT session_id, time_created, data FROM {part_table} "
							"WHERE type = 'tool' AND (data LIKE '%stealth%' OR data LIKE '%playwright%' OR data LIKE '%chrome%')"
						)
						if extra_where:
							sql += f" AND {extra_where} ORDER BY rowid"
						rows = cur.execute(sql, extra_params).fetchall()
						for sid, tc, raw in rows:
							sid = str(sid)
							if not should_audit_session(sid, self.includes, self.excludes):
								continue
							per_session_text[sid].append(raw[:2000])
							try:
								item = json.loads(raw)
							except Exception:
								continue
							if isinstance(item, dict):
								handle_tool_item(sid, tc, item)

					for sid, sess_state in per_session.items():
						has_auth = False
						if sess_state["calls"] > 0:
							has_auth = bool(AUTH_RE.search(" ".join(per_session_text.get(sid, []))))
						self._finalize_session(
							"opencode",
							sid,
							titles.get(sid, ""),
							sess_state,
							has_auth=has_auth,
						)
				except sqlite3.Error:
					all_dbs_cacheable = False
				finally:
					conn.close()
			if cache is not None and all_dbs_cacheable and not self.includes and self.since is None:
				cache.prune_missing("opencode", seen_oc_keys)
		finally:
			if cache is not None:
				cache.close()

	def _compute_session_match(self) -> dict[str, Any]:
		if not self.includes:
			return {"matched_zero_call": [], "unmatched_prefixes": []}
		attributed: dict[str, set[str]] = collections.defaultdict(set)
		for s in self.sessions:
			attributed[s["source"]].add(s["sid"])
		zero: list[dict[str, Any]] = []
		seen_zero: set[str] = set()
		unmatched: list[str] = []
		for prefix in self.includes:
			any_match = False
			for source in ("agy", "opencode"):
				if source not in self._sources_collected:
					continue
				for msid in self._matched_ids_by_source.get(source, ()):
					if not (msid == prefix or msid.startswith(prefix)):
						continue
					any_match = True
					if matches_any_prefix(msid, self.excludes):
						continue
					if msid in attributed[source] or msid in seen_zero:
						continue
					seen_zero.add(msid)
					zero.append({
						"source": source,
						"sid": msid,
						"title": self._titles_by_source.get(source, {}).get(msid, ""),
					})
			if not any_match:
				unmatched.append(prefix)
		return {"matched_zero_call": zero, "unmatched_prefixes": unmatched}

	def build_snapshot(self, since_spec: Optional[str], source_filter: str) -> dict[str, Any]:
		total_calls = sum(self.tool_counts.values())
		total_sessions = len(self.sessions)
		total_errors = sum(self.error_counts.values())
		total_soft = sum(self.soft_counts.values())
		eval_calls = self.tool_counts.get("evaluate_js", 0)
		eval_pct = round(100.0 * eval_calls / total_calls, 2) if total_calls else 0.0
		err_pct = round(100.0 * total_errors / total_calls, 2) if total_calls else 0.0

		sess_calls = [s["calls"] for s in self.sessions]
		sess_chars = [s["chars"] for s in self.sessions]
		total_chars = sum(sess_chars)
		agy_sessions = self.sessions_by_source.get("agy", 0)

		tools_summary: dict[str, dict[str, Any]] = {}
		for tool, cnt in self.tool_counts.most_common():
			errs = sum(self.tool_errors[tool].values())
			soft = sum(self.tool_soft[tool].values())
			chars_list = self.call_chars[tool]
			input_list = self.call_input_chars[tool]
			lats = self.call_latencies[tool]
			sd_chars = self.snap_diff_call_chars[tool]
			tools_summary[tool] = {
				"calls": cnt,
				"share_pct": round(100.0 * cnt / total_calls, 2) if total_calls else 0.0,
				"errors": errs,
				"error_rate_pct": round(100.0 * errs / cnt, 2) if cnt else 0.0,
				"soft_outcomes": soft,
				"avg_chars": round(sum(chars_list) / len(chars_list), 1) if chars_list else 0.0,
				"total_chars": sum(chars_list),
				"avg_input_chars": round(sum(input_list) / len(input_list), 1) if input_list else 0.0,
				"total_input_chars": sum(input_list),
				"snap_diff_calls": len(sd_chars),
				"snap_diff_avg_chars": round(sum(sd_chars) / len(sd_chars), 1) if sd_chars else 0.0,
				"median_latency_s": round(statistics.median(lats), 2) if lats else None,
				"p95_latency_s": round(percentile(lats, 95), 2) if lats else None,
				"error_types": dict(self.tool_errors[tool].most_common()),
			}

		underused = []
		for tool in KNOWN_TOOLS:
			cnt = self.tool_counts.get(tool, 0)
			share = round(100.0 * cnt / total_calls, 2) if total_calls else 0.0
			if cnt == 0 or share < 1.0:
				underused.append({"tool": tool, "calls": cnt, "share_pct": share})
		underused.sort(key=lambda x: (x["calls"], x["tool"]))

		all_lats = [v for vals in self.call_latencies.values() for v in vals]

		return {
			"schema_version": SCHEMA_VERSION,
			"generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
			"filters": {
				"since": since_spec,
				"since_utc": self.since.isoformat() if self.since else None,
				"source": source_filter,
				"included_ids": self.includes,
				"excluded_ids": self.excludes,
				"slow_threshold_s": self.slow_threshold,
			},
			"summary": {
				"sessions": total_sessions,
				"sessions_by_source": dict(self.sessions_by_source),
				"total_calls": total_calls,
				"calls_by_source": dict(self.by_source),
				"total_errors": total_errors,
				"error_rate_pct": err_pct,
				"total_soft_outcomes": total_soft,
				"evaluate_js_calls": eval_calls,
				"evaluate_js_share_pct": eval_pct,
				"mcp_timeouts_3m": len(self.mcp_timeouts),
				"slow_non_timeout_calls": len(self.slow_calls),
				"approval_wait_calls_gt_180s": len(self.approval_wait_calls),
				"validation_errors_total": sum(self.validation_errors.values()),
				"silent_param_mismatches_total": sum(self.silent_param_mismatches.values()),
				"schema_reads_total": self.schema_reads_total,
				"schema_reads_in_browser_sessions": self.schema_reads_in_browser_sessions,
				"schema_reads_per_session": round(self.schema_reads_in_browser_sessions / total_sessions, 2) if total_sessions else 0.0,
				"schema_reads_per_agy_session": round(sum(s["schema_reads"] for s in self.sessions if s["source"] == "agy") / agy_sessions, 2) if agy_sessions else 0.0,
				"schema_read_chars": self.schema_chars_total,
				"total_input_chars": self.input_chars_total,
				"agy_output_overflows": self.agy_overflow_expansions,
				"shared_execute_outputs": sum(s.get("shared_execute_outputs", 0) for s in self.sessions),
				"auth_or_login_sessions": self.auth_sessions,
				"auth_or_login_pct": round(100.0 * self.auth_sessions / total_sessions, 1) if total_sessions else 0.0,
				"screenshot_total": self.screenshot_total,
				"screenshot_followed_by_read": self.screenshot_followed_by_read,
				"snap_diff_calls": self.snap_diff_calls,
				"snap_diff_avg_output_chars": round(sum(self.snap_diff_chars) / len(self.snap_diff_chars), 1) if self.snap_diff_chars else 0.0,
				"snap_diff_total_output_chars": sum(self.snap_diff_chars),
				"snapshot_diff_calls": self.snapshot_diff_calls,
				"snapshot_diff_avg_chars": round(sum(self.snapshot_diff_chars) / len(self.snapshot_diff_chars), 1) if self.snapshot_diff_chars else 0.0,
				"snapshot_diff_fallbacks": self.snapshot_diff_fallbacks,
				"error_then_retry": self.error_then_retry,
				"total_output_chars": total_chars,
				"calls_per_session": {
					"median": round(statistics.median(sess_calls), 1) if sess_calls else 0.0,
					"mean": round(statistics.mean(sess_calls), 1) if sess_calls else 0.0,
					"p90": round(percentile([float(x) for x in sess_calls], 90), 1) if sess_calls else 0.0,
					"max": max(sess_calls) if sess_calls else 0,
				},
				"chars_per_session": {
					"median": int(statistics.median(sess_chars)) if sess_chars else 0,
					"mean": int(statistics.mean(sess_chars)) if sess_chars else 0,
					"p90": int(percentile([float(x) for x in sess_chars], 90)) if sess_chars else 0,
					"max": max(sess_chars) if sess_chars else 0,
				},
				"latency_non_timeout_s": {
					"samples": len(all_lats),
					"median": round(statistics.median(all_lats), 2) if all_lats else 0.0,
					"p95": round(percentile(all_lats, 95), 2) if all_lats else 0.0,
					"max": round(max(all_lats), 2) if all_lats else 0.0,
				},
			},
			"tools": tools_summary,
			"underused_tools": underused,
			"errors": {
				"by_type": dict(self.error_counts.most_common()),
				"soft_outcomes": dict(self.soft_counts.most_common()),
				"validation_errors": dict(self.validation_errors.most_common()),
				"silent_param_mismatches": dict(self.silent_param_mismatches.most_common()),
				"click_reasons": dict(self.click_reasons.most_common()),
				"status_reasons": dict(self.status_reasons.most_common()),
				"navigate_reasons": dict(self.navigate_reasons.most_common()),
				"samples": dict(self.error_samples),
				"click_samples": self.click_samples,
				"status_samples": self.status_samples,
			},
			"evaluate_js": {
				"total": eval_calls,
				"share_pct": eval_pct,
				"intents": dict(self.js_intents.most_common()),
				"feature_flags": dict(self.js_flags.most_common()),
				"samples": dict(self.js_samples),
			},
			"latency": {
				"mcp_timeouts": self.mcp_timeouts,
				"slow_calls": sorted(self.slow_calls, key=lambda x: x["duration_s"], reverse=True),
				"approval_wait_calls_gt_180s": sorted(self.approval_wait_calls, key=lambda x: x["duration_s"], reverse=True),
			},
			"domains": dict(self.domains.most_common()),
			"other_browser_mcps": dict(self.other_browser_mcps.most_common()),
			"browser_subagents": self.browser_subagents,
			"session_match": self._compute_session_match(),
			"headless_switches": self.headless_switches,
			"consecutive_same_tool": dict(self.consecutive_same_tool.most_common()),
			"sessions": [
				{
					**s,
					"first_call_at": s["first_call_at"].isoformat() if isinstance(s.get("first_call_at"), datetime.datetime) else s.get("first_call_at"),
					"last_call_at": s["last_call_at"].isoformat() if isinstance(s.get("last_call_at"), datetime.datetime) else s.get("last_call_at"),
				}
				for s in sorted(self.sessions, key=lambda x: x["calls"], reverse=True)
			],
		}


def _rate_per_1k(count: int, total_calls: int) -> float:
	return round(1000.0 * count / total_calls, 2) if total_calls else 0.0


def compute_diff(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
	bs = baseline.get("summary", {})
	cs = current.get("summary", {})
	bt = baseline.get("tools", {})
	ct = current.get("tools", {})
	be = baseline.get("evaluate_js", {})
	ce = current.get("evaluate_js", {})

	b_calls = bs.get("total_calls", 0)
	c_calls = cs.get("total_calls", 0)

	def schema_reads_per_agy(s: dict[str, Any]) -> float:
		val = s.get("schema_reads_per_agy_session")
		if val is not None:
			return val
		agy = s.get("sessions_by_source", {}).get("agy", 0)
		return round(s.get("schema_reads_in_browser_sessions", 0) / agy, 2) if agy else 0.0

	notes = []
	if bs.get("schema_reads_per_agy_session") is None:
		notes.append(
			"Legacy baseline: 'Schema reads / AGY session' before-value derived from "
			"schema_reads_in_browser_sessions / AGY sessions; the historical numerator may include non-AGY reads."
		)

	def row(label: str, before: float, after: float, unit: str = "", lower_is_better: Optional[bool] = True) -> dict[str, Any]:
		delta = round(after - before, 2)
		status = "flat"
		if delta != 0 and lower_is_better is not None:
			improved = (delta < 0) if lower_is_better else (delta > 0)
			status = "improved" if improved else "regressed"
		return {
			"metric": label,
			"before": before,
			"after": after,
			"delta": delta,
			"unit": unit,
			"status": status,
		}

	kpis = [
		row("Sessions", bs.get("sessions", 0), cs.get("sessions", 0), "", None),
		row("Total calls", b_calls, c_calls, "", None),
		row("Calls / session (median)", bs.get("calls_per_session", {}).get("median", 0), cs.get("calls_per_session", {}).get("median", 0), "", True),
		row("Chars / session (median)", bs.get("chars_per_session", {}).get("median", 0), cs.get("chars_per_session", {}).get("median", 0), "ch", True),
		row("evaluate_js share", bs.get("evaluate_js_share_pct", 0), cs.get("evaluate_js_share_pct", 0), "%", True),
		row("Overall error rate", bs.get("error_rate_pct", 0), cs.get("error_rate_pct", 0), "%", True),
		row("click error rate", bt.get("click", {}).get("error_rate_pct", 0), ct.get("click", {}).get("error_rate_pct", 0), "%", True),
		row("status error rate", bt.get("status", {}).get("error_rate_pct", 0), ct.get("status", {}).get("error_rate_pct", 0), "%", True),
		row("navigate error rate", bt.get("navigate", {}).get("error_rate_pct", 0), ct.get("navigate", {}).get("error_rate_pct", 0), "%", True),
		row("3m MCP timeouts / 1k calls", _rate_per_1k(bs.get("mcp_timeouts_3m", 0), b_calls), _rate_per_1k(cs.get("mcp_timeouts_3m", 0), c_calls), "/1k", True),
		row("Slow non-timeout / 1k calls", _rate_per_1k(bs.get("slow_non_timeout_calls", 0), b_calls), _rate_per_1k(cs.get("slow_non_timeout_calls", 0), c_calls), "/1k", True),
		row("Validation errors / 1k calls", _rate_per_1k(bs.get("validation_errors_total", 0), b_calls), _rate_per_1k(cs.get("validation_errors_total", 0), c_calls), "/1k", True),
		row("Silent arg drops / 1k calls", _rate_per_1k(bs.get("silent_param_mismatches_total", 0), b_calls), _rate_per_1k(cs.get("silent_param_mismatches_total", 0), c_calls), "/1k", True),
		row("Schema reads / session", bs.get("schema_reads_per_session", 0), cs.get("schema_reads_per_session", 0), "/sess", True),
		row("Schema reads / AGY session", schema_reads_per_agy(bs), schema_reads_per_agy(cs), "/agy", True),
		row("snapshot avg chars", bt.get("snapshot", {}).get("avg_chars", 0), ct.get("snapshot", {}).get("avg_chars", 0), "ch", True),
		row("batch share", bt.get("batch", {}).get("share_pct", 0), ct.get("batch", {}).get("share_pct", 0), "%", False),
		row("state share", bt.get("state", {}).get("share_pct", 0), ct.get("state", {}).get("share_pct", 0), "%", False),
	]

	b_intents = be.get("intents", {})
	c_intents = ce.get("intents", {})
	b_eval = max(1, be.get("total", 0))
	c_eval = max(1, ce.get("total", 0))
	intent_keys = sorted(set(b_intents) | set(c_intents), key=lambda k: c_intents.get(k, 0) + b_intents.get(k, 0), reverse=True)
	js_deltas = []
	for k in intent_keys:
		b_pct = round(100.0 * b_intents.get(k, 0) / b_eval, 1) if be.get("total", 0) else 0.0
		c_pct = round(100.0 * c_intents.get(k, 0) / c_eval, 1) if ce.get("total", 0) else 0.0
		js_deltas.append({
			"intent": k,
			"before_count": b_intents.get(k, 0),
			"after_count": c_intents.get(k, 0),
			"before_pct": b_pct,
			"after_pct": c_pct,
			"delta_pp": round(c_pct - b_pct, 1),
		})

	return {
		"baseline_generated_at": baseline.get("generated_at"),
		"baseline_since": baseline.get("filters", {}).get("since"),
		"current_generated_at": current.get("generated_at"),
		"current_since": current.get("filters", {}).get("since"),
		"notes": notes,
		"kpis": kpis,
		"evaluate_js_intents": js_deltas,
	}


def format_diff(diff: dict[str, Any]) -> str:
	lines = [
		"# Baseline Diff Scorecard",
		f"Baseline: {diff.get('baseline_generated_at', '?')} (since={diff.get('baseline_since') or 'all'})",
		f"Current:  {diff.get('current_generated_at', '?')} (since={diff.get('current_since') or 'all'})",
		"",
		f"{'Metric':30s} | {'Before':>10s} | {'After':>10s} | {'Delta':>10s} | Status",
		"-" * 79,
	]
	for note in diff.get("notes", []):
		lines.append(f"NOTE: {note}")
	for item in diff["kpis"]:
		unit = item["unit"]
		b_str = f"{item['before']}{unit}"
		a_str = f"{item['after']}{unit}"
		d = item["delta"]
		sign = "+" if d > 0 else ""
		d_unit = "pp" if unit == "%" else unit
		d_str = f"{sign}{d}{d_unit}"
		tag = {"improved": "OK", "regressed": "REGRESSED", "flat": "-"}[item["status"]]
		lines.append(f"{item['metric']:30s} | {b_str:>10s} | {a_str:>10s} | {d_str:>10s} | {tag}")

	if diff["evaluate_js_intents"]:
		lines.append("")
		lines.append("evaluate_js Intent Shift (% of evaluate_js calls):")
		for item in diff["evaluate_js_intents"][:10]:
			sign = "+" if item["delta_pp"] > 0 else ""
			lines.append(
				f"  {item['intent']:24s}: {item['before_count']:4d} ({item['before_pct']:4.1f}%) -> "
				f"{item['after_count']:4d} ({item['after_pct']:4.1f}%) [{sign}{item['delta_pp']}pp]"
			)
	return "\n".join(lines)


def format_report(snap: dict[str, Any], top_n: int, max_samples: int, diff: Optional[dict[str, Any]] = None) -> str:
	s = snap["summary"]
	f = snap["filters"]
	lines: list[str] = []

	if diff is not None:
		lines.append(format_diff(diff))
		lines.append("")

	lines.append("# Stealth-Browser Usage Audit")
	window_parts = [
		f"since={f['since'] or 'all-time'}",
		f"source={f['source']}",
	]
	if f.get("included_ids"):
		window_parts.append(f"session={','.join(f['included_ids'])}")
	window_parts.append(f"excluded={len(f['excluded_ids'])}")
	window_parts.append(f"slow>={f['slow_threshold_s']}s")
	lines.append("Window: " + " | ".join(window_parts))
	match_info = snap.get("session_match") or {}
	zero = match_info.get("matched_zero_call", [])
	unmatched = match_info.get("unmatched_prefixes", [])
	if zero:
		zs = ", ".join(f"{z['sid']} ({z['source']}, {z['title'] or 'untitled'})" for z in zero)
		lines.append(f"NOTE: {len(zero)} matched session(s) with 0 attributed stealth-browser calls: {zs}")
	if unmatched:
		lines.append(f"NOTE: no matching session ID for prefix(es): {', '.join(unmatched)}")
	lines.append(
		f"Sessions: {s['sessions']} {s['sessions_by_source']} | "
		f"Calls: {s['total_calls']} {s['calls_by_source']} | "
		f"Errors: {s['total_errors']} ({s['error_rate_pct']}%) | "
		f"Soft notices: {s['total_soft_outcomes']}"
	)
	lines.append(
		f"evaluate_js share: {s['evaluate_js_calls']}/{s['total_calls']} ({s['evaluate_js_share_pct']}%) | "
		f"3m MCP timeouts: {s['mcp_timeouts_3m']} | "
		f"Slow (>={f['slow_threshold_s']}s, non-timeout): {s['slow_non_timeout_calls']} | "
		f"Validation errs: {s['validation_errors_total']}"
	)
	cps = s["calls_per_session"]
	chps = s["chars_per_session"]
	lat = s["latency_non_timeout_s"]
	lines.append(
		f"Calls/session: median={cps['median']}, mean={cps['mean']}, p90={cps['p90']}, max={cps['max']}"
	)
	lines.append(
		f"Output chars/session: median={chps['median']:,}, mean={chps['mean']:,}, p90={chps['p90']:,}, max={chps['max']:,} "
		f"(total={s['total_output_chars']:,})"
	)
	lines.append(
		f"Latency (non-timeout, n={lat['samples']}): median={lat['median']}s, p95={lat['p95']}s, max={lat['max']}s"
	)
	lines.append(
		f"Schema JSON read_file: {s['schema_reads_in_browser_sessions']} in browser sessions "
		f"({s['schema_reads_per_session']}/sess overall, {s['schema_reads_per_agy_session']}/AGY sess, {s['schema_reads_total']} total, "
		f"{s['schema_read_chars']:,} ch) | "
		f"Input arg chars: {s['total_input_chars']:,} | AGY output overflows expanded: {s['agy_output_overflows']} | "
		f"Screenshots: {s['screenshot_total']} ({s['screenshot_followed_by_read']} read_file after)"
	)
	lines.append(
		f"Auth/login/2FA/CAPTCHA sessions: {s['auth_or_login_sessions']}/{s['sessions']} ({s['auth_or_login_pct']}%) | "
		f"Error->immediate retry: {s['error_then_retry']}"
	)
	lines.append(
		f"Snapshot diff calls: {s.get('snapshot_diff_calls', 0)} "
		f"(avg {s.get('snapshot_diff_avg_chars', 0.0):.0f} ch/call, "
		f"full-snapshot fallbacks: {s.get('snapshot_diff_fallbacks', 0)})"
	)
	if snap["other_browser_mcps"] or snap["browser_subagents"]:
		lines.append(
			f"Other browser MCPs: {snap['other_browser_mcps']} | Built-in browser subagents: {len(snap['browser_subagents'])}"
		)

	lines.append("\n## Tool Frequency, Errors & Latency")
	lines.append(
		f"{'Tool':18s} | {'Calls':>5s} | {'Share':>6s} | {'Errs':>4s} | {'Err%':>5s} | {'AvgCh':>6s} | {'AvgIn':>6s} | {'MedS':>5s} | {'P95S':>5s} | Top Errors"
	)
	lines.append("-" * 100)
	for tool, info in snap["tools"].items():
		med = f"{info['median_latency_s']:.1f}" if info["median_latency_s"] is not None else "-"
		p95 = f"{info['p95_latency_s']:.1f}" if info["p95_latency_s"] is not None else "-"
		top_errs = ", ".join(f"{k}:{v}" for k, v in list(info["error_types"].items())[:3])
		lines.append(
			f"{tool:18s} | {info['calls']:5d} | {info['share_pct']:5.1f}% | {info['errors']:4d} | "
			f"{info['error_rate_pct']:4.1f}% | {info['avg_chars']:6.0f} | {info['avg_input_chars']:6.0f} | {med:>5s} | {p95:>5s} | {top_errs}"
		)

	underused_str = ", ".join(f"{u['tool']}({u['calls']})" for u in snap["underused_tools"])
	lines.append(f"\nUnderused tools (<1% share): {underused_str}")

	ej = snap["evaluate_js"]
	lines.append(f"\n## evaluate_js Breakdown ({ej['total']} calls, {ej['share_pct']}%)")
	if ej["feature_flags"]:
		flags_str = ", ".join(f"{k}={v}" for k, v in ej["feature_flags"].items())
		lines.append(f"Feature flags (non-exclusive): {flags_str}")
	for intent, cnt in ej["intents"].items():
		pct = 100.0 * cnt / ej["total"] if ej["total"] else 0.0
		lines.append(f"  {intent:24s}: {cnt:4d} ({pct:4.1f}%)")
		for sample in ej["samples"].get(intent, [])[:max_samples]:
			lines.append(f"      [{sample['sid']}] ({sample['title']}) {sample['expr']}")

	errs = snap["errors"]
	lines.append("\n## Error Breakdown")
	for etype, cnt in errs["by_type"].items():
		lines.append(f"  {etype:24s}: {cnt:4d}")
		for sample in errs["samples"].get(etype, [])[:max_samples]:
			lines.append(f"      [{sample['tool']}@{sample['sid']}] args={sample['args']} => {sample['out']}")
	if errs["soft_outcomes"]:
		lines.append("Soft outcomes / guardrails: " + ", ".join(f"{k}={v}" for k, v in errs["soft_outcomes"].items()))

	if errs["validation_errors"] or errs.get("silent_param_mismatches"):
		lines.append("\n## Parameter Mismatches (Validation Errors & Silently Ignored Args)")
		for sig, cnt in errs["validation_errors"].items():
			lines.append(f"  {cnt:3d}x  [validation_error] {sig}")
		for sig, cnt in errs.get("silent_param_mismatches", {}).items():
			lines.append(f"  {cnt:3d}x  [silent_ignored]   {sig}")

	if errs["click_reasons"]:
		lines.append("\n## click() Failure Root Causes")
		for reason, cnt in errs["click_reasons"].items():
			lines.append(f"  {reason:28s}: {cnt:3d}")
		for sample in errs["click_samples"][:max_samples]:
			lines.append(f"      [{sample['sid']}] ({sample['reason']}) sel={sample['selector']!r} => {sample['out']}")

	if errs["status_reasons"]:
		lines.append("\n## status() Failure Root Causes")
		for reason, cnt in errs["status_reasons"].items():
			lines.append(f"  {reason:28s}: {cnt:3d}")
		for sample in errs["status_samples"][:max_samples]:
			lines.append(f"      [{sample['sid']}] ({sample['reason']}) => {sample['out']}")

	if errs["navigate_reasons"]:
		lines.append("\n## navigate() Failure Root Causes")
		for reason, cnt in errs["navigate_reasons"].items():
			lines.append(f"  {reason:28s}: {cnt:3d}")

	lat_data = snap["latency"]
	gt_180 = len(lat_data.get("approval_wait_calls_gt_180s", []))
	lines.append(
		f"\n## Slow & Hung Calls (3m MCP Timeouts: {len(lat_data['mcp_timeouts'])}, "
		f"Slow {f['slow_threshold_s']}s-180s: {len(lat_data['slow_calls'])}, "
		f">180s approval-wait: {gt_180})"
	)
	if lat_data["mcp_timeouts"]:
		by_tool = collections.Counter(x["tool"] for x in lat_data["mcp_timeouts"])
		lines.append("  3m MCP timeouts by tool: " + ", ".join(f"{k}={v}" for k, v in by_tool.most_common()))
	for item in lat_data["slow_calls"][:top_n]:
		lines.append(
			f"  {item['duration_s']:6.1f}s | {item['sid']} | {item['tool']:16s} | {item['args']} => {item['tail']}"
		)

	if snap["domains"]:
		lines.append(f"\n## Top {top_n} Domains")
		for host, cnt in list(snap["domains"].items())[:top_n]:
			lines.append(f"  {host:36s}: {cnt:4d}")

	if snap["sessions"]:
		lines.append(f"\n## Top {top_n} Heaviest Sessions")
		for sess in snap["sessions"][:top_n]:
			lines.append(
				f"  {sess['date']:10s} | {sess['source']:8s} | {sess['sid'][:10]} | "
				f"{sess['calls']:3d} calls | {sess['errors']:2d} errs | "
				f"{sess['schema_reads']:2d} sch | {sess['chars']:7d} ch | "
				f"{sess['title'][:38]} | {sess['domains'][:3]}"
			)

	return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(
		prog="stealth-browser-audit",
		description="Audit local AGY transcripts and OpenCode databases for stealth-browser usage, errors, latency, and workarounds.",
		formatter_class=argparse.RawDescriptionHelpFormatter,
		epilog=(
			"Examples:\n"
			"  stealth-browser-audit\n"
			"  stealth-browser-audit --session 3eeca926\n"
			"  stealth-browser-audit --since 14d --exclude 3eeca926\n"
			"  stealth-browser-audit --save-baseline /tmp/sb-baseline.json\n"
			"  stealth-browser-audit --since 14d --diff /tmp/sb-baseline.json\n"
			"  stealth-browser-audit --json | jq .summary"
		),
	)
	parser.add_argument(
		"--since",
		help="Filter calls/sessions on or after a relative duration (7d, 30d, 24h, 2w) or ISO date (YYYY-MM-DD).",
	)
	parser.add_argument(
		"--session",
		action="append",
		default=[],
		help="Conversation/session ID (or prefix) to include (audit only these sessions). Repeatable or comma-separated. A matched session with 0 attributed calls is reported distinctly from no match.",
	)
	parser.add_argument(
		"--exclude",
		action="append",
		default=[],
		help="Conversation/session ID (or prefix) to exclude. Repeatable or comma-separated.",
	)
	parser.add_argument(
		"--source",
		choices=("all", "agy", "opencode"),
		default="all",
		help="Session source to mine (default: all).",
	)
	parser.add_argument(
		"--slow-threshold",
		type=float,
		default=20.0,
		help="Seconds threshold for reporting slow non-timeout calls (default: 20.0).",
	)
	parser.add_argument(
		"--top",
		type=int,
		default=15,
		help="Max rows for top domains, slow calls, and heaviest sessions (default: 15).",
	)
	parser.add_argument(
		"--samples",
		type=int,
		default=2,
		help="Max example snippets per error / evaluate_js category (default: 2; 0 hides samples).",
	)
	parser.add_argument(
		"--json",
		action="store_true",
		help="Output machine-readable JSON snapshot to stdout.",
	)
	parser.add_argument(
		"--save-baseline",
		metavar="PATH",
		help="Save the JSON snapshot to PATH for future --diff comparisons.",
	)
	parser.add_argument(
		"--diff",
		metavar="BASELINE_JSON",
		help="Compare current audit against a previously saved JSON baseline.",
	)
	parser.add_argument(
		"--cache-dir",
		metavar="DIR",
		help="Directory for incremental per-session SQLite cache (default: ~/.cache/stealth-browser-audit or STEALTH_BROWSER_AUDIT_CACHE_DIR).",
	)
	parser.add_argument(
		"--no-cache",
		action="store_true",
		help="Disable reading and writing the incremental per-session cache.",
	)
	return parser


def main() -> int:
	parser = build_parser()
	args = parser.parse_args()

	since_dt = parse_since(args.since)
	includes: list[str] = []
	for item in args.session:
		for part in item.split(","):
			part = part.strip()
			if part:
				includes.append(part)
	excludes: list[str] = []
	for item in args.exclude:
		for part in item.split(","):
			part = part.strip()
			if part:
				excludes.append(part)
	env_cid = os.environ.get("AGY_CONVERSATION_ID", "").strip()
	if env_cid and not matches_any_prefix(env_cid, includes) and env_cid not in excludes:
		excludes.append(env_cid)

	cache_dir = Path(args.cache_dir).expanduser() if args.cache_dir else None
	collector = AuditCollector(
		since=since_dt,
		includes=includes,
		excludes=excludes,
		slow_threshold=args.slow_threshold,
		max_samples=max(args.samples, 0),
		cache_dir=cache_dir,
		use_cache=not args.no_cache,
	)
	if args.source in ("all", "agy"):
		collector.collect_agy()
	if args.source in ("all", "opencode"):
		collector.collect_opencode()

	snapshot = collector.build_snapshot(args.since, args.source)

	diff_data: Optional[dict[str, Any]] = None
	if args.diff:
		diff_path = Path(args.diff).expanduser()
		try:
			baseline = json.loads(diff_path.read_text(encoding="utf-8"))
		except Exception as exc:
			print(f"Error reading baseline {diff_path}: {exc}", file=sys.stderr)
			return 2
		diff_data = compute_diff(baseline, snapshot)

	if args.save_baseline:
		out_path = Path(args.save_baseline).expanduser()
		out_path.parent.mkdir(parents=True, exist_ok=True)
		out_path.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")

	if args.json:
		payload = {"snapshot": snapshot, "diff": diff_data} if diff_data is not None else snapshot
		print(json.dumps(payload, indent=2, default=str))
	else:
		print(format_report(snapshot, top_n=args.top, max_samples=args.samples, diff=diff_data))

	return 0


if __name__ == "__main__":
	raise SystemExit(main())
