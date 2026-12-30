"""On-screen actions are checked on the screen, silently, before Ultron answers."""
import io
import json
import logging
import threading
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PIL import Image, ImageGrab

import src.agent.executor as executor_mod
from src.agent import tools as tools_mod
from src.agent import verifiers
from src.agent.approvals import ApprovalManager
from src.agent.executor import AgentExecutor
from src.agent.local_router import match_local_intent
from src.agent.memory import ConversationMemory
from src.agent.permissions import PermissionLevel
from src.services import openai_compat as oc

LOOK = "capture_and_inspect_screen"
CLICK = {"x": 100, "y": 200}


def _tu(name, **args):
    return {"content": [{"type": "tool_use", "id": "t", "name": name, "input": args}]}


def _text(t):
    return {"content": [{"type": "text", "text": t}]}


class Desk:
    """A fake screen. ``changes_after`` = how many looks after a click until the picture changes (None: never)."""

    def __init__(self):
        self.grabs, self.clicks, self.changes_after, self._due = 0, 0, 0, None
        self.pictures = {False: Image.new("RGB", (640, 360), "white"), True: Image.new("RGB", (640, 360), "white")}
        self.pictures[True].paste((20, 20, 20), (100, 100, 400, 300))
        self.changed = False

    def act(self, *a, **k):
        self.clicks += 1
        self._due = self.changes_after

    def grab(self, *a, **k):
        self.grabs += 1
        if self._due is not None:
            if self._due <= 0:
                self.changed, self._due = not self.changed, None
            else:
                self._due -= 1
        return self.pictures[self.changed]


@pytest.fixture
def desk(monkeypatch, tmp_path):
    d = Desk()
    pg = MagicMock()
    pg.size.return_value = (1920, 1080)
    for name in ("click", "write", "hotkey", "scroll"):
        getattr(pg, name).side_effect = d.act
    d.pg = pg
    monkeypatch.setitem(__import__("sys").modules, "pyautogui", pg)
    monkeypatch.setattr(ImageGrab, "grab", d.grab)
    monkeypatch.setattr(verifiers, "CHECK_WAITS", (0, 0, 0, 0))
    d.front = (1, None)  # (window in front, its area); None: the whole screen
    monkeypatch.setattr(verifiers, "_front_window", lambda: d.front)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(tools_mod.desktop, "_foreground_window_title", lambda: "SECRET-WINDOW-TITLE")
    monkeypatch.setattr("src.agent.permissions._foreground_process_stem", lambda: "notepad")
    d.telegram = MagicMock(return_value=True)
    monkeypatch.setattr(tools_mod.media, "send_telegram_photo", d.telegram)
    monkeypatch.setattr(tools_mod.media, "_telegram_credentials", lambda: ("tok", "1"))
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: None)
    for name in ("_focus_whatsapp_window", "_open_whatsapp_chat"):  # a wrong route must fail here, not open the real app
        monkeypatch.setattr(tools_mod.comms, name, MagicMock(side_effect=AssertionError("real WhatsApp")))
    return d


@pytest.fixture
def ultron(desk, tmp_path):
    ex = AgentExecutor(ai_client=MagicMock(), database=None, approvals=ApprovalManager(dispatch=lambda fn: fn()),
                       memory=ConversationMemory(memory_file=tmp_path / "memory.json"))
    ex.sent = []

    def script(*replies):
        left = iter(replies)

        def request(payload, **kw):
            ex.sent.append(json.loads(json.dumps(payload["messages"])))
            return next(left)
        ex._ai_client.make_tool_request.side_effect = request
    ex.script = script
    return ex


def _approve(ex):
    (req,) = ex.approvals.list_pending()
    ex.approvals.resolve(req["id"], True, "hud", req["args_hash"])


def _last(ex):
    """(has a picture, text) of the last message the model got."""
    content = ex.sent[-1][-1]["content"]
    if isinstance(content, str):
        return False, content
    return any(b["type"] == "image" for b in content), " ".join(b.get("text", "") for b in content)


# ------------------------------------------------------------- silent, on demand

def test_ultron_looks_by_itself_before_it_answers(ultron, desk):
    """The model answers right after the click; Ultron looks first and lets it answer from the picture."""
    ultron.script(_tu("gui_click", **CLICK), _text("Done!"), _text("The System page is open."))
    resp = ultron._process_sync("click System")

    assert resp.content == "The System page is open."  # the unchecked "Done!" never reaches the user
    assert resp.tools_used == ["gui_click", LOOK] and desk.clicks == 1
    picture, text = _last(ultron)
    assert picture and "do not describe the screen" in text


def test_a_model_that_looks_itself_is_not_made_to_look_twice(ultron):
    ultron.script(_tu("gui_click", **CLICK), _tu(LOOK), _text("The System page is open."))
    assert ultron._process_sync("click System").tools_used == ["gui_click", LOOK]


def test_the_look_leaves_nothing_behind(ultron, desk, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    ultron.script(_tu("gui_click", **CLICK), _tu(LOOK), _text("Opened."))
    ultron._process_sync("click System")

    desk.telegram.assert_not_called()  # a look is not a screenshot for the user's phone
    kept = [p for p in tmp_path.rglob("*") if p.suffix.lower() in (".png", ".jpg", ".jpeg")]
    assert kept == [] and "SECRET-WINDOW-TITLE" not in caplog.text


def test_a_requested_screenshot_is_sent_and_its_file_deleted(desk):
    there = []
    desk.telegram.side_effect = lambda image_path, **k: there.append((image_path, Path(image_path).exists())) or True
    result = tools_mod.handle_capture_and_inspect_screen({"send_to_telegram": True})
    ((path, existed),) = there
    assert result.output["sent_to_telegram"] and existed and not Path(path).exists()


def test_an_empty_reply_after_the_look_does_not_narrate_the_screen(ultron):
    ultron.script(_tu("gui_click", **CLICK), _tu(LOOK), _text(""))
    reply = ultron._process_sync("click System").content
    assert "Clicked" in reply and "Active window" not in reply and "Captured" not in reply


def test_the_unchecked_reply_is_not_spoken(ultron):
    replies = iter([_tu("gui_click", **CLICK), _text("Done, it worked."), _text("The page is open.")])

    def model(payload, on_text=None, **kw):
        reply = next(replies)
        for block in reply["content"]:
            if on_text and block["type"] == "text":
                on_text(block["text"])
        return reply
    ultron._ai_client.stream_tool_request.side_effect = ultron._ai_client.make_tool_request.side_effect = model
    spoken = []
    resp = ultron._process_sync("click System", on_sentence=spoken.append)
    assert spoken == ["The page is open."] and resp.streamed_speech


def test_no_capture_without_an_on_screen_action(ultron, desk, tmp_path):
    threads = threading.active_count()
    ultron.script(_text("Hello."), _tu("file_write", path=str(tmp_path / "a.txt"), content="x"), _text("Saved."))
    ultron._process_sync("hello there my friend")
    ultron._process_sync("save x in a.txt please")
    assert desk.grabs == 0 and threading.active_count() == threads


# ------------------------------------------------------- execute, then verify

@pytest.mark.parametrize("looks_until_change", [0, 1, 3])
def test_a_slow_change_is_waited_for_without_acting_again(ultron, desk, looks_until_change):
    desk.changes_after = looks_until_change
    result = ultron._execute_tool_with_permission("gui_click", CLICK)
    assert result.success and result.output["screen_changed"] is True
    assert desk.clicks == 1 and desk.grabs == 2 + looks_until_change


@pytest.mark.parametrize("name, args", [("gui_click", CLICK), ("gui_type", {"text": "hi"}), ("gui_scroll", {"amount": -3})])
def test_nothing_changed_is_a_failure_after_a_bounded_wait(ultron, desk, name, args):
    desk.changes_after = None
    result = ultron._execute_tool_with_permission(name, args)
    assert not result.success and "nothing on the screen changed" in result.error
    assert desk.clicks == 1 and desk.grabs == 1 + len(verifiers.CHECK_WAITS)


def test_a_shortcut_without_a_visible_effect_is_unconfirmed_not_failed(ultron, desk):
    """Ctrl+C shows nothing on the screen, so "it failed" would be wrong too."""
    desk.changes_after = None
    result = ultron._execute_tool_with_permission("gui_hotkey", {"keys": ["ctrl", "c"]})
    assert result.success and result.output["screen_changed"] is False
    assert "Nothing on the screen changed" in result.output["message"]


def test_the_same_action_is_not_sent_again_when_nothing_changed(ultron, desk):
    desk.changes_after = None
    ultron.script(_tu("gui_click", **CLICK), _tu("gui_click", **CLICK), _text("x"), _text("The click did not open it."))
    ultron._process_sync("click Send")
    assert desk.clicks == 1
    assert "Not sent again" in str(ultron.sent[2][-1]["content"])


def test_a_different_action_in_between_allows_the_click_again(ultron, desk):
    desk.changes_after = None
    ultron._execute_tool_with_permission("gui_click", CLICK)
    ultron._execute_tool_with_permission("gui_hotkey", {"keys": ["alt", "tab"]})
    ultron._execute_tool_with_permission("gui_click", CLICK)
    assert desk.clicks == 3


def test_steps_that_work_may_be_repeated(ultron, desk):
    """"Next, next" on a wizard, or Tab three times."""
    for _ in range(2):
        assert ultron._execute_tool_with_permission("gui_click", CLICK).success
    desk.changes_after = None
    for _ in range(3):
        assert ultron._execute_tool_with_permission("gui_hotkey", {"keys": ["Shift", "Tab"]}).success
    assert desk.clicks == 5


@pytest.mark.parametrize("ask, claim, note", [
    ("click Send", "Done, sent!", "nothing on the screen changed"),
    ("اضغط على إرسال", "✅ تم الإرسال!", "لم يتغير شيء على الشاشة"),
])
def test_a_false_success_gets_a_correction(ultron, desk, ask, claim, note):
    desk.changes_after = None
    ultron.script(_tu("gui_click", **CLICK), _tu(LOOK), _text(claim))
    assert note in ultron._process_sync(ask).content


def test_an_honest_reply_is_left_alone(ultron, desk):
    desk.changes_after = None
    ultron.script(_tu("gui_click", **CLICK), _tu(LOOK), _text("The click did not open the page."))
    assert ultron._process_sync("click System").content == "The click did not open the page."


def test_a_screen_that_cannot_be_captured_is_never_called_a_success(ultron, desk, monkeypatch):
    def locked(*a, **k):
        raise OSError("screen grab failed")
    monkeypatch.setattr(ImageGrab, "grab", locked)
    ultron.script(_tu("gui_click", **CLICK), _text("Done!"), _text("Done!"))
    reply = ultron._process_sync("click System").content
    assert "can't confirm" in reply and desk.clicks == 1


# ------------------------------------------------------- at most 5 pictures per turn

def _pictures(ex):
    """Pictures the model really got, over all its calls (only the newest one stays in the messages)."""
    return sum(any(b.get("type") == "image" for b in sent[-1]["content"]) for sent in ex.sent if isinstance(sent[-1]["content"], list))


def test_the_sixth_look_of_a_turn_is_refused_and_a_new_turn_may_look_again(ultron):
    ultron.script(*[_tu(LOOK)] * 7, _text("I could not find it."), _tu(LOOK), _text("Here it is."))
    ultron._process_sync("find the red icon")
    assert _pictures(ultron) == 5
    ultron._process_sync("find the blue icon")
    assert _pictures(ultron) == 6


def test_a_click_that_could_not_be_checked_is_never_called_a_success(ultron, desk):
    """No pictures left: the click still runs, and the reply says that it was not confirmed."""
    desk.changes_after = 0
    ultron.script(_tu("gui_click", **CLICK), *[_tu(LOOK)] * 5, _tu("gui_click", x=5, y=5), _text("Done!"), _text("Done!"))
    ultron._process_sync("click both")
    _approve(ultron)
    assert desk.clicks == 2 and _pictures(ultron) == 5
    assert "can't confirm" in ultron._messages[-1].content


def test_approvals_do_not_give_a_turn_more_pictures(ultron, desk):
    """A click after each look waits for approval: the resumed turn goes on counting."""
    desk.changes_after = 0
    clicks = [_tu("gui_click", x=i, y=i) for i in range(4)]
    ultron.script(_tu(LOOK), clicks[0], _tu(LOOK), clicks[1], _tu(LOOK), clicks[2], _tu(LOOK), clicks[3], _tu(LOOK),
                  _tu(LOOK), _text("I could not find it."))
    ultron._process_sync("click all four")
    for _ in clicks:
        _approve(ultron)
    assert desk.clicks == 4 and _pictures(ultron) == 5


@pytest.mark.parametrize("changes_after, verified", [(0, True), (None, False)])
def test_an_app_without_a_process_check_is_checked_on_the_screen(ultron, desk, monkeypatch, changes_after, verified):
    desk.changes_after = changes_after
    monkeypatch.setattr(tools_mod.apps, "_open_windows_app", lambda name: desk.act() or True)
    result = ultron._execute_tool("app_open", {"app_name": "spotify"})
    assert result.output["verified"] is verified
    assert ("nothing new has appeared" in result.output["message"]) is not verified


def test_a_second_monitor_counts_too(desk, monkeypatch):
    """Typing into a window on another monitor did change something."""
    asked = []
    monkeypatch.setattr(ImageGrab, "grab", lambda **kw: asked.append(kw) or desk.grab())
    before = verifiers.look()
    desk.act()
    assert verifiers.screen_changed(before, "gui_type") is True and asked == [{"all_screens": True}] * 2


@pytest.mark.parametrize("area, changed", [((0, 0, 90, 90), False), ((50, 50, 200, 200), True)])
def test_only_the_window_in_front_counts(ultron, desk, area, changed):
    """A spinner or a video in another window is not the effect of this click."""
    desk.front = (1, area)
    result = ultron._execute_tool_with_permission("gui_click", CLICK)
    assert result.success is changed and desk.changed  # the picture did change, somewhere


def test_another_window_coming_to_the_front_counts(ultron, desk):
    desk.changes_after = None
    desk.pg.click.side_effect = lambda **k: setattr(desk, "front", (2, None))
    assert ultron._execute_tool_with_permission("gui_click", CLICK).success


def test_an_app_with_a_process_check_needs_no_capture(ultron, desk, monkeypatch):
    monkeypatch.setattr(verifiers.shutil, "which", lambda name: "C:\\x\\notepad.exe")
    monkeypatch.setattr("psutil.process_iter", lambda attrs: [MagicMock(info={"name": "notepad.exe"})])
    monkeypatch.setattr(tools_mod.apps.os, "startfile", lambda *a: None, raising=False)
    assert ultron._execute_tool("app_open", {"app_name": "notepad"}).output["verified"] is True
    assert desk.grabs == 0


# --------------------------------------------------------------- permission gates

def test_locate_approve_click_verify(ultron, desk):
    """The whole flow: look, click behind the usual approval, look again, short answer."""
    done = []
    ultron.on_resume_complete = lambda res, origin: done.append(res.content)
    ultron.script(_tu(LOOK), _tu("gui_click", x=68, y=168, _approved=True), _text("Done!"), _text("The System page is open."))

    assert ultron._process_sync("click System").error == "awaiting approval"
    assert desk.clicks == 0  # the model's own "_approved" counts for nothing
    _approve(ultron)
    assert desk.clicks == 1 and done == ["The System page is open."]
    desk.telegram.assert_not_called()


def test_an_approved_shortcut_is_verified_too(ultron, desk):
    done = []
    ultron.on_resume_complete = lambda res, origin: done.append(res.content)
    ultron.script(_tu("gui_hotkey", keys=["win", "r"]), _text("Done!"), _text("The Run box is open."))
    assert ultron._process_sync("press win+r").error == "awaiting approval" and desk.clicks == 0
    _approve(ultron)
    assert desk.clicks == 1 and done == ["The Run box is open."]


def test_looking_needs_no_approval_but_sending_the_picture_does(ultron, desk):
    ultron._turn_untrusted = True
    assert ultron._execute_tool_with_permission(LOOK, {}).success
    assert ultron._execute_tool_with_permission(LOOK, {"send_to_telegram": True}).requires_permission
    desk.telegram.assert_not_called()


def test_what_the_look_shows_is_untrusted(ultron, desk):
    """A page on the screen must not be able to steer the next click."""
    ultron.script(_tu("gui_click", **CLICK), _text("Done!"), _tu("gui_click", x=5, y=5))
    assert ultron._process_sync("click System").error == "awaiting approval"
    assert desk.clicks == 1 and ultron._turn_untrusted


def test_a_blocked_look_is_tried_once_and_admitted(ultron, desk):
    ultron.gate.set_session_permission(LOOK, PermissionLevel.DENY)
    ultron.script(_tu("gui_click", **CLICK), _text("Done!"), _text("Done!"))
    resp = ultron._process_sync("click System")
    assert "can't confirm" in resp.content and resp.tools_used == ["gui_click", LOOK]


def test_a_tool_call_written_as_text_is_verified_too(ultron, desk):
    ultron.script(_text('Using tool: gui_click with input: {"x": 100, "y": 200}'), _text("Done!"), _text("The page is open."))
    assert ultron._process_sync("click System").content == "The page is open."
    assert desk.clicks == 1


def test_steps_before_the_look_need_no_extra_approval(ultron, desk):
    ultron.script(_tu("gui_hotkey", keys=["ctrl", "f"]), _tu("gui_type", text="cats"), _text("Done"), _text("Found."))
    assert ultron._process_sync("search the page for cats").content == "Found."
    assert desk.clicks == 2


@pytest.mark.parametrize("proc", ["credentialuibroker", "consent", "logonui"])
@pytest.mark.parametrize("name, args", [("gui_click", CLICK), ("gui_type", {"text": "1234"}), ("gui_hotkey", {"keys": ["ctrl", "v"]}),
                                        ("clipboard_manager", {"action": "paste", "text": "1234"})])
def test_windows_password_prompts_are_never_automated(ultron, desk, monkeypatch, proc, name, args):
    monkeypatch.setattr("src.agent.permissions._foreground_process_stem", lambda: proc)
    keys = MagicMock()
    monkeypatch.setattr(tools_mod.desktop, "_simulate_keybd", keys)
    result = ultron._execute_tool(name, args, approved=True)
    assert not result.success and "password prompt" in result.error
    assert desk.clicks == 0 and not keys.called


# --------------------------------------------------------- models without vision

IMAGE_PAYLOAD = {"messages": [{"role": "user", "content": [
    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}}, {"type": "text", "text": "look"}]}]}


@pytest.fixture
def server(monkeypatch):
    """A fake provider that refuses pictures with ``refuse`` and lists ``caps`` like Ollama's /api/show."""
    state = MagicMock(refuse=400, show={"capabilities": ["completion", "tools"]}, bodies=[])

    class Opener:
        def open(self, req, timeout=None):
            body = json.loads(req.data)
            if req.full_url.endswith("/api/show"):
                return io.BytesIO(json.dumps(state.show).encode())
            state.bodies.append(json.dumps(body))
            if "image_url" in state.bodies[-1] and state.refuse:
                raise urllib.error.HTTPError(req.full_url, state.refuse, "no", {}, io.BytesIO(b"image_url is not supported"))
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode())
    monkeypatch.setattr(oc.urllib.request, "build_opener", lambda *h: Opener())
    return state


def test_a_refused_picture_is_retried_as_text_once(server):
    client = oc.OpenAICompatClient("openai", "", "k", "text-only")
    for _ in range(2):
        out = client.make_tool_request(IMAGE_PAYLOAD)
        assert out["images_dropped"] and out["content"][0]["text"] == "ok"
    assert ["image_url" in b for b in server.bodies] == [True, False, False]  # learned, not asked again
    assert "cannot see" in server.bodies[-1] and "QUJD" not in server.bodies[-1]


def test_a_model_that_sees_keeps_its_pictures(server):
    server.refuse = None
    out = oc.OpenAICompatClient("openai", "", "k", "gpt-4o").make_tool_request(IMAGE_PAYLOAD)
    assert "images_dropped" not in out and "image_url" in server.bodies[0]


def test_a_real_bad_request_is_still_an_error(server, monkeypatch):
    client = oc.OpenAICompatClient("openai", "", "k", "gpt-4o")
    monkeypatch.setattr(client, "_open", MagicMock(side_effect=ConnectionError("HTTP 400: bad tools")))
    with pytest.raises(ConnectionError):
        client.make_tool_request(IMAGE_PAYLOAD)
    monkeypatch.undo()
    assert client._sees is not False  # a different fault says nothing about vision


@pytest.mark.parametrize("show, sees", [
    ({"capabilities": ["completion", "vision"]}, True), ({"capabilities": ["completion"]}, False),
    ({"projector_info": {"clip.vision.block_count": 24}}, True), ({}, False),  # Ollama before "capabilities"
])
def test_ollama_is_asked_whether_the_model_sees(server, show, sees):
    """Some local models ignore a picture without an error and would then invent what is on it."""
    server.refuse, server.show = None, show
    out = oc.OpenAICompatClient("ollama", "http://127.0.0.1:11434", "", "m").make_tool_request(IMAGE_PAYLOAD)
    assert ("image_url" in server.bodies[0]) is sees and out.get("images_dropped", False) is not sees


def test_a_blind_model_never_claims_a_checked_success(ultron, desk, server):
    client = oc.OpenAICompatClient("openai", "", "k", "text-only")
    ultron._ai_client._max_tokens = 100
    replies = iter([_tu("gui_click", **CLICK), _text("Done!"), _text("Done, the page is open!")])

    def request(payload, **kw):
        out = client.make_tool_request(payload)
        return {**out, **next(replies)}
    ultron._ai_client.make_tool_request.side_effect = request
    resp = ultron._process_sync("click System")
    assert resp.success and "can't confirm" in resp.content and desk.clicks == 1


def test_a_known_blind_model_is_not_made_to_look(ultron, desk):
    """It already failed to see the first picture of this turn, so another one costs money and shows nothing."""
    ultron.script({**_text("x"), "images_dropped": True, **_tu("gui_click", **CLICK)}, _text("Clicked it."))
    resp = ultron._process_sync("click at 100, 200")
    assert resp.tools_used == ["gui_click"] and "can't confirm" in resp.content


# ------------------------------------------------------------------- wording

def test_the_prompts_ask_for_a_silent_look_and_no_repeated_click():
    persona = (Path(__file__).parent.parent / "prompts" / "system_prompt.txt").read_text(encoding="utf-8")
    for text in (persona, AgentExecutor.SYSTEM_PROMPT):
        assert "unless the user asks what is visible" in text and "never send the same click, text or Enter twice" in text
    params = {p.name: p for p in tools_mod.create_default_registry().get(LOOK).parameters}
    assert params["send_to_telegram"].default is False


def test_a_picture_that_cannot_be_prepared_is_not_a_look(ultron, monkeypatch):
    """A capture whose picture could not be prepared: no crash, no "captured" reply, no claim."""
    monkeypatch.setattr(tools_mod.media, "compress_image", MagicMock(side_effect=OSError("boom")))
    ultron.script(_tu("gui_click", **CLICK), _tu(LOOK), _text("Done!"))
    reply = ultron._process_sync("click System").content
    assert "can't confirm" in reply and "Captured" not in reply


@pytest.mark.parametrize("changes_after, reply", [(0, "Opened"), (None, "nothing new has appeared")])
def test_open_app_without_the_model_reports_what_the_screen_shows(ultron, desk, monkeypatch, changes_after, reply):
    """"open spotify" is answered locally, so no model sees the result: the reply itself must be right."""
    desk.changes_after = changes_after
    monkeypatch.setattr(tools_mod.apps, "_open_windows_app", lambda name: desk.act() or True)
    assert reply in ultron._process_sync("open spotify").content
    assert ultron._ai_client.make_tool_request.call_count == 0


# ------------------------------------------ follow-ups about what is on the screen (live session, 2026-12-27)

STEPS = "Gemini يقول: 1. افتح الإعدادات 2. اضغط على ترقية 3. اختر الخطة. هل تريد أن أنفذ ذلك؟"


@pytest.mark.parametrize("text", [
    "بماذا اجاب", "بماذا أجاب؟", "بماذا اجاب جمناي", "ماذا اجاب جمناي", "ماذا قال", "ماذا كتب لي", "شو رد",
    "what did it reply", "what did it say?", "what did gemini answer", "what did the page say", "what did you say",
])
def test_a_question_about_a_reply_does_not_open_whatsapp(text):
    assert match_local_intent(text) is None


@pytest.mark.parametrize("text", ["ماذا قال احمد", "ماذا رد في واتساب", "what did John reply", "what did it say on whatsapp", "اقرأ رسائل"])
def test_a_named_contact_or_whatsapp_still_does(text):
    assert match_local_intent(text)["tool_name"] == "whatsapp_read"


@pytest.mark.parametrize("question", ["بماذا اجاب", "بماذا اجاب جمناي", "ما هو الرد؟", "ماذا قال احمد", "هل أجاب؟",
                                      "what did it reply", "did it answer?", "what happened?"])
def test_a_follow_up_about_the_screen_looks_before_it_answers(ultron, desk, question):
    ultron.script(_tu("gui_click", **CLICK), _tu(LOOK), _text("Asked."), _text("It says: open Settings."))
    ultron._process_sync("click Send")
    asked = len(ultron.sent)

    resp = ultron._process_sync(question)
    assert resp.tools_used == [LOOK] and "open Settings" in resp.content and ultron._turn_level == "L2"
    assert len(ultron.sent) == asked + 1 and _last(ultron)[0]  # one call, and it already has the picture
    desk.telegram.assert_not_called()


def test_no_forced_look_when_the_screen_is_not_the_subject(ultron, desk):
    ultron.script(*[_text("Who do you mean?")] * 4)
    ultron._process_sync("بماذا اجاب")  # nothing happened on the screen yet
    ultron._working_state.update("gui_click", CLICK, {})
    ultron._process_sync("what did the email from Sara say")
    ultron._process_sync("ماذا تقول")  # what are *you* saying
    ultron._working_state.update("whatsapp_send", {"recipient": "Sara"}, {})
    ultron._process_sync("بماذا اجاب")  # the last thing done was a message
    assert desk.grabs == 0


def _proposed(ex, *next_replies, reply=STEPS):
    ex.script(_tu(LOOK), _text(reply), *next_replies)
    ex._process_sync("هل ترى نافدة جمناي اعطني الرد")
    return len(ex.sent)


@pytest.mark.parametrize("go", ["قم بذلك", "نفذ تلك الخطوات", "نفد تلك الخطوات", "نعم", "نعم، قم بذلك", "نعم في جمناي باتباع الخطوات",
                                "yes", "do it", "Yes, go ahead.", "follow those steps"])
def test_go_ahead_gives_the_model_its_steps_and_the_screen_at_once(ultron, desk, go):
    asked = _proposed(ultron, _tu("gui_click", **CLICK, _approved=True), _text("Clicked."), _text("The settings are open."))
    assert ultron._process_sync(go).error == "awaiting approval"  # the steps came from the screen: the gate still asks
    assert desk.clicks == 0 and len(ultron.sent) == asked + 1  # the first model call is already the action

    picture, after_look = _last(ultron)
    turn = next(m["content"] for m in ultron.sent[-1] if isinstance(m["content"], str) and go in m["content"])
    assert picture and "tool call" in after_look and STEPS in turn
    assert "Unfinished request" not in turn  # used to say: give me the reply again

    _approve(ultron)
    assert desk.clicks == 1 and STEPS in str(ultron.sent[-1])  # the steps after the first one are still known


def test_the_steps_stay_out_of_memory_and_of_other_turns(ultron, tmp_path):
    _proposed(ultron, _text("Hello."), _text("Yes to what?"))
    ultron._process_sync("hello there my friend")
    assert STEPS not in str(ultron.sent[-1]) and not ultron._turn_untrusted
    ultron._process_sync("نعم")  # no longer an answer to that reply
    assert STEPS not in str(ultron.sent[-1])
    assert STEPS not in (tmp_path / "memory.json").read_text(encoding="utf-8")


def test_the_steps_survive_an_approval_that_expired(ultron):
    asked = _proposed(ultron, _tu("gui_click", **CLICK), _text("Tap Approve first."), _tu("gui_click", **CLICK))
    ultron._process_sync("قم بذلك")
    ultron._process_sync("نعم")  # still waiting: typing yes neither approves it nor asks for a second one
    assert len(ultron.approvals.list_pending()) == 1 and STEPS not in str(ultron.sent[asked + 1][-1])

    (req,) = ultron.approvals.list_pending()
    ultron.approvals.resolve(req["id"], False, "hud", req["args_hash"])
    ultron._process_sync("قم بذلك")
    assert STEPS in str(ultron.sent[-1]) and len(ultron.approvals.list_pending()) == 1


@pytest.mark.parametrize("reply, text", [
    ("The page is open.", "ok"), ("The page is open.", "تمام"),  # nothing was offered: only an acknowledgement
    (STEPS, "لا تنفذ تلك الخطوات"), (STEPS, "don't follow the steps"), (STEPS, "how do I follow the steps"),
    (STEPS, "why did you do that"), (STEPS, "continue the song"), (STEPS, "yesterday"),
])
def test_other_short_messages_are_not_a_go_ahead(ultron, desk, reply, text):
    _proposed(ultron, _text("Fine."), reply=reply)
    grabs = desk.grabs
    ultron._process_sync(text)
    assert desk.grabs == grabs and STEPS not in str(ultron.sent[-1]) and not ultron._turn_untrusted


def test_forget_everything_drops_the_steps(ultron):
    _proposed(ultron, _text("Do what?"))
    ultron.clear_history()
    ultron._process_sync("قم بذلك")
    assert STEPS not in str(ultron.sent[-1])


def test_the_prompt_says_a_confirmation_means_act():
    prompt = (Path(__file__).parent.parent / "prompts" / "system_prompt.txt").read_text(encoding="utf-8")
    assert "قم بذلك" in prompt and "never explain or list the steps again" in prompt
