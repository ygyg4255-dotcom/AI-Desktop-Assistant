from unittest.mock import MagicMock

import pytest

from src.agent.complexity import classify_turn, decide_turn
from src.agent.memory import ACTIVE_WINDOW


@pytest.mark.parametrize("msg,kw,want", [
    ("open notepad", {"local_intent_hit": True}, "L1"),
    ("search the web for cats", {"local_intent_hit": True}, "L1"),
    ("what is a mutex", {}, "L2"),
    ("افتح الحاسبة", {}, "L2"),
    ("do a then b", {"compound": True}, "L3"),
    ("hi", {"active_packs": ["browser", "office_docs"]}, "L3"),
    ("hi", {"active_packs": ["dev_coding"]}, "L3"),
    ("hi", {"active_packs": ["browser"]}, "L2"),
    ("summarize https://example.com/a", {}, "L3"),
    ("hi", {"has_attachments_or_urls": True}, "L3"),
    ("compare these two laptops", {}, "L3"),
    ("Look up the capital of Peru", {}, "L3"),
    ("ابحث عن مطاعم قريبة", {}, "L3"),
    ("قارن بين الهاتفين", {}, "L3"),
    ("حلل هذا", {}, "L3"),
    ("من هو المحلل السياسي", {}, "L2"),
    ("hi", {"history_depth": 20}, "L2"),  # a normal 20-message rolling window is not heavy
])
def test_classify(msg, kw, want):
    assert classify_turn(msg, **kw) == want


@pytest.mark.parametrize("msg,kw,want", [
    ("hi", {}, ("L2", "default")),
    ("open notepad", {"local_intent_hit": True}, ("L1", "local_intent")),
    ("do a then b", {"compound": True}, ("L3", "compound")),
    ("hi", {"active_packs": ["browser", "office_docs"]}, ("L3", "multi_pack")),
    ("hi", {"active_packs": ["dev_coding"]}, ("L3", "code_pack")),
    ("hi", {"has_attachments_or_urls": True}, ("L3", "url_or_attachment")),
    ("summarize https://example.com/a", {}, ("L3", "url_or_attachment")),
    ("compare these two laptops", {}, ("L3", "research")),
    # a full rolling window is a normal chat; only a depth beyond it is deep
    ("hi", {"history_depth": ACTIVE_WINDOW}, ("L2", "default")),
    ("hi", {"history_depth": ACTIVE_WINDOW + 1}, ("L3", "deep_history")),
    # a local action needs no context, so a long chat never moves it to a paid route
    ("open notepad", {"local_intent_hit": True, "history_depth": 500}, ("L1", "local_intent")),
    # fail-safe: resuming after untrusted content outranks every other signal, including a local hit
    ("hi", {"tainted_resume": True}, ("L3", "tainted_resume")),
    ("open notepad", {"tainted_resume": True, "local_intent_hit": True}, ("L3", "tainted_resume")),
    ("do a then b", {"tainted_resume": True, "compound": True}, ("L3", "tainted_resume")),
])
def test_decision_level_and_reason(msg, kw, want):
    assert decide_turn(msg, **kw) == want
    assert classify_turn(msg, **kw) == want[0]


def test_classify_turn_rejects_unknown_signal():
    with pytest.raises(TypeError):
        classify_turn("hi", histroy_depth=99)


def test_real_classifier_with_auto_route(tmp_path, monkeypatch):
    """Through the router: L1 makes no API call, L2 -> fast model, L3 -> primary."""
    from src.agent import executor as executor_mod
    from src.agent.memory import ConversationMemory
    from src.services import model_router as router_mod
    cfg = {"ALTRON_AUTO_ROUTE": "true", "AI_MODEL": "sonnet-test", "AI_FAST_MODEL": "haiku-test"}
    for mod in (executor_mod, router_mod):
        monkeypatch.setattr(mod, "get_config_value",
                            lambda *keys, default="", **k: next((cfg[x] for x in keys if x in cfg), default))
    monkeypatch.setattr(router_mod, "get_provider_config", lambda p: {"model": cfg["AI_MODEL"], "api_key": "k", "base_url": ""})
    monkeypatch.setattr(executor_mod, "update_hud_status", lambda *a, **k: None)
    sent = []
    ai = MagicMock(_model="sonnet-test", model="sonnet-test", provider="anthropic", manual_model=None)
    ai.make_tool_request.side_effect = lambda payload, **k: (
        sent.append(payload["model"]), {"content": [{"type": "text", "text": "ok"}]})[1]
    ex = executor_mod.AgentExecutor(ai_client=router_mod.ModelRouter(ai, "anthropic"), database=None,
                                    memory=ConversationMemory(memory_file=tmp_path / "m.json"))
    ex._process_sync("what time is it")
    assert (ex._turn_level, sent) == ("L1", [])
    ex._process_sync("what is a mutex")
    assert (ex._turn_level, sent) == ("L2", ["haiku-test"])
    ex._process_sync("compare these two laptops")
    assert (ex._turn_level, sent) == ("L3", ["haiku-test", "sonnet-test"])


@pytest.mark.parametrize("msg", ["open Chrome and play music", "افتح المتصفح ثم ابحث عن الطقس",
                                 "افتح كروم وابحث عن الطقس", "open a, b", "a; b", "افتح كروم، شغل موسيقى",
                                 "افتح كروم و شغل موسيقى", "اعمل commit وادفع التغييرات",
                                 "لخص الملف واحفظه على سطح المكتب", "اقرأ الملف ولخصه", "افتح التقرير واقرأه",
                                 "ابحث عن الطقس وأخبرني بالنتيجة", "افحص القرص واعرض النتيجة",
                                 "احسب المجموع وأعطني الناتج", "افتح الملف وترجمه للفرنسية", "اختر صورة وحملها"])
def test_compound_true(msg):
    from src.agent.executor import _is_compound
    assert _is_compound(msg)


@pytest.mark.parametrize("msg", ["add 1,000 to it", "set it to 3,5", "كم الوقت الآن", "وردة", "افتح وضع القراءة",
                                 "واحد", "ويندوز", "ما معنى وترجمة الكلمة", "أخبار اليوم وأخبار الرياضة",
                                 "حملة البيع وحملة الشراء", "مشاكل الشاشة وأعطال الطابعة", "كتاب وقلم",
                                 "ما معنى الكلمة وترجمتها", "فاتورة وإقرار ضريبي"])
def test_compound_false(msg):
    from src.agent.executor import _is_compound
    assert not _is_compound(msg)


def test_sticky_packs_do_not_inflate_simple_turn():
    from src.agent.tool_router import ToolRouter
    r = ToolRouter(None)
    r.observe("open the browser tab and write code")
    assert {"browser", "dev_coding"} <= set(r.active_packs)  # sticky payload unchanged
    q = "ما هي عاصمة اليابان؟"
    assert classify_turn(q, active_packs=r.matched_packs(q)) == "L2"
    r.observe(q)
    assert {"browser", "dev_coding"} <= set(r.active_packs)


def test_current_turn_packs_still_escalate():
    from src.agent.tool_router import ToolRouter
    m = ToolRouter.matched_packs("open a browser tab and send a gmail")
    assert len(m) >= 2 and classify_turn("x", active_packs=m) == "L3"
    assert classify_turn("x", active_packs=ToolRouter.matched_packs("write code")) == "L3"


@pytest.mark.parametrize("msg,packs", [
    ("git status", ["dev_coding"]), ("open github", []),
    ("افتح ملف ورد", ["office_docs"]), ("حول الملف للوورد", ["office_docs"]), ("وردة حمراء", []), ("من هو المورد", []),
    ("افتح المكتبة", ["gaming_media"]), ("ما هي أفضل مكتبة بايثون للرسم", []),
])
def test_keyword_packs(msg, packs):
    from src.agent.tool_router import ToolRouter
    assert ToolRouter.matched_packs(msg) == packs
