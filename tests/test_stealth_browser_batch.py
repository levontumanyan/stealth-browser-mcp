import json
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
BATCH_MODULE = ROOT / "bin" / "stealth_browser_batch.py"
CLI_MODULE = ROOT / "bin" / "stealth_browser_cli.py"


def _load(name: str, path: Path):
	loader = SourceFileLoader(name, str(path))
	spec = spec_from_loader(loader.name, loader)
	module = module_from_spec(spec)
	loader.exec_module(module)
	return module


batch = _load("stealth_browser_batch_test", BATCH_MODULE)


STUB_SERVER = r'''
import json, os, sys

pids_path = os.environ["STUB_PIDS"]
with open(pids_path, "a", encoding="utf-8") as f:
	f.write(str(os.getpid()) + "\n")

for line in sys.stdin:
	line = line.strip()
	if not line:
		continue
	req = json.loads(line)
	rid = req.get("id")
	method = req.get("method")
	if method == "initialize":
		resp = {
			"jsonrpc": "2.0",
			"id": rid,
			"result": {
				"protocolVersion": req["params"]["protocolVersion"],
				"capabilities": {"tools": {}, "resources": {}},
				"serverInfo": {"name": "stub", "version": "0"},
			},
		}
	elif method == "notifications/initialized":
		continue
	elif method == "tools/call":
		name = req["params"]["name"]
		if name == "echo":
			resp = {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "payload for echo: " + json.dumps(req["params"].get("arguments", {}), sort_keys=True)}]}}
		elif name == "structured":
			resp = {"jsonrpc": "2.0", "id": rid, "result": {"structuredContent": {"answer": 42}, "isError": False}}
		elif name == "fail_tool":
			resp = {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "boom"}], "isError": True}}
		else:
			resp = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "unknown tool"}}
	elif method == "resources/read":
		uri = req["params"]["uri"]
		if uri == "instructions://cheatsheet":
			resp = {"jsonrpc": "2.0", "id": rid, "result": {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": "cheatsheet body"}]}}
		else:
			resp = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "unknown resource"}}
	else:
		resp = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}}
	sys.stdout.write(json.dumps(resp) + "\n")
	sys.stdout.flush()
'''


def test_parse_args_defaults_and_types():
	parser = batch._build_arg_parser()
	args = parser.parse_args(["--calls", "c.json", "--out-dir", "out"])
	assert args.calls == "c.json"
	assert args.out_dir == "out"
	assert args.preview_chars == 600
	args2 = parser.parse_args(["--calls", "c.json", "--out-dir", "out", "--preview-chars", "25"])
	assert args2.preview_chars == 25


def test_help_exits_zero():
	for cmd in ([sys.executable, str(BATCH_MODULE), "--help"], [sys.executable, str(CLI_MODULE), "batch", "--help"]):
		result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
		assert result.returncode == 0, result.stderr
		assert "--calls" in result.stdout
		assert "--preview-chars" in result.stdout


def test_help_via_installed_console_script():
	result = subprocess.run(["uv", "run", "stealth-browser-batch", "--help"], capture_output=True, text=True, timeout=120, cwd=str(ROOT))
	assert result.returncode == 0, result.stderr
	assert result.stdout.startswith("usage: stealth-browser batch")


def test_job_end_to_end_over_stub_server(monkeypatch, tmp_path, capsys):
	stub = tmp_path / "stub_server.py"
	stub.write_text(STUB_SERVER, encoding="utf-8")
	monkeypatch.setenv("STUB_PIDS", str(tmp_path / "pids"))
	monkeypatch.setattr(batch, "_server_command", lambda: [sys.executable, str(stub)])
	calls = [
		{"name": "echo", "args": {"q": "x"}},
		{"resource": "instructions://cheatsheet", "save_as": "cheatsheet.txt"},
		{"name": "nope"},
	]
	calls_path = tmp_path / "calls.json"
	calls_path.write_text(json.dumps(calls), encoding="utf-8")
	out_dir = tmp_path / "out"
	rc = batch.main(["--calls", str(calls_path), "--out-dir", str(out_dir), "--preview-chars", "40"])
	assert rc == 1
	lines = [json.loads(l) for l in capsys.readouterr().out.strip().splitlines()]
	assert [l["name"] for l in lines] == ["echo", "instructions://cheatsheet", "nope"]
	assert [l["ok"] for l in lines] == [True, True, False]
	assert all(set(l) == {"name", "ok", "file", "len", "preview"} for l in lines)
	assert lines[0]["preview"] == "payload for echo: {\"q\": \"x\"}"[:40]
	payload = (out_dir / "00-echo.txt").read_text(encoding="utf-8")
	assert payload == "payload for echo: {\"q\": \"x\"}"
	assert lines[0]["len"] == len(payload)
	cheats = (out_dir / "cheatsheet.txt").read_text(encoding="utf-8")
	assert cheats == "cheatsheet body"
	assert lines[1]["file"] == str(out_dir / "cheatsheet.txt")
	err_payload = (out_dir / "02-nope.json").read_text(encoding="utf-8")
	assert "unknown tool" in err_payload
	assert lines[2]["file"] == str(out_dir / "02-nope.json")


def test_persistent_server_process_across_calls(monkeypatch, tmp_path, capsys):
	stub = tmp_path / "stub_server.py"
	stub.write_text(STUB_SERVER, encoding="utf-8")
	pids_path = tmp_path / "pids"
	monkeypatch.setenv("STUB_PIDS", str(pids_path))
	monkeypatch.setattr(batch, "_server_command", lambda: [sys.executable, str(stub)])
	calls = [
		{"name": "echo", "args": {"i": 1}},
		{"name": "echo", "args": {"i": 2}},
		{"name": "structured"},
		{"resource": "instructions://cheatsheet"},
	]
	calls_path = tmp_path / "calls.json"
	calls_path.write_text(json.dumps(calls), encoding="utf-8")
	out_dir = tmp_path / "out"
	rc = batch.main(["--calls", str(calls_path), "--out-dir", str(out_dir)])
	assert rc == 0
	capsys.readouterr()
	spawned = [p for p in pids_path.read_text().splitlines() if p.strip()]
	assert len(spawned) == 1, f"expected one persistent server process, got {spawned}"
	assert (out_dir / "02-structured.json").read_text(encoding="utf-8") == '{"answer": 42}'


def test_save_as_and_error_payload_written(monkeypatch, tmp_path, capsys):
	stub = tmp_path / "stub_server.py"
	stub.write_text(STUB_SERVER, encoding="utf-8")
	monkeypatch.setenv("STUB_PIDS", str(tmp_path / "pids"))
	monkeypatch.setattr(batch, "_server_command", lambda: [sys.executable, str(stub)])
	calls = [
		{"name": "echo", "args": {}, "save_as": "custom.txt"},
		{"name": "fail_tool"},
	]
	calls_path = tmp_path / "calls.json"
	calls_path.write_text(json.dumps(calls), encoding="utf-8")
	out_dir = tmp_path / "out"
	rc = batch.main(["--calls", str(calls_path), "--out-dir", str(out_dir)])
	assert rc == 1
	capsys.readouterr()
	assert (out_dir / "custom.txt").exists()
	assert (out_dir / "01-fail_tool.txt").read_text(encoding="utf-8") == "boom"


def test_load_calls_validates_shape(tmp_path):
	calls_path = tmp_path / "calls.json"
	calls_path.write_text(json.dumps([
		{"name": "echo", "args": {"a": 1}, "save_as": "x.txt"},
		{"resource": "instructions://cheatsheet"},
	]), encoding="utf-8")
	calls = batch.load_calls(str(calls_path))
	assert calls == [
		{"name": "echo", "args": {"a": 1}, "save_as": "x.txt"},
		{"resource": "instructions://cheatsheet"},
	]

	bad_cases = [
		("not a list", b'{"name": "echo"}'),
		("entry not object", b'["echo"]'),
		("missing name and resource", b'[{}]'),
		("both name and resource", b'[{"name": "a", "resource": "b"}]'),
		("name not string", b'[{"name": 5}]'),
		("resource not string", b'[{"resource": 5}]'),
		("args not object", b'[{"name": "echo", "args": [1]}]'),
		("save_as empty", b'[{"name": "echo", "save_as": ""}]'),
	]
	for label, raw in bad_cases:
		bad_path = tmp_path / "bad.json"
		bad_path.write_bytes(raw)
		with pytest.raises(ValueError, match=label.split()[-1]):
			batch.load_calls(str(bad_path))

	missing = tmp_path / "nope.json"
	with pytest.raises(OSError):
		batch.load_calls(str(missing))

	invalid = tmp_path / "invalid.json"
	invalid.write_text("{not json", encoding="utf-8")
	with pytest.raises(ValueError, match="Invalid JSON"):
		batch.load_calls(str(invalid))


def test_preview_truncation_and_output_line_shape():
	assert batch._truncate_preview("abcdef", 3) == "abc"
	assert batch._truncate_preview("abc", 10) == "abc"
	assert batch._truncate_preview("abc", 0) == ""
	line = batch._format_output_line("echo", True, "/tmp/f.txt", "0123456789", 4)
	assert line == {"name": "echo", "ok": True, "file": "/tmp/f.txt", "len": 10, "preview": "0123"}


def test_negative_preview_chars_rejected(capsys):
	with pytest.raises(SystemExit):
		batch._build_arg_parser().parse_args(["--calls", "c.json", "--out-dir", "d", "--preview-chars", "-1"])
