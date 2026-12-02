import asyncio
import http.server
import importlib.machinery
import importlib.util
import re
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from patchright.async_api import async_playwright


SCRIPT_PATH = Path(__file__).resolve().parent.parent / "bin" / "stealth-browser"
_loader = importlib.machinery.SourceFileLoader("stealth_browser_stable_refs_mod", str(SCRIPT_PATH))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
sb = importlib.util.module_from_spec(_spec)
_loader.exec_module(sb)

MAIN_HTML = """<!doctype html>
<html><head><title>Stable refs</title></head><body>
<button id="alpha" onclick="this.setAttribute('data-clicked','yes')">Alpha</button>
<div id="insert"></div>
<input id="field" placeholder="Field input">
<button id="beta">Beta</button>
<select id="choice"><option value="one">One</option><option value="two">Two</option></select>
<div id="host"></div>
<iframe id="frame" src="/frame.html" title="Frame"></iframe>
<script>
	const shadowButton = document.createElement('button');
	shadowButton.id = 'shadow-btn';
	shadowButton.textContent = 'Shadow';
	shadowButton.setAttribute('onclick', "this.setAttribute('data-clicked','yes')");
	document.getElementById('host').attachShadow({ mode: 'open' }).appendChild(shadowButton);
</script>
</body></html>"""

FRAME_HTML = """<!doctype html>
<html><body>
<button id="frame-btn" onclick="this.setAttribute('data-clicked','yes')">In frame</button>
</body></html>"""

_REF_RE = re.compile(r"^\[(e\d+)\]", re.MULTILINE)


class _Handler(http.server.BaseHTTPRequestHandler):
	def do_GET(self):
		body = FRAME_HTML if self.path.startswith("/frame") else MAIN_HTML
		data = body.encode("utf-8")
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


def _ref_of(label: str, output: str) -> str:
	for line in output.splitlines():
		if label in line:
			match = _REF_RE.match(line)
			if match:
				return match.group(1)
	raise AssertionError(f"No snapshot ref for {label!r} in:\n{output}")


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


def test_stable_refs_survive_insertion_shadow_iframe_and_reload(base_url, monkeypatch):
	async def scenario(page):
		first = await sb.snapshot()
		refs = {label: _ref_of(label, first) for label in ("Alpha", "Beta", "Shadow", "In frame", "Field input")}
		refs["#choice"] = _ref_of("#choice", first)
		assert len(set(refs.values())) == 6
		assert "Error" not in first

		doc_id = await page.evaluate("() => window.__sbDocId")
		assert isinstance(doc_id, str) and doc_id
		assert await page.evaluate("() => window.__sbDocId", isolated_context=False) == doc_id
		counter = await page.evaluate("() => window.__sbNextRef")
		assert isinstance(counter, int) and counter >= 6
		assert await page.evaluate("() => window.__sbNextRef", isolated_context=False) == counter
		assert await page.evaluate("""() => ({
			alpha: document.getElementById('alpha').getAttribute('data-sb-ref'),
			shadow: document.getElementById('host').shadowRoot.getElementById('shadow-btn').getAttribute('data-sb-ref'),
			frame: document.getElementById('frame').contentDocument.getElementById('frame-btn').getAttribute('data-sb-ref'),
		})""") == {
			"alpha": refs["Alpha"],
			"shadow": refs["Shadow"],
			"frame": refs["In frame"],
		}

		await page.evaluate("""() => {
			const button = document.createElement('button');
			button.id = 'banner';
			button.textContent = 'Banner';
			document.getElementById('insert').prepend(button);
		}""")
		second = await sb.snapshot(diff=False)
		for label, ref in refs.items():
			assert _ref_of(label, second) == ref
		banner_ref = _ref_of("Banner", second)
		assert banner_ref not in refs.values()
		assert second.index('"Banner"') < second.index('"Beta"')
		counter = await page.evaluate("() => window.__sbNextRef")
		assert counter == 7
		assert await page.evaluate("() => window.__sbDocId") == doc_id

		narrow = await sb.snapshot(filter="Beta")
		assert _ref_of("Beta", narrow) == refs["Beta"]
		assert "Alpha" not in narrow
		assert await page.evaluate("() => window.__sbDocId") == doc_id

		assert "Error" not in await sb.click(ref=refs["Alpha"])
		assert await page.evaluate("() => document.getElementById('alpha').getAttribute('data-clicked')") == "yes"
		assert "Error" not in await sb.click(ref=refs["Shadow"])
		assert await page.evaluate("() => document.getElementById('host').shadowRoot.getElementById('shadow-btn').getAttribute('data-clicked')") == "yes"
		assert "Error" not in await sb.click(ref=refs["In frame"])
		assert await page.evaluate("() => document.getElementById('frame').contentDocument.getElementById('frame-btn').getAttribute('data-clicked')") == "yes"
		assert "Error" not in await sb.type(ref=refs["Field input"], text="hello")
		assert await page.evaluate("() => document.getElementById('field').value") == "hello"
		select_result = await sb.batch([{"action": "select", "ref": refs["#choice"], "value": "two"}])
		assert "Error" not in select_result
		assert await page.evaluate("() => document.getElementById('choice').value") == "two"

		await page.reload(wait_until="load")
		third = await sb.snapshot(diff=False)
		assert await page.evaluate("() => window.__sbDocId") != doc_id
		assert await page.evaluate("() => window.__sbDocId", isolated_context=False) != doc_id
		assert await page.evaluate("() => window.__sbNextRef") < counter
		assert "Banner" not in third
		assert await page.evaluate("() => document.getElementById('alpha').getAttribute('data-sb-ref')") == _ref_of("Alpha", third)

	_run_live(base_url, monkeypatch, scenario)
