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
    ("hi", {"history_depth": 17}, "L3"),
    ("hi", {"history_depth": 16}, "L2"),
])
def test_classify(msg, kw, want):
    assert classify_turn(msg, **kw) == want
