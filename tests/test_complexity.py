import pytest

from src.agent.complexity import classify_turn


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
    ("hi", {"history_depth": 20}, "L2"),  # a normal 20-message rolling window is not heavy
])
def test_classify(msg, kw, want):
    assert classify_turn(msg, **kw) == want


@pytest.mark.parametrize("msg", ["open Chrome and play music", "افتح المتصفح ثم ابحث عن الطقس",
                                 "افتح كروم وابحث عن الطقس", "open a, b", "a; b", "افتح كروم، شغل موسيقى",
                                 "افتح كروم و شغل موسيقى"])
def test_compound_true(msg):
    from src.agent.executor import _is_compound
    assert _is_compound(msg)


@pytest.mark.parametrize("msg", ["add 1,000 to it", "set it to 3,5", "كم الوقت الآن", "وردة", "افتح وضع القراءة",
                                 "واحد", "ويندوز"])
def test_compound_false(msg):
    from src.agent.executor import _is_compound
    assert not _is_compound(msg)
