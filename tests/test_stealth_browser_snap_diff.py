import asyncio
import importlib.machinery
import importlib.util
import inspect
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest


def _load_module(name: str, script: str):
	path = Path(__file__).resolve().parent.parent / "bin" / script
	loader = importlib.machinery.SourceFileLoader(name, str(path))
	spec = importlib.util.spec_from_loader(loader.name, loader)
	mod = importlib.util.module_from_spec(spec)
	loader.exec_module(mod)
	return mod


sb = _load_module("stealth_browser_snap_diff_mod", "stealth-browser")
sba = _load_module("stealth_browser_audit_snap_diff_mod", "stealth-browser-audit")


class FakeLocator:
	def __init__(self):
		self.click = AsyncMock()
		self.fill = AsyncMock()
		self.type = AsyncMock()
		self.press = AsyncMock()
		self.evaluate = AsyncMock(return_value=True)

	@property
	def first(self):
		return self

	async def count(self) -> int:
		return 1

	async def is_visible(self) -> bool:
		return True


class FakePage:
	def __init__(self, url: str = "https://example.test/app", items: list[dict] | None = None, doc_id: str | None = "doc-1"):
		self.url = url
		self.items = items or []
		self.doc_id = doc_id
		self.listeners: list[tuple[str, object]] = []
		self.evaluate = AsyncMock(side_effect=self._evaluate)
		self._locators: dict[str, FakeLocator] = {}
		self.keyboard = MagicMock()
		self.keyboard.press = AsyncMock()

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

	def locator(self, selector: str) -> FakeLocator:
		if selector not in self._locators:
			self._locators[selector] = FakeLocator()
		return self._locators[selector]

	async def title(self) -> str:
		return "Example"


def _item(ref: str, tag: str = "button", text: str = "") -> dict:
	return {
		"ref": ref,
		"index": int(ref[1:]),
		"tag": tag,
		"selector": f"#{ref}",
		"text": text,
		"href": "",
		"attrs": "",
	}


@pytest.fixture(autouse=True)
def clean_snapshot_cache():
	sb.snapshot_cache_clear()
	yield
	sb.snapshot_cache_clear()


@pytest.fixture
def patch_page(monkeypatch):
	def _install(page: FakePage):
		monkeypatch.setattr(sb.session, "resolve_page", AsyncMock(return_value=page))
		return page
	return _install


def test_signatures_default_on_and_cheatsheet_documents_snap_diff():
	for tool in (sb.click, sb.type, sb.batch):
		param = inspect.signature(tool).parameters["snap_diff"]
		assert param.default is True
	assert inspect.signature(sb.snapshot).parameters["diff"].default is True
	assert "diff=True" in sb.STEALTH_BROWSER_CHEATSHEET and "diff=False" in sb.STEALTH_BROWSER_CHEATSHEET
	assert "snap_diff" in Path("skills/stealth-browser-usage/SKILL.md").read_text(encoding="utf-8")


def test_click_with_snap_diff_false_is_byte_identical(patch_page, monkeypatch):
	page = patch_page(FakePage())
	helper = AsyncMock(side_effect=AssertionError("helper must not run"))
	monkeypatch.setattr(sb, "_snapshot_delta_for_action", helper)

	out = asyncio.run(sb.click(selector="#save", snap_diff=False))

	assert out == "Clicked element matching '#save' on https://example.test/app"
	helper.assert_not_awaited()


def test_click_default_snap_diff_appends_delta_without_explicit_flag(patch_page, monkeypatch):
	patch_page(FakePage())
	helper = AsyncMock(return_value="[+] e3 <button> \"Save\"")
	monkeypatch.setattr(sb, "_snapshot_delta_for_action", helper)

	out = asyncio.run(sb.click(selector="#save"))

	assert out == (
		"Clicked element matching '#save' on https://example.test/app"
		"\n[snap_diff]\n[+] e3 <button> \"Save\""
	)
	assert helper.await_count == 1


def test_click_default_snap_diff_with_no_baseline_still_skips_with_note(patch_page):
	patch_page(FakePage())
	out = asyncio.run(sb.click(selector="#save"))
	assert out == (
		"Clicked element matching '#save' on https://example.test/app"
		"\n[snap_diff: skipped (no cached snapshot in this session)]"
	)


def test_click_appends_one_delta_and_passes_client_key_and_tab(patch_page, monkeypatch):
	page = patch_page(FakePage())
	calls = []

	async def fake_delta(_page, *, client_key, tab, skip_reason_out=None):
		calls.append((client_key, tab))
		return "[+] e3 <button> \"Save\""

	monkeypatch.setattr(sb, "_snapshot_delta_for_action", fake_delta)

	out = asyncio.run(sb.click(selector="#save", tab=2, snap_diff=True))

	assert out == (
		"Clicked element matching '#save' on https://example.test/app"
		"\n[snap_diff]\n[+] e3 <button> \"Save\""
	)
	assert calls == [("default", 2)]
	assert out.count("[snap_diff]") == 1


def test_click_skip_note_names_cache_miss(patch_page, monkeypatch):
	patch_page(FakePage())

	async def fake_delta(_page, *, client_key, tab, skip_reason_out=None):
		if skip_reason_out is not None:
			skip_reason_out.append("no prior snapshot")
		return None

	monkeypatch.setattr(sb, "_snapshot_delta_for_action", fake_delta)

	out = asyncio.run(sb.click(selector="#save", snap_diff=True))

	assert out.endswith("\n[snap_diff: skipped (no cached snapshot in this session)]")
	assert "unstable" not in out and "rewrite" not in out
	assert "[e0]" not in out
	assert "Snapshot " not in out


@pytest.mark.parametrize("reason,note", [
	("no prior snapshot", "[snap_diff: skipped (no cached snapshot in this session)]"),
	("document changed", "[snap_diff: skipped (unstable page / document rewrite)]"),
	("delta too large", "[snap_diff: skipped (unstable page / large rewrite)]"),
	("url changed", "[snap_diff: skipped (url changed)]"),
	("scope changed", "[snap_diff: skipped (scope changed)]"),
])
def test_skip_note_matches_reason_without_cross_contamination(reason, note):
	compiled = sb._snap_diff_skip_note(reason)
	assert compiled == note
	assert ("cache" in compiled) == (reason == "no prior snapshot")
	assert ("unstable" in compiled or "rewrite" in compiled) == (reason in ("document changed", "delta too large"))


def test_type_appends_delta_once_with_and_without_enter(patch_page, monkeypatch):
	patch_page(FakePage())
	helper = AsyncMock(return_value="[~] e1 <input> \"name\"")
	monkeypatch.setattr(sb, "_snapshot_delta_for_action", helper)

	plain = asyncio.run(sb.type(selector="#email", text="a@b.test", snap_diff=True))
	with_enter = asyncio.run(sb.type(selector="#email", text="a@b.test", press_enter=True, snap_diff=True))

	assert plain == "Typed text into '#email'\n[snap_diff]\n[~] e1 <input> \"name\""
	assert with_enter == "Typed text into '#email' and pressed Enter\n[snap_diff]\n[~] e1 <input> \"name\""
	assert helper.await_count == 2


def test_batch_emits_one_combined_delta_after_final_step(patch_page, monkeypatch):
	patch_page(FakePage())
	helper = AsyncMock(return_value="[+] e4 <button> \"Done\"\n[~] e1 <input> \"email\"")
	monkeypatch.setattr(sb, "_snapshot_delta_for_action", helper)

	out = asyncio.run(sb.batch([
		{"action": "click", "selector": "#open"},
		{"action": "type", "selector": "#email", "text": "x@y.test"},
		{"action": "sleep", "ms": 1},
	], tab="tA", snap_diff=True))

	assert helper.await_count == 1
	assert out.count("[snap_diff]") == 1
	assert out.startswith("Batch completed (3 steps")
	assert "[2] sleep 1ms: OK\n[snap_diff]\n[+] e4" in out
	batch_kwargs = dict(helper.await_args.kwargs)
	batch_kwargs.pop("skip_reason_out", None)
	assert batch_kwargs == {"client_key": "default", "tab": "tA"}


def test_settle_runs_only_for_snap_diff(patch_page, monkeypatch):
	patch_page(FakePage())
	settle = AsyncMock()
	monkeypatch.setattr(sb, "_settle_for_snap_diff", settle)
	monkeypatch.setattr(sb, "_snapshot_delta_for_action", AsyncMock(return_value="no changes"))

	asyncio.run(sb.click(selector="#save", snap_diff=False))
	assert settle.await_count == 0

	asyncio.run(sb.click(selector="#save"))
	assert settle.await_count == 1


def test_audit_counts_only_snap_diff_calls_and_avg_output_chars():
	diff_body = "Clicked\n[snap_diff]\n[+] e3 <button>"
	plain_body = "Clicked"
	diff_ev = sba._extract_call_event("click", {"selector": "#a", "snap_diff": True}, diff_body, False, None)
	plain_ev = sba._extract_call_event("click", {"selector": "#a"}, plain_body, False, None)
	assert diff_ev.get("sd") == 1
	assert "sd" not in plain_ev

	collector = sba.AuditCollector(None, [], [], 20.0, 2, use_cache=False)
	state = sba._new_sess_state()
	collector._apply_call_event("opencode", "ses1", "title", diff_ev, state)
	collector._apply_call_event("opencode", "ses1", "title", plain_ev, state)
	collector._finalize_session("opencode", "ses1", "title", state, "")

	snap = collector.build_snapshot(None, "all")
	assert snap["summary"]["snap_diff_calls"] == 1
	assert snap["summary"]["snap_diff_total_output_chars"] == len(diff_body)
	assert snap["summary"]["snap_diff_avg_output_chars"] == float(len(diff_body))
	assert snap["tools"]["click"]["snap_diff_calls"] == 1
	assert snap["tools"]["click"]["snap_diff_avg_chars"] == float(len(diff_body))
	assert snap["sessions"][0]["snap_diff_calls"] == 1
	assert snap["sessions"][0]["snap_diff_chars"] == len(diff_body)


def test_audit_snap_diff_metrics_exclude_snapshot_diff_calls():
	snapshot_body = "Snapshot diff http://example.test (2ms, +1/~0/-0 of 3):\n[+] e3 <button>"
	snapshot_ev = sba._extract_call_event("snapshot", {"diff": True}, snapshot_body, False, None)
	click_ev = sba._extract_call_event("click", {"snap_diff": True}, "Clicked\n[snap_diff]\n[+] e3", False, None)
	assert snapshot_ev.get("sd") == 1
	assert click_ev.get("sd") == 1

	collector = sba.AuditCollector(None, [], [], 20.0, 2, use_cache=False)
	state = sba._new_sess_state()
	collector._apply_call_event("opencode", "ses2", "title", snapshot_ev, state)
	collector._apply_call_event("opencode", "ses2", "title", click_ev, state)
	collector._finalize_session("opencode", "ses2", "title", state, "")

	snap = collector.build_snapshot(None, "all")
	assert snap["summary"]["snap_diff_calls"] == 1
	assert snap["summary"]["snapshot_diff_calls"] == 1
	assert snap["tools"]["snapshot"]["snap_diff_calls"] == 0
	assert snap["tools"]["click"]["snap_diff_calls"] == 1


def test_capture_threads_skip_reason_to_action_delta():
	page = FakePage(items=[_item(f"e{i}", text=f"Item {i}") for i in range(8)])
	asyncio.run(sb.capture_snapshot_diff(page, client_key="client:z", tab_id="t1"))
	page.items = [_item(f"e{i + 100}", text=f"New {i}") for i in range(8)]

	reasons: list[str] = []
	out = asyncio.run(
		sb.capture_snapshot_diff(page, client_key="client:z", tab_id="t1", fallback_to_full=False, skip_reason_out=reasons)
	)
	assert out is None
	assert reasons == ["delta too large"]

	reasons.clear()
	out = asyncio.run(
		sb.capture_snapshot_diff(page, client_key="client:fresh", tab_id="t2", fallback_to_full=False, skip_reason_out=reasons)
	)
	assert out is None
	assert reasons == ["no prior snapshot"]


def test_click_skip_note_names_rewrite_with_cached_snapshot_present(patch_page):
	page = patch_page(FakePage(items=[_item(f"e{i}", text=f"Item {i}") for i in range(8)]))
	asyncio.run(sb.snapshot())
	assert sb.snapshot_cache_get(sb.snapshot_cache_key("default", sb.snapshot_tab_id(page))) is not None

	page.items = [_item(f"e{i + 100}", text=f"New {i}") for i in range(8)]
	out = asyncio.run(sb.click(selector="#expand-all", snap_diff=True))

	assert out.endswith("\n[snap_diff: skipped (unstable page / large rewrite)]")
	assert "no cached snapshot" not in out
	assert "no cached snapshot or unstable page" not in out


def test_type_skip_note_names_cache_miss_with_real_machinery(patch_page):
	page = patch_page(FakePage(items=[_item("e0", text="Save")]))
	out = asyncio.run(sb.type(selector="#email", text="a@b.test", snap_diff=True))

	assert out.endswith("\n[snap_diff: skipped (no cached snapshot in this session)]")
	assert "unstable" not in out and "rewrite" not in out


def test_snap_diff_replays_narrowed_baseline_scope(patch_page):
	page = patch_page(FakePage(items=[_item("e0", text="Save"), _item("e1", text="Cancel")]))
	asyncio.run(sb.snapshot(selector="main", filter="Save", viewport_only=True, max_elements=20))
	page.items = [_item("e0", text="Saved"), _item("e1", text="Cancel")]

	out = asyncio.run(sb.click(selector="#save", snap_diff=True))

	assert "\n[snap_diff]\n" in out
	assert "scope changed" not in out
	assert "Saved" in out


def test_snap_diff_skip_does_not_overwrite_cached_baseline():
	page = FakePage(items=[_item(f"e{i}", text=f"Item {i}") for i in range(8)])
	asyncio.run(sb.capture_snapshot_diff(page, client_key="client:preserve", tab_id="t1"))
	key = sb.snapshot_cache_key("client:preserve", "t1")
	baseline = sb.snapshot_cache_get(key)
	assert baseline is not None

	page.items = [_item(f"e{i + 100}", text=f"New {i}") for i in range(8)]
	reasons: list[str] = []
	out = asyncio.run(
		sb.capture_snapshot_diff(page, client_key="client:preserve", tab_id="t1", fallback_to_full=False, skip_reason_out=reasons)
	)
	assert out is None
	assert reasons == ["delta too large"]
	assert sb.snapshot_cache_get(key) is baseline


def test_snap_diff_fast_skips_before_settle_and_snapshot_js(patch_page, monkeypatch):
	page = patch_page(FakePage(url="https://example.test/a", items=[_item("e0", text="Go")]))
	settle = AsyncMock()
	monkeypatch.setattr(sb, "_settle_for_snap_diff", settle)

	out_miss = asyncio.run(sb.click(selector="#go", snap_diff=True))
	assert out_miss.endswith("\n[snap_diff: skipped (no cached snapshot in this session)]")
	assert settle.await_count == 0
	assert page.evaluate.await_count == 0

	asyncio.run(sb.snapshot())
	page.evaluate.reset_mock()
	page.url = "https://example.test/b"
	out_url = asyncio.run(sb.click(selector="#go", snap_diff=True))
	assert out_url.endswith("\n[snap_diff: skipped (url changed)]")
	assert settle.await_count == 0
	assert page.evaluate.await_count == 0


def test_snap_diff_settle_js_caps_raf_and_handles_hidden_tab():
	assert "document.hidden" in sb._SNAP_DIFF_SETTLE_JS
	assert "setTimeout(finish, 80)" in sb._SNAP_DIFF_SETTLE_JS
	assert "requestAnimationFrame" in sb._SNAP_DIFF_SETTLE_JS
