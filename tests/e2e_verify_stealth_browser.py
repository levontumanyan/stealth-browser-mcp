import asyncio
import importlib.machinery
import importlib.util
import os
import re
from pathlib import Path

import pytest


def _load_module() -> object:
	script_path = Path(__file__).resolve().parent.parent / "bin" / "stealth-browser"
	loader = importlib.machinery.SourceFileLoader("stealth_browser_mod_e2e", str(script_path))
	spec = importlib.util.spec_from_loader(loader.name, loader)
	mod = importlib.util.module_from_spec(spec)
	loader.exec_module(mod)
	return mod


sb = _load_module()

pytestmark = pytest.mark.skipif(
	not os.environ.get("STEALTH_BROWSER_E2E"),
	reason="set STEALTH_BROWSER_E2E=1 to run against a live stealth-browser daemon",
)

_PAGE_HTML = (
	"<html><body>"
	'<button id="save">Save</button>'
	'<button id="cancel">Cancel</button>'
	'<input id="name" aria-label="Name" />'
	"</body></html>"
)


def _tab_id(result: str) -> str:
	match = re.search(r"tab_id=(t[0-9a-f]+)", result)
	if match is None:
		raise AssertionError(f"No tab_id in new_tab result: {result}")
	return match.group(1)


def test_snapshot_diff_live_insert_mutate_remove_and_fallback():
	async def run():
		sb.snapshot_cache_clear()
		opened = await sb.new_tab(url="about:blank")
		tab = _tab_id(opened)
		try:
			await sb.evaluate_js(
				f"document.body.innerHTML = {_PAGE_HTML!r}; 'ready'",
				tab=tab,
			)
			full = await sb.snapshot(tab=tab)
			assert "[e0] <button>" in full

			await sb.evaluate_js(
				"document.getElementById('name').value = 'Ada'; 'ok'",
				tab=tab,
			)
			mutated = await sb.snapshot(diff=True, tab=tab)
			assert "[~]" in mutated

			await sb.evaluate_js(
				"const b = document.createElement('button'); b.id = 'submit'; b.textContent = 'Submit'; "
				"document.body.appendChild(b); 'ok'",
				tab=tab,
			)
			inserted = await sb.snapshot(diff=True, tab=tab)
			assert "[+]" in inserted

			await sb.evaluate_js(
				"document.getElementById('cancel').remove(); 'ok'",
				tab=tab,
			)
			removed = await sb.snapshot(diff=True, tab=tab)
			assert "[-]" in removed

			unchanged = await sb.snapshot(diff=True, tab=tab)
			assert "no changes" in unchanged

			navigated = await sb.navigate(
				url="data:text/html,<html><body><button id='other'>Other</button></body></html>",
				tab=tab,
			)
			assert not navigated.startswith("Navigation error:")
			after_navigation = await sb.snapshot(diff=True, tab=tab)
			assert "diff fallback:" in after_navigation

			doc_id = await sb.evaluate_js(
				"window.__sbDocId == null ? null : String(window.__sbDocId)", tab=tab, main_world=True
			)
			if "Result: None" in doc_id or "Result: null" in doc_id:
				pytest.skip("window.__sbDocId is not present yet (#34 pending); reload fallback degrades to URL-only")
			await sb.evaluate_js("location.reload(); 'ok'", tab=tab)
			await sb.wait_for(selector="#other", tab=tab)
			after_reload = await sb.snapshot(diff=True, tab=tab)
			assert "diff fallback: document changed" in after_reload
		finally:
			await sb.close_tab(tab=tab)

	asyncio.run(run())
