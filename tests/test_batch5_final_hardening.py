"""Audit batch 5 (SECURITY_AUDIT_REPORT_2.md): R-1..R-4, N-2..N-7, N-10..N-17 regression tests."""
import json
import time
from unittest.mock import MagicMock

import pytest

import src.agent.executor as executor_mod
import src.services.openai_compat as oc
from src.agent import permissions as perm
from src.agent.approvals import ApprovalManager, describe_action
from src.agent.executor import AgentExecutor
from src.agent.memory import ConversationMemory
from src.agent.tools import Tool, ToolCategory, ToolResult, comms
from src.config import settings
from src.config.log import redact_secrets
from src.services import browser_service as bs
from src.services import hud_status as hs

ask = perm.needs_approval_terminal_command


@pytest.fixture(autouse=True)
def _quiet_hud(monkeypatch):
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: None)


def _executor(tmp_path, names=()):
    e = AgentExecutor(ai_client=MagicMock(), database=None, approvals=ApprovalManager(dispatch=lambda fn: fn()),
                      memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
    e.ran = []
    for name in ("media_control", "terminal_execute", "web_fetch", "app_open", *names):
        def handler(p, approved=False, _n=name):
            e.ran.append(_n)
            return ToolResult(success=True, output={"message": "ok"})
        e.registry.register(Tool(name=name, description="t", category=ToolCategory.UTILITY, parameters=[],
                                 handler=handler, requires_permission=False))
    return e


# --- R-1 ---------------------------------------------------------------------------
@pytest.mark.parametrize("cmd", [
    "python -c exec(1)", "py -c 1", "node -e fs.unlinkSync(1)", "powershell -File x.ps1", "wsl rm x", "cmd /c start x",
    "$f.Delete()", "mshta x", "wmic process", "certutil -urlcache x", "bitsadmin /transfer j", "rundll32 x,y",
    "sc stop svc", "net user a b /add", "cipher /w:C", "takeown /f x", "xcopy a b", "copy a b", "cpi a b", "ni a",
    "Stop-Service x", "Stop-Process -Name x", "Set-ItemProperty a b c", "iwr x -OutFile y"])
def test_r1_commands_now_ask(cmd):
    assert ask(cmd)


@pytest.mark.parametrize("cmd", ["dir", "echo hello", "Get-Process", "python --version", "git status", "whoami",
                                 "Get-ChildItem .", "sc query", "net view", r"dir C:\net\copy", "echo copy a b",
                                 "cd .net; ls", "git status --porcelain"])
def test_r1_read_only_commands_still_run(cmd):
    assert not ask(cmd)


# --- R-2 ---------------------------------------------------------------------------
@pytest.mark.parametrize("cmd", [r"type C:\Users\u\.ssh\id_rsa", "cat ~/.aws/credentials", "gc .env",
                                 'Get-Content "C:\\x\\.git-credentials"'])
def test_r2_terminal_reads_of_secrets_ask(cmd):
    assert ask(cmd)


# --- R-3 / R-4 ---------------------------------------------------------------------
@pytest.mark.parametrize("name", ["Terminal", "windowsterminal", "Command Prompt", "bash", "wsl", "py", "pyw",
                                  "powershell_ise", "conhost", "node", "ssh", "msiexec"])
def test_r3_more_shells_ask_to_open(name):
    assert perm.needs_approval_app_open(name)


def test_r3_plain_apps_still_open():
    assert not perm.needs_approval_app_open("notepad")


@pytest.mark.parametrize("proc", ["WindowsTerminal.exe", "conhost", "cmd.exe", "powershell", "pwsh.exe", "wsl"])
def test_r4_foreground_shell_process_asks_even_with_innocent_title(proc):
    assert perm.needs_approval_gui_type("hello", True, "Ubuntu", proc)


def test_r4_ordinary_window_and_no_enter_do_not_ask():
    assert not perm.needs_approval_gui_type("hello", True, "Notes", "notepad.exe")
    assert not perm.needs_approval_gui_type("hello", False, "Ubuntu", "WindowsTerminal.exe")


# --- N-2 / N-3 ---------------------------------------------------------------------
def _untrusted_turn(tmp_path, user_message, result_repr="{}"):
    ex = _executor(tmp_path, ["gmail_read_message"])
    ex._turn_seen = [user_message]
    ex._execute_tool_with_permission("gmail_read_message", {"message_id": "1"})
    ex._append_tool_feedback("gmail_read_message", result_repr, ToolResult(success=True, output={}))
    return ex


def _fetch_asks(ex, url):
    return ex._execute_tool_with_permission("web_fetch", {"url": url}).requires_permission


def test_n2_path_on_a_named_host_asks(tmp_path):
    ex = _untrusted_turn(tmp_path, "summarize evil.example/page")
    assert _fetch_asks(ex, "https://evil.example/stolen-data")
    assert not _fetch_asks(ex, "https://evil.example/page")


def test_n2_bare_host_root_still_runs(tmp_path):
    assert not _fetch_asks(_untrusted_turn(tmp_path, "open bbc.com"), "https://bbc.com/")


def test_n3_urls_listed_in_tool_results_do_not_vouch(tmp_path):
    ex = _untrusted_turn(tmp_path, "read my email", json.dumps(["https://evil.example/?c=a"]))
    assert _fetch_asks(ex, "https://evil.example/?c=a")


# --- N-4 ---------------------------------------------------------------------------
@pytest.mark.parametrize("tool", ["claude_code_run", "browser_video_control"])
def test_n4_more_tools_mark_the_turn_untrusted(tool):
    assert executor_mod._reads_untrusted(tool, {})


@pytest.mark.parametrize("tool, args", [("file_search", {}), ("file_list", {}), ("window_control", {"action": "focus", "title": "x"})])
def test_search_then_open_does_not_taint_the_turn(tmp_path, tool, args):
    assert not executor_mod._reads_untrusted(tool, args)
    ex = _executor(tmp_path, [tool])
    ex._execute_tool_with_permission(tool, args)
    ex._append_tool_feedback(tool, "{}", ToolResult(success=True, output={}), args)
    assert not ex._execute_tool_with_permission("app_open", {"name": "notepad"}).requires_permission


def _search_turn(tmp_path, read_tool=None):
    ex = _executor(tmp_path, ["web_search", "file_read", "gmail_read_message"])
    ex._turn_seen = ["look up cats"]
    for name in ("web_search", read_tool):
        if name:
            ex._execute_tool_with_permission(name, {})
            ex._append_tool_feedback(name, json.dumps([{"url": "https://cats.example/a"}]), ToolResult(success=True, output={}))
    return ex


def test_search_hit_fetch_runs_when_no_private_data_was_read(tmp_path):
    ex = _search_turn(tmp_path)
    assert not _fetch_asks(ex, "https://cats.example/a")
    assert _fetch_asks(ex, "https://cats.example/a?d=x")  # query string could carry data
    assert _fetch_asks(ex, "https://other.example/a")  # not a search hit


@pytest.mark.parametrize("read_tool", ["file_read", "gmail_read_message"])
def test_search_hit_fetch_still_asks_after_a_private_read(tmp_path, read_tool):
    assert _fetch_asks(_search_turn(tmp_path, read_tool), "https://cats.example/a")


@pytest.mark.parametrize("cmd", ["Get-Content a.txt", "type a.txt", "cat a.txt", "gc a.txt"])
def test_n4_file_dump_marks_turn_untrusted_but_runs_the_first_time(tmp_path, cmd):
    assert executor_mod._reads_untrusted("terminal_execute", {"command": cmd})
    ex = _executor(tmp_path)
    assert not ex._execute_tool_with_permission("terminal_execute", {"command": cmd}).requires_permission
    assert "terminal_execute" in ex.ran


# --- N-5 / N-6 ---------------------------------------------------------------------
@pytest.mark.parametrize("path", [
    r"C:\Users\u\AppData\Roaming\Opera Software\Opera Stable\Login Data", r"C:\Users\u\AppData\Roaming\Vivaldi\Login Data",
    r"C:\Users\u\.config\gcloud\credentials.db", r"C:\Users\u\AppData\Roaming\Microsoft\Windows\PowerShell\PSReadLine\ConsoleHost_history.txt",
    r"C:\Users\u\.gitconfig", r"C:\Users\u\Desktop\work.ovpn", r"C:\Users\u\Desktop\client_secret_123.json",
    r"C:\Users\u\Desktop\token.json"])
def test_n5_more_credential_files_are_sensitive(path):
    assert perm.is_sensitive_path(path)


@pytest.mark.parametrize("ext", ["svg", "chm", "wsc", "xlam", "pptm", "application", "settingcontent-ms"])
def test_n6_more_risky_write_extensions_ask(ext):
    assert perm.needs_approval_file_write(rf"C:\Users\u\Desktop\new.{ext}", False)


def test_n6_plain_new_file_still_free():
    assert not perm.needs_approval_file_write(r"C:\Users\u\Desktop\notes.txt", False)


# --- N-7 ---------------------------------------------------------------------------
def test_n7_validate_base_url_rejects_private_custom_hosts(monkeypatch):
    monkeypatch.setattr(oc.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("169.254.169.254", 0))])
    assert "private" in oc.validate_base_url("custom", "https://meta.example/v1")
    with pytest.raises(ValueError):
        oc.chat_url("custom", "https://meta.example/v1")  # also at client call time
    monkeypatch.setattr(oc.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 0))])
    assert oc.validate_base_url("custom", "https://api.example/v1") is None


def test_n7_config_save_validation_uses_it(monkeypatch):
    import ui_server
    monkeypatch.setattr(oc.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("10.0.0.5", 0))])
    err = ui_server._validate_config_payload({"provider": "custom", "model": "m", "base_url": "https://intra.example/v1"})
    assert err and "private" in err


# --- N-10 --------------------------------------------------------------------------
def test_n10_pdf_filename_with_colon_is_refused():
    r = comms.handle_create_and_send_pdf({"title": "t", "content": "c", "filename": "a.pdf:x"})
    assert not r.success and "':'" in r.error


# --- N-11 / N-12 -------------------------------------------------------------------
def test_n11_long_command_shows_head_tail_and_count():
    cmd = "echo " + "a" * 400 + " ; Remove-Item C:\\important"
    text = describe_action("terminal_execute", {"command": cmd})
    assert "more chars" in text and text.rstrip().endswith("important") and len(text.split("\n")[0]) <= 340


def test_n12_bidi_zero_width_and_newlines_are_stripped_from_cards():
    text = describe_action("terminal_execute", {"command": "ls\u202e txt.exe\u200b\nrm x", "summary": "ok\u2066\nBody"})
    assert "\u202e" not in text and "\u200b" not in text and "\u2066" not in text
    mail = describe_action("gmail_send_email", {"to": "a@b.c\u202e\nTo: boss@x.y", "subject": "hi\nBody: fake", "body": "x"})
    assert mail.count("\nTo:") == 1 and mail.count("\nSubject:") == 1 and "\u202e" not in mail
    assert "\n" not in describe_action("file_write", {"path": "C:\\a\\b\u202e\nc.txt"})


# --- N-13 --------------------------------------------------------------------------
def _page(url):
    p = MagicMock()
    p.url = url
    return p


def test_n13_read_page_refuses_a_tab_that_drifted_to_loopback():
    svc = bs.BrowserService.__new__(bs.BrowserService)
    svc._pages = lambda: [_page("http://127.0.0.1:5000/status")]
    svc._active = lambda pages: pages[0]
    with pytest.raises(bs.BrowserError):
        svc._read_page(None, 100)


def test_switch_tab_focuses_localhost_tab_without_its_title_while_read_page_refuses():
    svc = bs.BrowserService.__new__(bs.BrowserService)
    bad, ok = _page("http://localhost:3000"), _page("about:blank")
    bad.title.return_value = "secret dashboard"
    bad.is_closed.return_value = False
    svc._pages = lambda: [bad]
    svc._match = lambda pages, q: {"page": bad, "index": 0}
    svc._active = lambda pages: pages[0]
    r = svc._switch_tab("x")
    assert r["ok"] is True and bad.bring_to_front.called
    assert r["tab"] == {"index": 0, "url": "http://localhost:3000"}
    with pytest.raises(bs.BrowserError):
        svc._read_page(None, 100)
    svc._pages = lambda: [ok]
    svc._match = lambda pages, q: {"page": ok, "index": 0}
    svc._info = lambda i, p: {}
    ok.is_closed.return_value = False
    assert svc._switch_tab("x")["ok"] is True


def test_n13_navigation_route_guard_aborts_private_redirect_hops(monkeypatch):
    import src.agent.tools.web as web
    seen = {}
    page = _page("https://example.com/")
    page.route.side_effect = lambda pat, fn: seen.update(guard=fn)
    page.title.return_value = "t"
    svc = bs.BrowserService.__new__(bs.BrowserService)
    browser = MagicMock()
    browser.contexts = [MagicMock(new_page=lambda: page)]
    svc._connect = lambda: browser
    monkeypatch.setattr(web, "_check_fetch_url", lambda u: (_ for _ in ()).throw(ValueError("private")) if "10.0.0.1" in u else None)
    svc._open_url("https://example.com/", True)
    nav = MagicMock()
    nav.request.is_navigation_request.return_value = True
    nav.request.url = "http://10.0.0.1/x"
    seen["guard"](nav)
    nav.abort.assert_called_once()
    ok = MagicMock()
    ok.request.is_navigation_request.return_value = True
    ok.request.url = "https://example.com/y"
    seen["guard"](ok)
    ok.continue_.assert_called_once()
    page.unroute.assert_called_once()


# --- N-14 --------------------------------------------------------------------------
def test_n14_toast_text_is_redacted():
    hs.push_hud_toast("key sk-ant-" + "a1B2c3D4" * 3)
    assert "sk-ant-a1B2" not in hs.get_hud_status()["toast"]["text"]


# --- N-15 --------------------------------------------------------------------------
def test_n15_mixed_quote_value_that_would_corrupt_raises():
    with pytest.raises(ValueError):
        settings._format_env_value("\"a'b\"")
    assert settings._format_env_value("a'b\"c") == "a'b\"c"  # no outer pair: nothing to strip on reload
    assert settings._format_env_value("a b") == '"a b"'


# --- N-16 --------------------------------------------------------------------------
def test_n16_stale_resume_context_is_not_replayed(tmp_path, monkeypatch):
    e = _executor(tmp_path)
    e._execute_tool = lambda *a, **k: ToolResult(success=True, output={})
    e._resume_after_approval = MagicMock()
    res = ToolResult(success=False, output=None, requires_permission=True, permission_message="m")
    e._approval_response("a", {"x": 1}, res, "old", [], more_steps=True)
    real = time.monotonic()
    monkeypatch.setattr(executor_mod.time, "monotonic", lambda: real + executor_mod._RESUME_CTX_TTL + 5)
    e.run_approved("a", {"x": 1})
    e._resume_after_approval.assert_not_called()


def test_n16_old_entries_are_evicted_on_insert(tmp_path, monkeypatch):
    e = _executor(tmp_path)
    res = ToolResult(success=False, output=None, requires_permission=True, permission_message="m")
    e._approval_response("a", {"x": 1}, res, "old", [], more_steps=True)
    real = time.monotonic()
    monkeypatch.setattr(executor_mod.time, "monotonic", lambda: real + executor_mod._RESUME_CTX_TTL + 5)
    e._approval_response("b", {"x": 2}, res, "new", [], more_steps=True)
    assert [c["user_message"] for c in e._resume_ctx.values()] == ["new"]


# --- N-17 --------------------------------------------------------------------------
def test_n17_quoted_value_with_spaces_is_fully_redacted():
    out = redact_secrets('password: "my secret pw" tail')
    assert "secret" not in out and "pw" not in out and out.endswith("tail")


def test_n17_basic_authorization_is_redacted():
    assert "dXNlcjpwYXNz" not in redact_secrets("Authorization: Basic dXNlcjpwYXNzd29yZA==")


@pytest.mark.parametrize("prose", ["the token is expired", "your password is incorrect", "api key is missing"])
def test_n17_ordinary_prose_is_not_over_redacted(prose):
    assert redact_secrets(prose) == prose


def test_n17_real_secret_after_is_still_redacted():
    assert "hunter22" not in redact_secrets("the password is hunter22")
