import asyncio
import http.server
import importlib.machinery
import importlib.util
import threading
from pathlib import Path

import pytest
from patchright.async_api import async_playwright


REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "bin" / "stealth-browser"
CLI_PATH = REPO_ROOT / "bin" / "stealth_browser_cli.py"

_loader = importlib.machinery.SourceFileLoader("stealth_browser_sec_ux_mod", str(SCRIPT_PATH))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
sb = importlib.util.module_from_spec(_spec)
_loader.exec_module(sb)

_cli_loader = importlib.machinery.SourceFileLoader("stealth_browser_cli_sec_ux_mod", str(CLI_PATH))
_cli_spec = importlib.util.spec_from_loader(_cli_loader.name, _cli_loader)
sb_cli = importlib.util.module_from_spec(_cli_spec)
_cli_loader.exec_module(sb_cli)

MAIN_HTML = """<!doctype html>
<html><head><title>Security and UX</title></head><body>
<a id="skip-link" href="#main" style="display:none">Skip to content</a>
<a href="#" style="display:inline-block;width:20px;height:20px"></a>
<a href="/real-dest" style="display:inline-block;width:20px;height:20px"></a>
<a href="#home"><img src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==" alt="Home Logo"></a>
<a href="#settings"><svg width="16" height="16"><title>Settings</title><rect width="16" height="16"/></svg></a>
<main id="main">
	<input id="user" type="text" value="alice">
	<input id="pw1" type="password" value="SuperSecret123!">
	<input id="pw2" type="PASSWORD" value="UpperSecret">
	<input id="pw3" type="text" autocomplete="current-password" value="AutoSecret">
	<input id="pw4" type="password" value="">

	<input id="rad-for" type="radio" name="plan"><label for="rad-for">Pro Plan</label>
	<label><input id="cb-wrap" type="checkbox"> Agree Terms</label>
	<span id="lbl-mat">Activity</span>
	<input id="uf-tab-label-0-0-input" type="radio" name="tab" aria-labelledby="lbl-mat">

	<div style="position:relative; width:40px; height:40px;">
		<input id="cb-overlay" type="checkbox" style="position:absolute; inset:0;">
		<span class="rbc-checkbox-icon" style="position:absolute; inset:0; z-index:2;"></span>
	</div>
	<div>
		<input id="r-hidden" type="radio" name="hidden-grp" style="position:fixed; left:-9999px;">
		<label for="r-hidden">Hidden Radio</label>
	</div>

	<button id="btn-sub" onclick="this.setAttribute('data-clicked','sub')">Manage online experience</button>
	<button id="btn-exact" onclick="this.setAttribute('data-clicked','exact')">Manage</button>
</main>
</body></html>"""


class _Handler(http.server.BaseHTTPRequestHandler):
	def do_GET(self):
		data = MAIN_HTML.encode("utf-8")
		self.send_response(200)
		self.send_header("Content-Type", "text/html; charset=utf-8")
		self.send_header("Content-Length", str(len(data)))
		self.end_headers()
		self.wfile.write(data)

	def log_message(self, format, *args):
		pass


@pytest.fixture(scope="module")
def base_url():
	server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
	thread = threading.Thread(target=server.serve_forever, daemon=True)
	thread.start()
	yield f"http://127.0.0.1:{server.server_port}"
	server.shutdown()
	server.server_close()
	thread.join(timeout=5)


def _run_live(base_url: str, monkeypatch, scenario) -> None:
	async def main():
		async with async_playwright() as pw:
			try:
				browser = await pw.chromium.launch(headless=True)
			except Exception as exc:
				pytest.skip(f"Chromium unavailable: {exc}")
			context = await browser.new_context()
			page = await context.new_page()
			await page.goto(f"{base_url}/", wait_until="load")

			async def fake_resolve_page(tab=-1, ctx=None):
				return page

			monkeypatch.setattr(sb, "_resolve_page", fake_resolve_page)
			monkeypatch.setattr(sb.session, "get_tab_id", lambda p: "t0")
			monkeypatch.setattr(sb, "snapshot_tab_id", lambda p: "t0")
			sb.snapshot_cache_clear()
			try:
				await scenario(page)
			finally:
				sb.snapshot_cache_clear()
				await context.close()
				await browser.close()

	asyncio.run(main())


def test_proxy_wait_for_human_omitted_timeout_defaults_to_150():
	proxy = sb_cli._StdioUdsProxy("/tmp/nonexistent.sock", request_timeout=100.0)
	assert proxy._timeout_for_request(
		"tools/call",
		{"method": "tools/call", "params": {"name": "wait_for_human", "arguments": {}}},
	) == 180.0
	assert proxy._timeout_for_request(
		"tools/call",
		{"method": "tools/call", "params": {"name": "wait_for_human", "arguments": {"timeout_s": "bad"}}},
	) == 180.0


def test_password_redaction_and_ergonomics_live(base_url, monkeypatch):
	async def scenario(page):
		snap = await sb.snapshot(diff=False)
		assert "SuperSecret123!" not in snap
		assert "UpperSecret" not in snap
		assert "AutoSecret" not in snap
		assert 'val="alice"' in snap
		for pw_id in ("#pw1", "#pw2", "#pw3"):
			pw_line = next(line for line in snap.splitlines() if pw_id in line)
			assert 'val="[redacted]"' in pw_line
		pw4_line = next(line for line in snap.splitlines() if "#pw4" in line)
		assert "val=" not in pw4_line

		extracted = await sb.extract(
			container_selector="main",
			fields={
				"user": {"selector": "#user", "mode": "attr", "attr": "VALUE"},
				"pw1": {"selector": "#pw1", "mode": "attr", "attr": "VALUE"},
				"pw2": {"selector": "#pw2", "mode": "attr", "attr": "VALUE"},
				"pw3": {"selector": "#pw3", "mode": "attr", "attr": "VALUE"},
				"pw4": {"selector": "#pw4", "mode": "attr", "attr": "VALUE"},
				"pw_html": {"selector": "#pw1", "mode": "html"},
				"main_inner": {"mode": "inner_html"},
			},
		)
		assert "SuperSecret123!" not in extracted
		assert "UpperSecret" not in extracted
		assert "AutoSecret" not in extracted
		assert "alice" in extracted
		assert "[redacted]" in extracted

		assert '"Pro Plan"' in snap
		assert '"Agree Terms"' in snap
		assert '"Activity"' in snap

		assert '"Home Logo"' in snap
		assert '"Settings"' in snap
		assert await page.evaluate("() => document.querySelector('a[href=\"#\"]').getAttribute('data-sb-ref')") is None
		real_dest_ref = await page.evaluate("() => document.querySelector('a[href=\"/real-dest\"]').getAttribute('data-sb-ref')")
		assert real_dest_ref and f"[{real_dest_ref}]" in snap
		for line in snap.splitlines():
			if line.strip().endswith("<a>"):
				assert line.strip().startswith(f"[{real_dest_ref}]")

		wait_vis = await sb.wait_for(selector="a", state="visible", timeout_ms=1000)
		assert "Wait condition met" in wait_vis
		wait_att = await sb.wait_for(selector="#skip-link", state="attached", timeout_ms=1000)
		assert "Wait condition met" in wait_att
		batch_wait = await sb.batch([{"action": "wait_for", "selector": "a", "state": "visible", "timeout_ms": 1000}])
		assert "[0] wait_for 'a' (visible): OK" in batch_wait

		res_overlay = await sb.batch([{"action": "set_checked", "selector": "#cb-overlay", "state": True, "timeout_ms": 1500}])
		assert "[0] set_checked '#cb-overlay' -> True: OK" in res_overlay
		assert await page.evaluate("() => document.getElementById('cb-overlay').checked") is True

		res_hidden = await sb.batch([{"action": "set_checked", "selector": "#r-hidden", "state": True, "timeout_ms": 1500}])
		assert "[0] set_checked '#r-hidden' -> True: OK" in res_hidden
		assert await page.evaluate("() => document.getElementById('r-hidden').checked") is True

		await page.evaluate("() => { document.getElementById('r-hidden').checked = false; }")
		res_click_hidden = await sb.click(selector="#r-hidden", timeout_ms=1500)
		assert "Clicked element matching '#r-hidden'" in res_click_hidden
		assert "overlay interception" not in res_click_hidden
		assert "label/js-click fallback" in res_click_hidden
		assert await page.evaluate("() => document.getElementById('r-hidden').checked") is True

		res_exact = await sb.click(text="Manage")
		assert "Clicked element matching text 'Manage'" in res_exact
		assert await page.evaluate("() => document.getElementById('btn-exact').getAttribute('data-clicked')") == "exact"
		assert await page.evaluate("() => document.getElementById('btn-sub').getAttribute('data-clicked')") is None

		res_sub = await sb.click(text="online experience")
		assert "Clicked element matching text 'online experience'" in res_sub
		assert await page.evaluate("() => document.getElementById('btn-sub').getAttribute('data-clicked')") == "sub"

	_run_live(base_url, monkeypatch, scenario)
