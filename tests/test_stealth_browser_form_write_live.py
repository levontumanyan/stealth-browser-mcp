import asyncio
import http.server
import importlib.machinery
import importlib.util
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from patchright.async_api import async_playwright


SCRIPT_PATH = Path(__file__).resolve().parent.parent / "bin" / "stealth-browser"
_loader = importlib.machinery.SourceFileLoader("stealth_browser_form_write_mod", str(SCRIPT_PATH))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
sb = importlib.util.module_from_spec(_spec)
_loader.exec_module(sb)

MAIN_HTML = """<!doctype html>
<html><head><title>Form write</title></head><body>
<label><input id="terms" type="checkbox"> Terms</label>
<label><input id="promo" type="checkbox" checked> Promo</label>
<input id="r1" type="radio" name="size" value="s">
<input id="r2" type="radio" name="size" value="l">
<select id="state"><option value="">Pick</option><option value="ca">California</option><option value="ny">New York</option></select>
<div id="shadow-host"></div>
<div role="combobox" id="combo" aria-haspopup="listbox" aria-expanded="false" tabindex="0">Choose state</div>
<ul role="listbox" id="combo-list" hidden>
	<li role="option" data-value="ca">California</li>
	<li role="option" data-value="ny">New York</li>
	<li role="option" data-value="tx">Texas</li>
</ul>
<span id="change-log"></span>
<script>
	document.getElementById('terms').addEventListener('change', () => {
		document.getElementById('change-log').setAttribute('data-terms', 'yes');
	});
	const host = document.getElementById('shadow-host');
	const shadow = host.attachShadow({ mode: 'open' });
	const box = document.createElement('input');
	box.type = 'checkbox';
	box.id = 'shadow-box';
	box.addEventListener('change', () => box.setAttribute('data-changed', 'yes'));
	shadow.appendChild(box);
	const combo = document.getElementById('combo');
	const list = document.getElementById('combo-list');
	combo.addEventListener('click', () => {
		const open = combo.getAttribute('aria-expanded') === 'true';
		combo.setAttribute('aria-expanded', String(!open));
		list.hidden = open;
	});
	list.addEventListener('click', (ev) => {
		const opt = ev.target.closest('[role="option"]');
		if (!opt) return;
		combo.textContent = opt.textContent;
		combo.setAttribute('data-value', opt.dataset.value);
		combo.setAttribute('aria-expanded', 'false');
		list.hidden = true;
	});
	combo.addEventListener('keydown', (ev) => {
		if (ev.key !== 'Enter') return;
		for (const opt of list.querySelectorAll('[role="option"]')) {
			if (opt.getAttribute('aria-selected') === 'true') {
				combo.textContent = opt.textContent;
				combo.setAttribute('data-value', opt.dataset.value);
				combo.setAttribute('aria-expanded', 'false');
				list.hidden = true;
				return;
			}
		}
	});
</script>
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
		async with async_playwright() as playwright:
			browser = await playwright.chromium.launch(headless=True)
			try:
				page = await browser.new_page()
				await page.goto(f"{base_url}/", wait_until="load")
				monkeypatch.setattr(sb.session, "resolve_page", AsyncMock(return_value=page))
				monkeypatch.setattr(sb.session, "ensure_cdp_healthy", AsyncMock())
				monkeypatch.setattr(sb.session, "mark_cdp_ok", AsyncMock())
				monkeypatch.setattr(sb.session, "mark_cdp_error", AsyncMock())
				await scenario(page)
			finally:
				await browser.close()

	try:
		asyncio.run(main())
	except Exception as exc:
		if "Executable doesn't exist" in str(exc) or "browserType.launch" in str(exc):
			pytest.skip(f"chromium unavailable: {exc}")
		raise


def test_batch_set_checked_and_select_live(base_url, monkeypatch):
	async def scenario(page):
		out = await sb.batch(
			[
				{"action": "set_checked", "selector": "#terms", "state": True},
				{"action": "set_checked", "selector": "#promo", "state": False},
				{"action": "set_checked", "selector": 'input[name="size"] >> nth=1', "state": True},
			]
		)
		assert "Error" not in out, out
		assert await page.locator("#terms").is_checked() is True
		assert await page.locator("#promo").is_checked() is False
		assert await page.locator("#r2").is_checked() is True
		assert await page.locator("#change-log").get_attribute("data-terms") == "yes"

		out_shadow = await sb.batch([{"action": "set_checked", "selector": "#shadow-host input", "state": True}])
		assert "Error" not in out_shadow, out_shadow
		shadow_state = await page.evaluate("() => document.getElementById('shadow-host').shadowRoot.getElementById('shadow-box').checked")
		assert shadow_state is True
		assert await page.evaluate("() => document.getElementById('shadow-host').shadowRoot.getElementById('shadow-box').getAttribute('data-changed')") == "yes"

		out_select = await sb.batch([{"action": "select", "selector": "#state", "value": "ca"}])
		assert "Error" not in out_select, out_select
		assert await page.locator("#state").input_value() == "ca"

		out_alias = await sb.batch([{"action": "select_option", "selector": "#state", "value": "ny"}])
		assert "Error" not in out_alias, out_alias
		assert await page.locator("#state").input_value() == "ny"

		out_custom = await sb.batch([{"action": "select_option", "selector": "#combo", "value": "Texas"}])
		assert "Error" not in out_custom, out_custom
		assert await page.locator("#combo").get_attribute("data-value") == "tx"
		assert await page.locator("#combo").get_attribute("aria-expanded") == "false"

	_run_live(base_url, monkeypatch, scenario)
