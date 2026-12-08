#!/usr/bin/env python3
"""Persistent-stdio MCP job driver for stealth-browser script runs (batch alias kept for back-compat)."""

__version__ = "0.2.1"

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from typing import Any, Optional

PROTOCOL_VERSION = "2026-07-28"
REQUEST_TIMEOUT_S = 300.0
TERMINATE_TIMEOUT_S = 5.0
POLL_INTERVAL_S = 0.1
STDERR_TAIL_CHARS = 2000


def _build_arg_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(
		prog="stealth-browser job",
		description=(
			"Run a JSON list of MCP tool/resource calls against one persistent stealth-browser "
			"stdio server process: every payload goes to disk in --out-dir and only compact "
			"previews (file, length, first N chars) are printed, one JSON line per call."
		),
	)
	parser.add_argument("--calls", required=True, metavar="CALLS.json", help='JSON file holding a list of {"name": tool, "args": {...}, "save_as": file} or {"resource": uri} entries')
	parser.add_argument("--out-dir", required=True, metavar="DIR", help="Directory for per-call payload files (created with mode 0700 if missing)")
	parser.add_argument(
		"--preview-chars",
		type=_non_negative_int,
		default=600,
		metavar="N",
		help="Truncate each printed preview to N chars (default: 600)",
	)
	return parser


def _non_negative_int(value: str) -> int:
	try:
		parsed = int(value)
	except ValueError as exc:
		raise argparse.ArgumentTypeError(f"Invalid integer: {value!r}") from exc
	if parsed < 0:
		raise argparse.ArgumentTypeError(f"Must be >= 0 (got {parsed})")
	return parsed


def _server_command() -> list[str]:
	script = os.path.join(os.path.dirname(os.path.realpath(__file__)), "stealth_browser_cli.py")
	return [sys.executable, script]


def _sanitize_stem(name: str) -> str:
	stem = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in name)
	return stem.strip("-") or "call"


def _truncate_preview(text: str, limit: int) -> str:
	return text[:max(0, limit)]


def load_calls(path: str) -> list[dict]:
	with open(path, "r", encoding="utf-8") as f:
		try:
			data = json.load(f)
		except json.JSONDecodeError as exc:
			raise ValueError(f"Invalid JSON in calls file {path}: {exc}") from exc
	if not isinstance(data, list):
		raise ValueError(f"Calls file {path} must contain a JSON list")
	calls: list[dict] = []
	for idx, entry in enumerate(data):
		if not isinstance(entry, dict):
			raise ValueError(f"Call #{idx} must be a JSON object")
		name = entry.get("name")
		resource = entry.get("resource")
		if not name and not resource:
			raise ValueError(f'Call #{idx} must set either "name" (tool) or "resource" (URI)')
		if name and resource:
			raise ValueError(f'Call #{idx} must not set both "name" and "resource"')
		if name is not None and not isinstance(name, str):
			raise ValueError(f'Call #{idx} "name" must be a string')
		if resource is not None and not isinstance(resource, str):
			raise ValueError(f'Call #{idx} "resource" must be a string')
		if "args" in entry and not isinstance(entry["args"], dict):
			raise ValueError(f'Call #{idx} "args" must be a JSON object')
		if "save_as" in entry:
			if not isinstance(entry["save_as"], str) or not entry["save_as"].strip():
				raise ValueError(f'Call #{idx} "save_as" must be a non-empty string')
		calls.append(entry)
	return calls


def _extract_json_values(buf: bytearray) -> list[Any]:
	values: list[Any] = []
	start = 0
	depth = 0
	in_string = False
	escaped = False
	for i in range(len(buf)):
		ch = buf[i:i + 1]
		if in_string:
			if escaped:
				escaped = False
			elif ch == b"\\":
				escaped = True
			elif ch == b'"':
				in_string = False
			continue
		if ch == b'"':
			in_string = True
		elif ch in (b"{", b"["):
			if depth == 0:
				start = i
			depth += 1
		elif ch in (b"}", b"]"):
			depth -= 1
			if depth == 0:
				values.append(json.loads(bytes(buf[start:i + 1])))
	if depth == 0 and not in_string:
		del buf[:len(buf)]
	else:
		del buf[:start]
	return values


class _StdioRpc:
	def __init__(self, cmd: list[str], request_timeout: Optional[float] = None):
		self.proc = subprocess.Popen(
			cmd,
			stdin=subprocess.PIPE,
			stdout=subprocess.PIPE,
			stderr=subprocess.PIPE,
		)
		self.request_timeout = REQUEST_TIMEOUT_S if request_timeout is None else request_timeout
		self._stderr_lines: list[str] = []
		self._buf = bytearray()
		self._pending: dict[int, dict[str, Any]] = {}
		self._lock = threading.Lock()
		self._reader = threading.Thread(target=self._read_loop, daemon=True)
		self._reader.start()
		self._stderr_reader = threading.Thread(target=self._drain_stderr, daemon=True)
		self._stderr_reader.start()

	def _drain_stderr(self) -> None:
		assert self.proc.stderr is not None
		for raw in iter(self.proc.stderr.readline, b""):
			self._stderr_lines.append(raw.decode("utf-8", errors="replace"))

	def _stderr_tail(self) -> str:
		tail = "".join(self._stderr_lines[-20:]).strip()
		if len(tail) > STDERR_TAIL_CHARS:
			tail = tail[-STDERR_TAIL_CHARS:]
		return tail

	def _read_loop(self) -> None:
		while True:
			chunk = self.proc.stdout.read1(65536)
			if not chunk:
				break
			with self._lock:
				self._buf.extend(chunk)
				try:
					values = _extract_json_values(self._buf)
				except (json.JSONDecodeError, ValueError):
					self._buf.clear()
					continue
				pending = self._pending
			for value in values:
				msg_id = value.get("id") if isinstance(value, dict) else None
				if msg_id is None:
					continue
				waiter = pending.get(msg_id)
				if waiter is not None:
					waiter["response"] = value
					waiter["event"].set()

	def _wait_response(self, waiter: dict[str, Any], method: str) -> None:
		deadline = time.monotonic() + self.request_timeout
		while not waiter["event"].wait(POLL_INTERVAL_S):
			if self.proc.poll() is not None:
				if waiter["event"].wait(POLL_INTERVAL_S):
					return
				tail = self._stderr_tail()
				detail = f"; stderr:\n{tail}" if tail else ""
				raise RuntimeError(f"Server exited with code {self.proc.returncode} while waiting for {method} response{detail}")
			if time.monotonic() >= deadline:
				tail = self._stderr_tail()
				detail = f"; stderr:\n{tail}" if tail else ""
				raise TimeoutError(f"Timed out waiting for {method} response after {self.request_timeout}s{detail}")

	def request(self, method: str, params: dict) -> dict:
		with self._lock:
			msg_id = max(self._pending.keys(), default=0) + 1
			waiter = {"event": threading.Event(), "response": None}
			self._pending[msg_id] = waiter
		assert self.proc.stdin is not None
		try:
			line = json.dumps({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params})
			self.proc.stdin.write((line + "\n").encode("utf-8"))
			self.proc.stdin.flush()
		except (OSError, ValueError) as exc:
			with self._lock:
				self._pending.pop(msg_id, None)
			raise RuntimeError(f"Failed to send {method} request: {exc}") from exc
		try:
			self._wait_response(waiter, method)
		except (RuntimeError, TimeoutError):
			with self._lock:
				self._pending.pop(msg_id, None)
			raise
		return waiter["response"]

	def notify(self, method: str, params: Optional[dict] = None) -> None:
		assert self.proc.stdin is not None
		message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
		if params is not None:
			message["params"] = params
		self.proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
		self.proc.stdin.flush()

	def initialize(self) -> dict:
		resp = self.request(
			"initialize",
			{
				"protocolVersion": PROTOCOL_VERSION,
				"capabilities": {},
				"clientInfo": {"name": "stealth-browser-job", "version": __version__},
			},
		)
		if "error" in resp:
			raise RuntimeError(f"Server rejected initialize: {resp['error']}")
		self.notify("notifications/initialized")
		return resp.get("result", {})

	def close(self) -> None:
		try:
			if self.proc.stdin is not None:
				self.proc.stdin.close()
		except OSError:
			pass
		try:
			self.proc.wait(timeout=TERMINATE_TIMEOUT_S)
		except subprocess.TimeoutExpired:
			self.proc.terminate()
			try:
				self.proc.wait(timeout=TERMINATE_TIMEOUT_S)
			except subprocess.TimeoutExpired:
				self.proc.kill()


def _tool_payload(result: Any) -> tuple[bool, str, str]:
	if result is None:
		return False, "{}", "json"
	if not isinstance(result, dict):
		return True, json.dumps(result), "txt"
	if isinstance(result.get("structuredContent"), dict):
		return not result.get("isError", False), json.dumps(result["structuredContent"]), "json"
	parts: list[str] = []
	for item in result.get("content") or []:
		if isinstance(item, dict) and isinstance(item.get("text"), str):
			parts.append(item["text"])
		else:
			parts.append(json.dumps(item))
	if not parts:
		return not result.get("isError", False), json.dumps(result), "json"
	return not result.get("isError", False), "\n".join(parts), "txt"


def _resource_payload(result: Any) -> tuple[bool, str, str]:
	if not isinstance(result, dict) or not isinstance(result.get("contents"), list):
		return False, json.dumps(result if result is not None else {}), "json"
	parts: list[str] = []
	for item in result["contents"]:
		if isinstance(item, dict) and isinstance(item.get("text"), str):
			parts.append(item["text"])
		else:
			parts.append(json.dumps(item))
	return True, "\n".join(parts), "txt"


def _run_call(rpc: _StdioRpc, call: dict) -> tuple[bool, str, str]:
	if call.get("resource"):
		resp = rpc.request("resources/read", {"uri": call["resource"]})
	else:
		params: dict[str, Any] = {"name": call["name"], "arguments": call.get("args", {})}
		resp = rpc.request("tools/call", params)
	if not isinstance(resp, dict):
		return False, json.dumps(resp if resp is not None else {}), "json"
	if "error" in resp:
		return False, json.dumps(resp["error"]), "json"
	if call.get("resource"):
		return _resource_payload(resp.get("result"))
	return _tool_payload(resp.get("result"))


def _format_output_line(display_name: str, ok: bool, path: str, payload: str, preview_chars: int) -> dict:
	return {
		"name": display_name,
		"ok": ok,
		"file": path,
		"len": len(payload),
		"preview": _truncate_preview(payload, preview_chars),
	}


def _write_payload(out_dir: str, filename: str, payload: str) -> str:
	path = os.path.join(out_dir, os.path.basename(filename))
	fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
	try:
		os.write(fd, payload.encode("utf-8"))
	finally:
		os.close(fd)
	return path


def run_job(calls: list[dict], out_dir: str, preview_chars: int, cmd: list[str]) -> int:
	rpc = _StdioRpc(cmd)
	try:
		try:
			rpc.initialize()
		except (RuntimeError, TimeoutError, OSError) as exc:
			print(f"Error: {exc}", file=sys.stderr)
			return 2
		exit_code = 0
		for idx, call in enumerate(calls):
			display_name = call.get("name") or call.get("resource") or f"call-{idx}"
			try:
				ok, payload, ext = _run_call(rpc, call)
				filename = call.get("save_as") or f"{idx:02d}-{_sanitize_stem(display_name)}.{ext}"
				path = _write_payload(out_dir, filename, payload)
			except (RuntimeError, TimeoutError, OSError) as exc:
				ok = False
				payload = str(exc)
				path = _write_payload(out_dir, f"{idx:02d}-{_sanitize_stem(display_name)}.error.txt", payload)
			if not ok:
				exit_code = 1
			print(json.dumps(_format_output_line(display_name, ok, path, payload, preview_chars)), flush=True)
		return exit_code
	finally:
		rpc.close()


def main(argv: Optional[list[str]] = None) -> int:
	args = _build_arg_parser().parse_args(argv)
	try:
		calls = load_calls(args.calls)
	except (OSError, ValueError) as exc:
		print(f"Error: {exc}", file=sys.stderr)
		return 2
	out_dir = os.path.abspath(args.out_dir)
	try:
		os.makedirs(out_dir, mode=0o700, exist_ok=True)
	except OSError as exc:
		print(f"Error: cannot create out-dir {out_dir}: {exc}", file=sys.stderr)
		return 2
	return run_job(calls, out_dir, args.preview_chars, _server_command())


if __name__ == "__main__":
	raise SystemExit(main())
