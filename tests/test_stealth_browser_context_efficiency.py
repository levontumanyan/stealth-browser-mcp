import asyncio
import importlib.machinery
import importlib.util
from collections import deque
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "bin" / "stealth-browser"


def _load_sb():
	loader = importlib.machinery.SourceFileLoader("stealth_browser_ctx_eff_mod", str(SCRIPT_PATH))
	spec = importlib.util.spec_from_loader(loader.name, loader)
	mod = importlib.util.module_from_spec(spec)
	loader.exec_module(mod)
	return mod


@pytest.fixture(scope="module")
def sb():
	return _load_sb()


class FakeLocator:
	def __init__(self, count: int = 1, text: str = ""):
		self._count = count
		self._text = text
		self.first = self
		self.scroll_into_view_if_needed = AsyncMock()
		self.wait_for = AsyncMock()

	async def count(self) -> int:
		return self._count

	async def inner_text(self) -> str:
		return self._text


class FakePage:
	def __init__(self, url: str = "https://example.com/page"):
		self.url = url
		self._closed = False
		self.main_frame = self
		self.frames = [self]
		self.evaluate = AsyncMock(return_value="")
		self.mouse = MagicMock()
		self.mouse.wheel = AsyncMock()
		self.keyboard = MagicMock()
		self.keyboard.press = AsyncMock()
		self.goto = AsyncMock(return_value=MagicMock(status=200))
		self.title = AsyncMock(return_value="Example Title")
		self._dialog_history = deque(maxlen=50)
		self._loc = FakeLocator()

	def is_closed(self) -> bool:
		return self._closed

	def on(self, event: str, cb) -> None:
		pass

	def locator(self, selector: str) -> FakeLocator:
		return self._loc


def test_hard_inline_max_length_clamp(sb):
	big = "a" * 50000
	assert len(sb._truncate_text(big, 0)) < sb._HARD_INLINE_MAX_CHARS + 100
	assert "[Truncated: 50000 total characters]" in sb._truncate_text(big, 0)
	assert len(sb._truncate_text(big, 200000)) < sb._HARD_INLINE_MAX_CHARS + 100
	assert sb._clamp_inline_max_length(0) == sb._HARD_INLINE_MAX_CHARS
	assert sb._clamp_inline_max_length(999999) == sb._HARD_INLINE_MAX_CHARS
	assert sb._clamp_inline_max_length(1000) == 1000


def test_get_content_save_path_and_hard_clamp(sb, monkeypatch, tmp_path):
	big_text = "x" * 40000
	page = FakePage()
	page.evaluate = AsyncMock(return_value=big_text)
	monkeypatch.setattr(sb.session, "resolve_page", AsyncMock(return_value=page))

	clamped = asyncio.run(sb.get_content(max_length=200000))
	assert f"[Showing chars 0-{sb._HARD_INLINE_MAX_CHARS} of 40000]:" in clamped

	clamped_zero = asyncio.run(sb.get_content(max_length=0))
	assert f"[Showing chars 0-{sb._HARD_INLINE_MAX_CHARS} of 40000]:" in clamped_zero

	dest = tmp_path / "out" / "page.txt"
	saved = asyncio.run(sb.get_content(save_path=str(dest)))
	assert "Saved content from 'body'" in saved
	assert "40000 chars" in saved
	assert dest.read_text(encoding="utf-8") == big_text


def test_evaluate_js_save_path(sb, monkeypatch, tmp_path):
	page = FakePage()
	page.evaluate = AsyncMock(return_value={"items": ["z" * 10000]})
	monkeypatch.setattr(sb.session, "resolve_page", AsyncMock(return_value=page))

	dest = tmp_path / "eval.json"
	saved = asyncio.run(sb.evaluate_js(expression="getBig()", save_path=str(dest)))
	assert "Saved evaluate_js result" in saved
	assert dest.read_text(encoding="utf-8") == '{"items":["' + ("z" * 10000) + '"]}'


def test_js_templates_include_context_efficiency_improvements(sb):
	assert '[role="contentinfo"]' in sb._GET_CONTENT_CLEAN_JS
	assert "template, datalist" in sb._GET_CONTENT_CLEAN_JS
	assert "isVisuallyHidden" in sb._GET_CONTENT_CLEAN_JS
	assert "tag === 'SELECT'" in sb._GET_CONTENT_CLEAN_JS
	assert "tag === 'TR'" in sb._GET_CONTENT_CLEAN_JS

	assert "dialog[open]" in sb._SNAPSHOT_JS
	assert "tag === 'select'" in sb._SNAPSHOT_JS
	assert "roleRaw === 'button'" in sb._SNAPSHOT_JS

	assert "spec.attr === 'options'" in sb._EXTRACT_JS
	assert "return { total_matched: total, cols, rows };" in sb._EXTRACT_JS


def test_scroll_telemetry_and_directions(sb, monkeypatch):
	page = FakePage()
	page.evaluate = AsyncMock(return_value={"y": 600, "maxY": 3200})
	monkeypatch.setattr(sb.session, "resolve_page", AsyncMock(return_value=page))

	out_down = asyncio.run(sb.scroll(direction="down", amount=600))
	assert out_down == "Scrolled down by 600px (y=600/3200, 19%)"
	page.mouse.wheel.assert_awaited_once_with(0, 600)

	page.evaluate = AsyncMock(side_effect=[None, {"y": 0, "maxY": 3200}])
	out_top = asyncio.run(sb.scroll(direction="top"))
	assert out_top == "Scrolled to top (y=0/3200, 0%)"

	page.evaluate = AsyncMock(side_effect=[None, {"y": 3200, "maxY": 3200}])
	out_bottom = asyncio.run(sb.scroll(direction="bottom"))
	assert out_bottom == "Scrolled to bottom (y=3200/3200, 100%)"

	page.evaluate = AsyncMock(return_value={"y": 1200, "maxY": 3200})
	out_sel = asyncio.run(sb.scroll(selector="#pricing"))
	assert out_sel == "Scrolled '#pricing' into view (y=1200/3200, 38%)"


def test_batch_extended_steps(sb, monkeypatch):
	page = FakePage(url="https://example.com/start")
	monkeypatch.setattr(sb.session, "resolve_page", AsyncMock(return_value=page))
	monkeypatch.setattr(sb, "wait_for", AsyncMock(return_value="Matched text='Ready' (12ms)"))
	monkeypatch.setattr(sb, "scroll", AsyncMock(return_value="Scrolled to bottom (y=1000/1000, 100%)"))
	monkeypatch.setattr(sb, "navigate", AsyncMock(return_value="Navigated tab [0] to 'https://example.com/next' [HTTP 200]"))
	monkeypatch.setattr(sb, "get_content", AsyncMock(return_value="Hello world"))
	monkeypatch.setattr(sb, "extract", AsyncMock(return_value='Extracted 1/1 row(s) from \'.card\':\n{"cols":["t"],"rows":[["ok"]]}'))

	out = asyncio.run(sb.batch([
		{"action": "navigate", "url": "https://example.com/next"},
		{"action": "wait_for", "text": "Ready", "url_contains": "/next"},
		{"action": "scroll", "direction": "bottom"},
		{"action": "get_content", "selector": "main"},
		{"action": "extract", "container_selector": ".card", "fields": {"t": "text"}},
	], snap_diff=False))
	assert "[0] navigate: Navigated tab [0]" in out
	assert "[1] wait_for: Matched text='Ready'" in out
	assert "[2] scroll: Scrolled to bottom" in out
	assert "[3] get_content: Hello world" in out
	assert '[4] extract: Extracted 1/1 row(s)' in out


def test_navigate_and_new_tab_with_snapshot(sb, monkeypatch):
	page = FakePage(url="https://example.com/home")
	monkeypatch.setattr(sb.session, "get_context", AsyncMock(return_value=MagicMock()))
	monkeypatch.setattr(sb.session, "resolve_page", AsyncMock(return_value=page))
	monkeypatch.setattr(sb.session, "get_pages", AsyncMock(return_value=[page]))
	monkeypatch.setattr(sb.session, "new_background_page", AsyncMock(return_value=page))
	monkeypatch.setattr(sb.session, "get_active_page_for", MagicMock(return_value=page))
	monkeypatch.setattr(sb.session, "get_tab_id", MagicMock(return_value="t1"))
	monkeypatch.setattr(sb, "_cdp_target_id", AsyncMock(return_value="t1"))
	monkeypatch.setattr(sb.network_blocker, "ensure_page", AsyncMock())
	monkeypatch.setattr(sb, "snapshot", AsyncMock(return_value='[e0] <button> "Go"'))

	nav_out = asyncio.run(sb.navigate(url="https://example.com/home", snapshot=True))
	assert "Navigated tab [0] to 'https://example.com/home'" in nav_out
	assert '[e0] <button> "Go"' in nav_out

	tab_out = asyncio.run(sb.new_tab(url="https://example.com/home", snapshot=True))
	assert "(tab_id=t1)" in tab_out
	assert '[e0] <button> "Go"' in tab_out
