import asyncio
import importlib.machinery
import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock

import pytest


def _load_module(name: str, script: str):
	script_path = Path(__file__).resolve().parent.parent / "bin" / script
	loader = importlib.machinery.SourceFileLoader(name, str(script_path))
	spec = importlib.util.spec_from_loader(loader.name, loader)
	mod = importlib.util.module_from_spec(spec)
	loader.exec_module(mod)
	return mod


sb = _load_module("stealth_browser_mod_diff", "stealth-browser")
sba = _load_module("stealth_browser_audit_diff", "stealth-browser-audit")


def _item(ref: str, tag: str = "button", text: str = "", attrs: str = "", href: str = "") -> dict:
	return {
		"ref": ref,
		"index": int(ref[1:]),
		"tag": tag,
		"selector": f"#{ref}",
		"text": text,
		"href": href,
		"attrs": attrs,
	}


class FakePage:
	def __init__(self, url: str = "https://example.test/app", items: list[dict] | None = None, doc_id: str | None = "doc-1"):
		self.url = url
		self.items = items or []
		self.doc_id = doc_id
		self.listeners: list[tuple[str, object]] = []
		self.evaluate = AsyncMock(side_effect=self._evaluate)

	def on(self, event: str, callback) -> None:
		self.listeners.append((event, callback))

	async def is_closed(self) -> bool:
		return False

	async def _evaluate(self, script, arg=None, **kwargs):
		if script == sb._SNAPSHOT_JS:
			return {"totalMatched": len(self.items), "items": self.items}
		if script == sb._SNAPSHOT_DOC_ID_JS:
			return self.doc_id
		return None


@pytest.fixture(autouse=True)
def clean_snapshot_cache():
	sb.snapshot_cache_clear()
	yield
	sb.snapshot_cache_clear()


@pytest.fixture
def use_page(monkeypatch):
	def _install(page: FakePage) -> FakePage:
		monkeypatch.setattr(sb.session, "resolve_page", AsyncMock(return_value=page))
		return page
	return _install


def test_delta_reports_added_changed_and_removed(use_page):
	page = use_page(FakePage(items=[_item("e0", text="Save"), _item("e1", tag="a", text="Docs", href="/docs")]))
	first = asyncio.run(sb.snapshot())
	assert first.startswith("Snapshot ")

	page.items = [_item("e0", text="Saved"), _item("e2", tag="input", text="Name", attrs='type="text"')]
	out = asyncio.run(sb.snapshot(diff=True))

	assert out.startswith("Snapshot diff ")
	assert "vs baseline " in out and "tab " in out
	assert "[~] [e0] <button> #e0 \"Saved\"" in out
	assert "[+] [e2] <input> #e2 \"Name\"" in out
	assert "[-] e1" in out
	assert "no changes" not in out


def test_no_changes_is_one_delta_line_with_context_trailer(use_page):
	page = use_page(FakePage(items=[_item("e0", text="Save"), _item("e1", text="Cancel")]))
	asyncio.run(sb.snapshot())
	out = asyncio.run(sb.snapshot(diff=True))
	lines = out.splitlines()
	assert lines[0].startswith("Snapshot diff ")
	assert "no changes (2 elements unchanged)" in lines[0]
	assert lines[-1].startswith("[context: ")
	assert "diff=False for full snapshot" in lines[-1]


def test_default_snapshot_returns_delta_on_cached_repeat_and_false_forces_full(use_page):
	page = use_page(FakePage(items=[_item("e0", text="Save")]))
	first = asyncio.run(sb.snapshot())
	assert "diff fallback: no prior snapshot" in first
	assert "[context: no baseline yet, 1 snapshots this session]" in first
	assert "diff=False for full snapshot" not in first

	page.items = [_item("e0", text="Saved")]
	repeat = asyncio.run(sb.snapshot())
	assert repeat.startswith("Snapshot diff ")
	assert "[~] [e0]" in repeat
	assert "[context: baseline 0s old, 2 snapshots this session | diff=False for full snapshot]" in repeat

	full = asyncio.run(sb.snapshot(diff=False))
	assert full.startswith("Snapshot ")
	assert "diff fallback" not in full and "Snapshot diff" not in full
	assert "[context: baseline 0s old, 3 snapshots this session]" in full


def test_first_diff_falls_back_to_full_snapshot(use_page):
	page = use_page(FakePage(items=[_item("e0", text="Save")]))
	out = asyncio.run(sb.snapshot(diff=True))
	assert "diff fallback: no prior snapshot" in out
	assert "[e0] <button>" in out
	assert sb.snapshot_cache_get(sb.snapshot_cache_key("default", sb.snapshot_tab_id(page))) is not None


def test_url_change_falls_back(use_page):
	page = use_page(FakePage(items=[_item("e0", text="Save")]))
	asyncio.run(sb.snapshot(diff=True))
	page.url = "https://example.test/other"
	page.items = [_item("e0", text="Save")]
	out = asyncio.run(sb.snapshot(diff=True))
	assert "diff fallback: url changed" in out


def test_document_nonce_change_falls_back(use_page):
	page = use_page(FakePage(items=[_item("e0", text="Save")]))
	asyncio.run(sb.snapshot(diff=True))
	page.doc_id = "doc-2"
	out = asyncio.run(sb.snapshot(diff=True))
	assert "diff fallback: document changed" in out


def test_scope_change_falls_back(use_page):
	page = use_page(FakePage(items=[_item("e0", text="Save")]))
	asyncio.run(sb.snapshot())
	out = asyncio.run(sb.snapshot(diff=True, selector="#panel"))
	assert "diff fallback: scope changed" in out
	assert sb.snapshot_cache_get(sb.snapshot_cache_key("default", sb.snapshot_tab_id(page))).scope == sb.snapshot_scope(
		"#panel", "", False, True, True, False, 80
	)


def test_large_delta_falls_back(use_page):
	page = use_page(FakePage(items=[_item(f"e{i}", text=f"Item {i}") for i in range(8)]))
	asyncio.run(sb.snapshot())
	page.items = [_item(f"e{i + 100}", text=f"New {i}") for i in range(8)]
	out = asyncio.run(sb.snapshot(diff=True))
	assert "diff fallback: delta too large" in out


def test_cache_is_per_client_and_tab_and_evicted():
	page_a = FakePage(items=[_item("e0", text="A")])
	page_b = FakePage(items=[_item("e0", text="B")])
	asyncio.run(sb.capture_snapshot_diff(page_a, client_key="client:a", tab_id="t1"))
	asyncio.run(sb.capture_snapshot_diff(page_b, client_key="client:b", tab_id="t1"))
	assert sb.snapshot_cache_get(("client:a", "t1")).entries["e0"].text == "A"
	assert sb.snapshot_cache_get(("client:b", "t1")).entries["e0"].text == "B"

	assert sb.snapshot_cache_clear(client_key="client:a") == 1
	assert sb.snapshot_cache_get(("client:a", "t1")) is None
	assert sb.snapshot_cache_get(("client:b", "t1")) is not None

	sb.session.clear_client("client:b")
	assert sb.snapshot_cache_get(("client:b", "t1")) is None

	page_c = FakePage()
	tab_id = sb.snapshot_tab_id(page_c)
	asyncio.run(sb.capture_snapshot_diff(page_c, client_key="client:c", tab_id=tab_id))
	assert sb.snapshot_cache_get(("client:c", tab_id)) is not None
	sb.session._unregister_page(page_c)
	assert sb.snapshot_cache_get(("client:c", tab_id)) is None

	asyncio.run(sb.capture_snapshot_diff(page_c, client_key="client:c", tab_id="reset"))
	assert sb.snapshot_cache_get(("client:c", "reset")) is not None
	asyncio.run(sb.session.close())
	assert sb.snapshot_cache_get(("client:c", "reset")) is None


def test_consecutive_diffs_update_cache_without_double_counting(use_page):
	page = use_page(FakePage(items=[_item("e0", text="Save")]))
	asyncio.run(sb.snapshot())
	page.items = [_item("e0", text="Save"), _item("e1", text="Cancel")]
	first = asyncio.run(sb.snapshot(diff=True))
	assert "[+] [e1]" in first
	second = asyncio.run(sb.snapshot(diff=True))
	assert "no changes (2 elements unchanged)" in second
	assert "[+]" not in second


def test_capture_snapshot_diff_supports_action_note():
	page = FakePage(items=[_item("e0", text="Save")])
	out = asyncio.run(
		sb.capture_snapshot_diff(page, client_key="client:x", tab_id="t9", action_note="click(e0)")
	)
	assert out.startswith("click(e0) | Snapshot ")
	assert "diff fallback: no prior snapshot" in out


def test_compute_snapshot_delta_helpers():
	previous = sb.CachedSnapshot(
		url="https://example.test/app",
		doc_id="doc-1",
		scope=sb.snapshot_scope("body", "", False, True, True, False, 80),
		entries=sb.normalize_snapshot_entries([_item("e0", text="Save")]),
	)
	current = sb.CachedSnapshot(
		url="https://example.test/app",
		doc_id="doc-1",
		scope=previous.scope,
		entries=sb.normalize_snapshot_entries([_item("e0", text="Saved"), _item("e1", text="Cancel")]),
	)
	delta = sb.compute_snapshot_delta(previous, current)
	assert (delta.added, delta.changed, delta.removed, delta.unchanged) == (1, 1, 0, 0)
	assert sb.snapshot_diff_fallback_reason(previous, current, delta) is None
	assert sb.snapshot_scope("body", "", False, True, True, False, 80)[0] == "body"


def test_audit_tracks_snapshot_diff_usage_and_output_chars():
	plain = sba._extract_call_event("snapshot", {}, "Snapshot https://example.test (4ms, 1 items):\n[e0] <button>", False, 0.1)
	diff = sba._extract_call_event(
		"snapshot",
		{"diff": True},
		"Snapshot diff https://example.test (4ms, +1/~0/-0 of 1):\n[+] [e0] <button>",
		False,
		0.1,
	)
	fallback = sba._extract_call_event(
		"snapshot",
		{"diff": True},
		"Snapshot https://example.test (4ms, diff fallback: url changed, 1 items):\n[e0] <button>",
		False,
		0.1,
	)
	auto_delta = sba._extract_call_event(
		"snapshot",
		{},
		"Snapshot diff https://example.test (4ms, vs baseline 3s ago, tab t1, +1/~0/-0 of 1):\n[+] [e0] <button>",
		False,
		0.1,
	)
	assert "sd" not in plain
	assert diff["sd"] == 1 and "sdf" not in diff
	assert fallback["sd"] == 1 and fallback["sdf"] == 1
	assert auto_delta["sd"] == 1 and "sdf" not in auto_delta
