"""summarize.py - 正文与简讯的拆分，以及简讯降级。

设计：模型输出多少条就保留多少条，不做丢弃式截断。
  1. 正文展示条数有上限（config.MAX_NEWS_ITEMS）；
  2. 只有条目数超过上限时才启动分流：超出部分按「其他动态先让位」规则
     挤出正文，再经同型号/同事件配额与跨期冷却调整；
  3. 未进正文的条目降级为「标题 + 分析」简讯：直接复用正文卡片的
     analysis 段落，不做字数截断，也不调用模型。

条目数未超过上限时不产生简讯，避免正文被配额/冷却规则抽走。
"""
from src import config
from src.core.logger import get_logger
from src.core.entities import primary_key

log = get_logger("analysis.summarize")

OTHER_CATEGORY = "其他动态"
# 同一产品/型号在正文最多保留条数；超出部分转入简讯（不删除）
SAME_EVENT_MAX_IN_BODY = 2


def overflow_enabled(total: int, limit: int | None = None) -> bool:
    """条目数超过正文上限时才需要分流与降级。

    未超过上限时 split_display_items 已返回「全部入正文、无待展示区」，
    若仍执行冷却/配额，会把正文条目移入简讯且无处补位，出现「不足上限
    也有更多要闻」。
    """
    limit = config.MAX_NEWS_ITEMS if limit is None else limit
    return total > limit


def _score(item) -> float:
    try:
        return float(item.get("score") or 0)
    except (TypeError, ValueError):
        return 0.0


def split_display_items(items: list[dict], limit: int | None = None):
    """把条目拆成「正文」与「简讯」两部分。

    正文按评分降序取前 limit 条；若正文中混入了「其他动态」，用待展示区
    里分数最高的非其他动态条目替换，直到正文不再含其他动态或待展示区
    没有可替换项。「其他动态」是被优先挤出正文的那一类。

    返回 (display, rest)，两者都按评分降序。
    """
    limit = config.MAX_NEWS_ITEMS if limit is None else limit
    ordered = sorted(items, key=_score, reverse=True)
    if len(ordered) <= limit:
        return ordered, []

    display = ordered[:limit]
    rest = ordered[limit:]

    idx = len(display) - 1
    while idx >= 0:
        if (display[idx].get("category") or "") != OTHER_CATEGORY:
            idx -= 1
            continue
        candidate = next((k for k, c in enumerate(rest)
                          if (c.get("category") or "") != OTHER_CATEGORY), None)
        if candidate is None:
            break
        display[idx], rest[candidate] = rest[candidate], display[idx]
        idx -= 1

    display.sort(key=_score, reverse=True)
    rest.sort(key=_score, reverse=True)
    return display, rest


def apply_entity_quota(display: list[dict], rest: list[dict],
                       limit: int = SAME_EVENT_MAX_IN_BODY):
    """同一产品/型号在正文最多保留 limit 条，其余下移到简讯。

    提示词只能降低同事件重复的概率，这里做代码级兜底：
    标题里能提取出同一型号（V4.1-Flash-1017 与 V4.1 Flash 1017 归一化后相同）
    的条目，超出配额的按原顺序移出正文，空出的名额从待展示区补入其他条目，
    尽量保持正文条数不变。只调整展示位置，不删除任何内容。
    """
    if len(display) <= limit:
        return display, rest

    counts: dict[str, int] = {}
    kept: list[dict] = []
    overflow: list[dict] = []

    for item in display:
        key = primary_key(item.get("title") or "")
        if key and counts.get(key, 0) >= limit:
            overflow.append(item)
            continue
        if key:
            counts[key] = counts.get(key, 0) + 1
        kept.append(item)

    if not overflow:
        return display, rest

    target = len(display)
    remaining: list[dict] = []
    for item in rest:
        key = primary_key(item.get("title") or "")
        if len(kept) < target and not (key and counts.get(key, 0) >= limit):
            kept.append(item)
            if key:
                counts[key] = counts.get(key, 0) + 1
        else:
            remaining.append(item)

    kept.sort(key=_score, reverse=True)
    overflow.extend(remaining)
    overflow.sort(key=_score, reverse=True)
    return kept, overflow


def split_for_briefing(items: list[dict], history_items=None,
                       source_counts=None):
    """按正文上限拆分正文与简讯；未超上限时不触发任何降级。

    超上限时才依次执行跨期冷却、同型号配额、同事件配额。各步骤失败
    都退回上一步结果，不阻断简报生成；未超上限时冷却/配额一律不跑，
    避免正文条目被抽走却无处补位。
    """
    display, rest = split_display_items(items)
    if not overflow_enabled(len(items)):
        return display, rest

    try:
        from src.analysis.event_cooldown import apply_event_cooldown
        display, rest = apply_event_cooldown(
            display, rest, history_items=history_items,
            source_counts=source_counts)
    except Exception as e:
        log.warning("  事件冷却跳过: %s", e)

    display, rest = apply_entity_quota(display, rest)

    try:
        from src.analysis.event_cluster import apply_event_quota
        display, rest = apply_event_quota(display, rest)
    except Exception as e:
        log.warning("  事件簇配额跳过: %s", e)
    return display, rest


def _brief_text(item: dict) -> str:
    """简讯正文：优先复用正文卡片的 analysis 段落。

    analysis 在卡片里是独立的「分析」段落，渲染方式与 summary 不同，
    内容比摘要更凝练；缺失时退回摘要全文，不做字数截断。
    """
    analysis = (item.get("analysis") or "").strip()
    if analysis:
        return analysis
    return (item.get("summary") or item.get("content") or "").strip()


def build_briefs(items: list[dict], max_items: int | None = None) -> list[dict]:
    """把未进正文的条目降级为「标题 + 分析」简讯。

    返回 [{"title", "brief", "link"}]。不再调用模型、不再按字数截断：
    正文卡片已有 analysis 时直接复用，降级结果比摘要截断更完整。
    """
    if not items:
        return []

    cap = config.BRIEF_MAX_ITEMS if max_items is None else max_items
    return [{
        "title": (it.get("title") or "").strip(),
        "brief": _brief_text(it),
        "link": (it.get("link") or it.get("url") or "").strip(),
    } for it in items[:cap]]
