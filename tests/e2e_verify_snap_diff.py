#!/usr/bin/env python3
"""Live E2E verification for snap_diff on click/type/batch.

Runs against a local fixture page in an isolated CDP port/profile so the shared
daemon is untouched. Requires #33's delta helper wired into the seam in
bin/stealth_browser.py; the current branch's stub fails every delta assertion.
"""

import argparse
import asyncio
import datetime
import importlib.machinery
import importlib.util
import json
import http.server
import os
import shutil
import socket
import socketserver
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_SCRIPT = REPO_ROOT / "bin" / "stealth-browser"

PAGE = """<!doctype html>
<html><head><title>snap_diff E2E</title></head><body>
<button id="open-modal">Open modal</button>
<button id="toggle" aria-pressed="false">Off</button>
<button id="noop">Noop</button>
<form id="form">
	<input id="email" name="email">
	<button id="submit" type="submit">Submit</button>
</form>
<div id="modal" hidden><button id="modal-close">Close</button></div>
<button id="validation" hidden>Invalid email</button>
<script>
const byId = (id) => document.getElementById(id);
byId('open-modal').addEventListener('click', () => { byId('modal').hidden = false; });
byId('modal-close').addEventListener('click', () => { byId('modal').hidden = true; });
byId('toggle').addEventListener('click', (ev) => {
	const on = ev.currentTarget.getAttribute('aria-pressed') !== 'true';
	ev.currentTarget.setAttribute('aria-pressed', String(on));
	ev.currentTarget.textContent = on ? 'On' : 'Off';
});
byId('form').addEventListener('submit', (ev) => {
	ev.preventDefault();
	byId('validation').hidden = false;
});
</script>
</body></html>"""


class _PageHandler(http.server.BaseHTTPRequestHandler):
	def log_message(self, format: str, *args: Any) -> None:
		pass

	def do_GET(self) -> None:
		body = PAGE.encode("utf-8")
		self.send_response(200)
		self.send_header("Content-Type", "text/html; charset=utf-8")
		self.send_header("Content-Length", str(len(body)))
		self.end_headers()
		self.wfile.write(body)


def _pick_free_port() -> int:
	with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
		sock.bind(("127.0.0.1", 0))
		return int(sock.getsockname()[1])


def _load_server_module(cdp_port: int, profile_dir: str, headless: bool):
	os.environ["STEALTH_BROWSER_CDP_PORT"] = str(cdp_port)
	os.environ["STEALTH_BROWSER_PROFILE_DIR"] = profile_dir
	os.environ["STEALTH_BROWSER_HEADLESS"] = "true" if headless else "false"
	os.environ["STEALTH_BROWSER_IDLE_TIMEOUT"] = "60"
	loader = importlib.machinery.SourceFileLoader("stealth_browser_e2e_snap_diff", str(SERVER_SCRIPT))
	spec = importlib.util.spec_from_loader(loader.name, loader)
	mod = importlib.util.module_from_spec(spec)
	sys.modules[loader.name] = mod
	loader.exec_module(mod)
	return mod


def _evaluate(name: str, output: str, required: tuple[str, ...], forbidden: tuple[str, ...] = ()) -> dict[str, Any]:
	missing = [needle for needle in required if needle not in output]
	present = [needle for needle in forbidden if needle in output]
	return {
		"name": name,
		"status": "PASS" if not missing and not present else "FAIL",
		"missing": missing,
		"forbidden": present,
		"output": output[:1200],
	}


async def run_verification(headless: bool = True) -> dict[str, Any]:
	srv = socketserver.TCPServer(("127.0.0.1", 0), _PageHandler)
	server_thread = __import__("threading").Thread(target=srv.serve_forever, daemon=True)
	server_thread.start()
	profile_dir = tempfile.mkdtemp(prefix="sb-snap-diff-e2e-")
	url = f"http://127.0.0.1:{srv.server_address[1]}/"
	sb = _load_server_module(_pick_free_port(), profile_dir, headless)
	checks: list[dict[str, Any]] = []
	try:
		await sb.navigate(url, block_media=False)

		base_snapshot = await sb.snapshot(max_elements=20)
		checks.append(_evaluate("seed_snapshot", base_snapshot, ("Snapshot ", "[e0]")))

		modal_out = await sb.click(selector="#open-modal", snap_diff=True)
		checks.append(_evaluate("modal_open_after_click", modal_out, ("[snap_diff]", "[+]", "Close")))

		validation_out = await sb.type(selector="#email", text="bad", press_enter=True, snap_diff=True)
		checks.append(_evaluate("validation_after_type", validation_out, ("[snap_diff]", "[+]", "Invalid email")))

		toggle_out = await sb.click(selector="#toggle", snap_diff=True)
		checks.append(_evaluate("state_toggle", toggle_out, ("[snap_diff]", "[~]", "On")))

		nochange_out = await sb.click(selector="#noop", snap_diff=True)
		checks.append({
			"name": "no_change",
			"status": "PASS" if ("[snap_diff]" in nochange_out and (
				"no changes" in nochange_out or sb._SNAP_DIFF_SKIP_NOTE in nochange_out
			)) else "FAIL",
			"output": nochange_out[:1200],
		})

		batch_out = await sb.batch([
			{"action": "click", "selector": "#modal-close"},
			{"action": "click", "selector": "#toggle"},
		], snap_diff=True)
		checks.append(_evaluate("batch_single_delta", batch_out, ("[snap_diff]",), ("[snap_diff]\n[snap_diff]",)))

		await sb.navigate(url, block_media=False, new_tab=True)
		nocache_out = await sb.click(selector="#open-modal", snap_diff=True)
		checks.append({
			"name": "first_call_no_cache",
			"status": "PASS" if (
				sb._SNAP_DIFF_SKIP_NOTE in nocache_out or "no prior" in nocache_out.lower() or "no cached" in nocache_out.lower()
			) and "Snapshot " not in nocache_out else "FAIL",
			"output": nocache_out[:1200],
		})

		return {
			"timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
			"overall_status": "PASS" if all(c["status"] == "PASS" for c in checks) else "FAIL",
			"checks": checks,
		}
	finally:
		try:
			await sb.close_browser(force_kill=True)
		except Exception:
			pass
		srv.shutdown()
		srv.server_close()
		shutil.rmtree(profile_dir, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("--headless", action="store_true", default=True, help="Run the isolated browser headless (default)")
	parser.add_argument("--headed", dest="headless", action="store_false", help="Run the isolated browser headed")
	return parser


def main(argv: list[str] | None = None) -> int:
	args = build_parser().parse_args(argv)
	report = asyncio.run(run_verification(headless=args.headless))
	print(json.dumps(report, indent=2))
	return 0 if report["overall_status"] == "PASS" else 1


if __name__ == "__main__":
	raise SystemExit(main())
