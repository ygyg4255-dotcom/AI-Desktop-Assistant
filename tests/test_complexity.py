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
    ("من هو المحلل السياسي", {}, "L2"),
    ("hi", {"history_depth": 20}, "L2"),  # a normal 20-message rolling window is not heavy
])
def test_classify(msg, kw, want):
    assert classify_turn(msg, **kw) == want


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
