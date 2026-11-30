"""正文/简讯拆分与简讯降级测试。"""
from src.analysis import summarize as S


def _item(title, score, category="行业动态", analysis=""):
    return {"title": title, "score": score, "category": category,
            "summary": f"{title}的摘要内容。第二句。",
            "analysis": analysis, "link": f"https://e.com/{title}"}


def test_split_prefers_other_category_when_over_limit():
    """正文满额后，「其他动态」优先让出名额给待展示区的非其他动态条目。"""
    items = [_item(f"热点{i}", 4.0 - i * 0.1) for i in range(18)]
    items.append(_item("杂项A", 4.5, "其他动态"))
    items.append(_item("杂项B", 4.4, "其他动态"))
    items.append(_item("备选C", 2.0))
    items.append(_item("备选D", 1.9))

    display, rest = S.split_display_items(items, limit=18)
    assert len(display) == 18
    titles = [it["title"] for it in display]
    assert "杂项A" not in titles and "杂项B" not in titles
    assert all(it["category"] != "其他动态" for it in display)
    assert {it["title"] for it in rest} >= {"杂项A", "杂项B"}


def test_split_keeps_other_category_when_no_replacement():
    """待展示区没有非其他动态可替补时，保留原有条目而不是硬挤出。"""
    items = [_item(f"热点{i}", 4.0 - i * 0.1) for i in range(18)]
    items.append(_item("杂项", 1.0, "其他动态"))
    display, rest = S.split_display_items(items, limit=18)
    assert len(display) == 18 and len(rest) == 1
    assert "杂项" in [it["title"] for it in rest]


def test_split_orders_by_score():
    items = [_item("低", 1.0), _item("高", 4.8), _item("中", 3.0)]
    display, rest = S.split_display_items(items, limit=2)
    assert [it["title"] for it in display] == ["高", "中"]
    assert [it["title"] for it in rest] == ["低"]


def test_split_under_limit_returns_all_in_body():
    """条目数未超上限时全部进正文，不产生待展示区。"""
    items = [_item(f"n{i}", 4.0 - i * 0.1) for i in range(15)]
    display, rest = S.split_display_items(items)
    assert len(display) == 15 and rest == []


def test_overflow_enabled_only_above_limit():
    assert not S.overflow_enabled(13)
    assert not S.overflow_enabled(18)
    assert S.overflow_enabled(19)
    assert not S.overflow_enabled(18, limit=18)
    assert S.overflow_enabled(19, limit=18)


def test_split_for_briefing_under_limit_skips_demotion():
    """不足上限时即使命中续报标注，也不得移入简讯。"""
    items = [_item(f"新闻{i}", 4.0) for i in range(13)]
    items.append(_item("进展：某事件出现新进展", 3.9))
    display, rest = S.split_for_briefing(items, history_items=[{"t": "某事件"}])
    assert len(display) == 14 and rest == []


def test_split_for_briefing_over_limit_demotes_and_backfills(monkeypatch):
    """超过上限时续报条转简讯，并从待展示区补足正文。"""
    monkeypatch.setattr("src.config.API_KEY", "")
    items = [_item(f"新闻{i}", 4.0 - i * 0.01) for i in range(20)]
    items[0] = _item("进展：某事件出现新进展", 4.9)
    display, rest = S.split_for_briefing(items, history_items=[])
    assert len(display) == 18
    assert len(rest) == 2
    assert any(x["title"].startswith("进展：") for x in rest)


def test_build_briefs_uses_analysis():
    items = [_item("甲", 1.0, analysis="这项改动把推理成本压到三分之一。")]
    briefs = S.build_briefs(items)
    assert briefs[0]["brief"] == "这项改动把推理成本压到三分之一。"
    assert briefs[0]["title"] == "甲"
    assert briefs[0]["link"] == "https://e.com/甲"


def test_build_briefs_falls_back_to_summary_without_truncation():
    long_summary = "第一句。" + "补充信息" * 30
    items = [{"title": "乙", "score": 1.0, "summary": long_summary,
              "analysis": "", "link": "https://e.com/乙"}]
    briefs = S.build_briefs(items)
    assert briefs[0]["brief"] == long_summary


def test_build_briefs_caps_item_count():
    items = [_item(f"n{i}", 1.0) for i in range(40)]
    briefs = S.build_briefs(items, max_items=24)
    assert len(briefs) == 24


def test_build_briefs_empty_input():
    assert S.build_briefs([]) == []
