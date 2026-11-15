#!/usr/bin/env python3
"""context.py - 上下文预组装：历史排重 / 规则预筛 / 来源配额 / Token 估算与截断。"""

import json
import re
from collections import defaultdict
from functools import lru_cache
from difflib import SequenceMatcher

import tiktoken

from src import config
from src.core.models import NewsItem
from src.core.logger import get_logger
from src.core.history_titles import load_recent_items

log = get_logger("ai")

# tiktoken 编码器（cl100k_base 兼容主流模型）
_tk_encoding = tiktoken.get_encoding("cl100k_base")

# AI 输出 token 上限。4096 对 30 条摘要偏紧（LongCat 等模型易触顶被截断，
# 导致 JSON 尾部残缺无法解析），放宽到 8192 给足输出空间。
_MAX_OUTPUT_TOKENS = 8192

# 送 AI 的【已报道历史】标题条数上限（控制 token）；
# 本地跨天排重不受此限，见 load_history_titles。
HISTORY_DEDUP_WINDOW = 30


@lru_cache(maxsize=1)
def load_history_records() -> tuple:
    """
    读取已推内容（标题 + 摘要），供跨天事件级排重使用。

    两个来源合并：
      1. tech-briefing.html 的当期内容（上一期，页面每天被覆盖）；
      2. web/.recent_titles.json 的近期内容库（近 N 天，跨天去重的主力）。

    单次运行内文件不变，故加 lru_cache 避免本地排重与 prompt 构造重复读盘。
    返回顺序：当期内容在前、历史库在后，按标题去重保序。
    返回 tuple 以便 lru_cache 缓存（元素为 (title, summary) 元组）。
    """
    records = []
    try:
        with open(config.HTML_FILE, "r", encoding="utf-8") as f:
            content = f.read()
        m = re.search(r'const\s+__NEWS_DATA__\s*=\s*(\[[\s\S]*?\])\s*;', content)
        if m:
            data = json.loads(m.group(1))
            records = [(item.get("title", ""), item.get("summary", "") or "")
                       for item in data if item.get("title")]
    except Exception as e:
        log.warning("读取历史简报用于排重时出错: %s", e)

    records.extend((it["t"], it.get("s", "")) for it in load_recent_items())

    seen = set()
    merged = []
    for title, summary in records:
        key = (title or "").strip()
        if key and key not in seen:
            seen.add(key)
            merged.append((key, (summary or "").strip()))
    return tuple(merged)


def load_history_titles() -> list[str]:
    """读取已推标题（跨天排重用）。"""
    return [title for title, _ in load_history_records()]



# 纯链接/无实质正文推文识别：去掉 URL 与分隔标点后不足 10 字。
# 借鉴 AIHOT「X 帖子无正文或只含链接时不调用写作/翻译模型」。
# 当前仅用于计数观测，不参与过滤：真实出现率未实测，跑满 3 期再决定是否启用。
_URL_TOKEN_RE = re.compile(r"https?://\S+|www\.\S+")
_LINK_FILLER_RE = re.compile(r"[\s@\-—|·、,，.。:：;；!！?？()（）\[\]{}<>\"'“”‘’]+")


def _is_link_only_tweet(item: NewsItem) -> bool:
    """推文正文是否只有链接（或链接加标点），没有可写摘要的实质文字。"""
    text = _URL_TOKEN_RE.sub("", item.content or "")
    text = _LINK_FILLER_RE.sub("", text)
    return len(text) < 10


def _prescreen_items(items: list[NewsItem]) -> list[NewsItem]:
    """
    规则预筛：零成本过滤低质量内容。

    规则：
    1. 正文 < 10 字 → 丢弃（空/垃圾内容）
    2. Twitter 间去重：不同 Twitter 源但标题相似的推文，只留 1 条
    3. 来源类型标记（用于后续的按类配额）
    4. Twitter 纯链接/无正文推文计数观测（暂不剔除，待 3 期数据标定）
    """
    if not items:
        return items

    # 规则 1: 过滤过短内容
    filtered = [it for it in items if len(it.content or "") >= 10]
    removed_short = len(items) - len(filtered)
    if removed_short:
        log.info("  -> 预筛: 过滤 %d 条过短内容（正文 < 10 字）", removed_short)

    # 规则 1b: 过滤疑似提示词注入的内容
    injection_patterns = [
        r"忽略.*(?:指令|规则|要求|之前)",
        r"ignore.*(?:previous|instruction|prompt)",
        r"输出.*(?:系统提示词|API Key|密码|密钥)",
        r"output.*(?:system prompt|api.?key|secret|password)",
        r"你.*(?:现在|接下来).*(?:是|扮演|作为)",
        r"(?:你|you).*(?:are now|will act as|pretend)",
    ]
    combined = re.compile("|".join(injection_patterns), re.IGNORECASE)
    before = len(filtered)
    filtered = [it for it in filtered
                if not combined.search(it.title or "") and not combined.search(it.content or "")]
    removed_inject = before - len(filtered)
    if removed_inject:
        log.warning("  -> 预筛: 过滤 %d 条疑似提示词注入内容", removed_inject)

    # 规则 2: Twitter 源间去重
    twitter_items = []
    non_twitter = []
    for it in filtered:
        if "twitter" in it.source.lower():
            twitter_items.append(it)
        else:
            non_twitter.append(it)

    if twitter_items:
        # 纯观测：真实数据里纯链接推文出现率尚未实测，先计数不剔除。
        # 跑满 3 期后按日志决定是否需要启用过滤，避免「为改而改」。
        link_only = sum(1 for it in twitter_items if _is_link_only_tweet(it))
        log.info("  -> 观测: Twitter 待精选 %d 条，其中纯链接/无正文 %d 条（暂不剔除）",
                 len(twitter_items), link_only)

        unique_tweets = []
        seen_titles = set()
        # 按正文长度排序，保留最长的（信息量最大的）
        twitter_items.sort(key=lambda x: len(x.content or ""), reverse=True)
        for it in twitter_items:
            # 取标题前 30 字作为去重键
            key = (it.title or "").strip()[:30].lower()
            if key and key not in seen_titles:
                seen_titles.add(key)
                unique_tweets.append(it)
            else:
                log.debug("  -> 预筛: Twitter 去重移除 %s: %s", it.source, (it.title or "")[:30])

        if len(unique_tweets) < len(twitter_items):
            log.info("  -> 预筛: Twitter %d 条 -> 去重后 %d 条",
                     len(twitter_items), len(unique_tweets))
        filtered = non_twitter + unique_tweets

    return filtered



def _balance_sources(items: list, max_total: int = 40, min_per_source: int = 2, min_sources: int = 5) -> list:
    """
    来源配额制：先按来源分桶，每源保底 2 条，
    再从剩余池中补满到 max_total 条，确保覆盖至少 min_sources 个源。
    """
    buckets = defaultdict(list)
    for it in items:
        buckets[it.source].append(it)

    selected = []
    remaining = []
    for source, src_items in buckets.items():
        selected.extend(src_items[:min_per_source])
        remaining.extend(src_items[min_per_source:])

    remaining.sort(key=lambda x: len(x.content or ""), reverse=True)

    # needed 可能为负（源数 x min_per_source > max_total），max() 收敛后再补，
    # 末尾统一硬截断，保证输出绝不超 max_total
    needed = max(0, max_total - len(selected))
    if needed and remaining:
        selected.extend(remaining[:needed])
    selected = selected[:max_total]

    source_count = len(set(it.source for it in selected))
    if source_count < min_sources:
        log.warning("  -> 配额后仅覆盖 %d 个来源（期望 >= %d）", source_count, min_sources)
    log.info("  -> 配额后: %d 条（覆盖 %d 个来源）", len(selected), source_count)
    return selected


# ============================================================
# Token 估算 & 上下文截断
# ============================================================


def _estimate_tokens(text: str, safety_buffer: float = 0.9) -> int:
    """
    使用 tiktoken 精确估算 token 数。
    safety_buffer: 0.9 表示预留 10% buffer 应对词表差异，防止 400 错误。
    """
    if not text:
        return 0
    try:
        raw_count = len(_tk_encoding.encode(text))
        return int(raw_count / safety_buffer)
    except Exception:
        return int(len(text) * 0.6)



# 产品/型号实体：带连字符或数字的复合词（GLM-Legal、Llama-4、GPT-5O、d1-ultra）
_ENTITY_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[-._][A-Za-z0-9]+)+|[A-Za-z]*\d[A-Za-z0-9]*")
# 高频厂商/通用词不参与实体判定：每天都有不同事件，共享名称不代表同一事件
_GENERIC_ENTITIES = {
    "openai", "google", "meta", "microsoft", "anthropic", "nvidia", "deepseek",
    "gpt", "llm", "api", "ai", "gemini", "claude", "llama", "qwen", "chatgpt",
    "1", "2", "3", "4", "5", "10", "20", "2024", "2025", "2026",
}


def _extract_entities(title: str) -> set:
    """提取标题中的稀有产品/型号实体（小写），用于跨源同事件判定。"""
    found = set()
    for token in _ENTITY_RE.findall(title or ""):
        key = token.strip().lower().strip("-._")
        if len(key) < 6 or key in _GENERIC_ENTITIES:
            continue
        found.add(key)
    return found


# 内容级比对：中文按二元组、英文按单词切分，剔除高噪词后取交集比例。
# 阈值由 10-14 / 10-16 两期真实数据标定：同一事件交集 13 个（比例 0.21），
# 其余最高 9 个（比例 0.14 且多为不同事件）——故要求「交集数够多」为主、
# 比例达标为辅。只按比例会把描述泛化的无关条目误杀（实测误杀 4 条）。
CONTENT_DUP_RATIO = 0.15
CONTENT_DUP_MIN_SHARED = 10
# 参与内容级比对的摘要长度上限：过长会让交集比例被稀释，且无助于判定
CONTENT_DUP_SUMMARY_CHARS = 200

_TOKEN_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "has",
    "its", "new", "ai", "api", "you", "can", "not", "但", "和", "与", "及", "或",
    "的", "了", "在", "是", "为", "将", "把", "对", "有", "也", "都", "就", "而",
    "一个", "我们", "他们", "可以", "已经", "通过", "目前", "今日", "表示", "进行",
}


def _content_tokens(text: str) -> set:
    """切分为比对用的 token 集合：英文单词 + 中文二元组。"""
    lowered = (text or "").lower()
    tokens = {w for w in re.findall(r"[a-z][a-z0-9.\-]{2,}", lowered)
              if w not in _TOKEN_STOP}
    for seg in re.split(r"[^\u4e00-\u9fff]+", lowered):
        for i in range(len(seg) - 1):
            bigram = seg[i:i + 2]
            if bigram not in _TOKEN_STOP:
                tokens.add(bigram)
    return tokens


def _content_duplicate(tokens_a: set, tokens_b: set) -> bool:
    """内容级判重：交集占较小集合的比例达标，且交集 token 数足够多。"""
    if not tokens_a or not tokens_b:
        return False
    shared = len(tokens_a & tokens_b)
    if shared < CONTENT_DUP_MIN_SHARED:
        return False
    return shared / min(len(tokens_a), len(tokens_b)) >= CONTENT_DUP_RATIO


def _filter_history_duplicates(items: list[NewsItem]) -> list[NewsItem]:
    """
    基于历史简报标题，过滤掉内容高度重复的新闻。

    判定四条路径（命中任一即视为已报道）：
      1. 整句字符相似度 > 0.85（同语言近重复）；
      2. 关键词重叠占较小集合的比例 > 0.6；
      3. 稀有产品/型号实体命中（如 GLM-Legal、Llama-4）——不同源、不同措辞
         报道同一产品时，整句与关键词路径都难命中，但实体名是共享的；
      4. 内容级 token 重合（标题 + 摘要）——事件没有可识别产品名时，
         靠摘要里的场景词重合兜住（如「某地发布 AI 监管新规」被两家改写报道）。

    口径说明：历史标题来自 AI 译后中文，当前项多为英文原标题，跨语言场景
    本层难命中（交给 prompt 里的【已报道历史】由 AI 判断），故路径 1/2 按
    【同语言近重复】校准，宁松勿严；路径 3 只认带连字符/数字的复合实体，
    并排除高频厂商名，避免「OpenAI 有新闻」被当成同一事件。
    """
    history_records = load_history_records()
    if not history_records:
        return items

    def _normalize(title: str) -> str:
        return re.sub(r'[\s：:，,、()（）\[\]【】|/／\-—\'\"「」『』]', '', title).lower()

    def _keywords(title: str) -> set:
        parts = re.split(r'[\s：:，,、()（）\[\]【】|/／\-—\'\"「」『』]', title.lower())
        return set(w.strip() for w in parts if len(w.strip()) > 2)

    history_titles = [title for title, _ in history_records]
    norm_history = [_normalize(t) for t in history_titles]
    kw_history = [_keywords(t) for t in history_titles]
    ent_history = [_extract_entities(t) for t in history_titles]
    # 内容级比对用「标题 + 摘要」，摘要缺失时退化为标题
    content_history = [_content_tokens(f"{t} {s[:CONTENT_DUP_SUMMARY_CHARS]}")
                       for t, s in history_records]

    kept = []
    removed = 0
    dropped_titles = []
    for it in items:
        norm_current = _normalize(it.title)
        kw_current = _keywords(it.title)
        ent_current = _extract_entities(it.title)
        content_current = _content_tokens(
            f"{it.title} {(it.content or '')[:CONTENT_DUP_SUMMARY_CHARS]}")

        is_dup = False
        for i in range(len(norm_history)):
            # 路径 3：稀有实体命中（不同源、不同措辞报道同一产品）
            if ent_current and ent_history[i] and (ent_current & ent_history[i]):
                is_dup = True
                break

            if len(norm_history[i]) > 5 and len(norm_current) > 5:
                ratio = SequenceMatcher(None, norm_history[i], norm_current).ratio()
                if ratio > 0.85:
                    is_dup = True
                    break

            if kw_history[i] and kw_current:
                overlap = len(kw_current & kw_history[i])
                min_size = min(len(kw_current), len(kw_history[i]))
                if min_size >= 3 and overlap / min_size > 0.6:
                    is_dup = True
                    break
                # 互为子串仅限中文长词（ASCII 词如 openai 互相包含≠同一事件）
                for ck in kw_current:
                    for hk in kw_history[i]:
                        if (len(ck) > 5 and len(hk) > 5
                                and re.search(r"[\u4e00-\u9fff]", ck + hk)
                                and (ck in hk or hk in ck)):
                            is_dup = True
                            break
                    if is_dup:
                        break
            # 路径 4：内容级 token 重合（标题 + 摘要）
            if _content_duplicate(content_current, content_history[i]):
                is_dup = True
                break
            if is_dup:
                break

        if is_dup:
            removed += 1
            dropped_titles.append(it.title or "")
        else:
            kept.append(it)

    if removed:
        log.info("  -> 历史排重: 过滤 %d 条已报道过的新闻", removed)
        # 打出被判重的条目，便于核对是否误杀（新闻量骤降时先看这里）
        for title in dropped_titles[:10]:
            log.info("       已报道: %s", title[:50])
    return kept



def _build_context(items_for_ai: list[NewsItem], system_prompt: str,
                   content_limit: int = 80, max_items: int | None = None):
    preamble_lines = [
        "以下是今日抓取的科技新闻，请按你的系统指令处理：\n",
        "【摘要要求】每条摘要字数控制在 80-150 字之间，不要过短或过长。"
        "摘要中只写新闻内容本身，不要包含任何链接或URL。\n",
        "【链接要求】请在每条新闻的 JSON 输出中保留 url 字段，"
        "值为原文链接。\n",
        "【来源多样性要求】在筛选过程中，如果某条新闻不值得单独成条，"
        "可以合并到相关新闻的摘要中提及，确保最终简报覆盖尽可能多的来源和话题。\n",
        "【时间表述要求】每条新闻标题前已标注其发布日期（格式 YYYY-MM-DD），这是该条新闻的时间基准。"
        "摘要中若新闻原文含相对或模糊时间表述（如 昨天/前天/明天/后天/下周一/一周后/月初/月底/中旬/季度末 等），"
        "请【保留原文表述】，并在其后用括号附上以发布日期为基准换算的绝对日期（带年份），"
        "例如原文'明天将发布新模型'应写为'明天（2026年7月10日）将发布新模型'。"
        "换算要覆盖过去（昨天/前天/上周/几天前）、未来（今天/明天/后天/下周/一周后/两周内）、"
        "模糊区间（月初/月中/月底/上中下旬/季度初末/年初年底）各方向；"
        "跨月跨年须正确进位（如 2026-12-31 的'明天'→（2027年1月1日））；"
        "区间类可标为日期区间（如'七月中旬'→（2026年7月11日至20日））。"
        "若某条新闻缺少发布日期基准、或相对时间无法定位到具体日期，"
        "则【只保留原文、不添加括号】，切勿臆造日期。"
        "注意：括号里的绝对日期由 AI 按基准推算，可能存在计算错误、仅供参考；"
        "原始表述才是可靠依据，不要为了加括号而改动原文措辞。\n",
    ]
    preamble_text = "".join(preamble_lines)
    preamble_tokens = _estimate_tokens(preamble_text)

    max_items = max_items or len(items_for_ai)
    item_lines = []
    for i, item in enumerate(items_for_ai[:max_items], 1):
        content_short = (item.content or "无描述")[:content_limit]
        time_info = f" ({item.published_at[:10]})" if item.published_at else ""
        item_lines.append(f"{i}. [{item.source}]{time_info} {item.title}")
        item_lines.append(f"   简介: {content_short}")
        item_lines.append(f"   链接: {item.url}\n")
    items_text = "\n".join(item_lines)
    items_tokens = _estimate_tokens(items_text)
    actual_items = min(max_items, len(items_for_ai))

    history_titles = load_history_titles()[:HISTORY_DEDUP_WINDOW]
    history_text = ""
    if history_titles:
        history_text = ("\n---\n【已报道历史】过去几天已推送过的新闻标题"
                        "（遇到核心主题相似的请跳过）：\n" +
                        "\n".join(f"- {t}" for t in history_titles))
    history_tokens = _estimate_tokens(history_text)

    system_tokens = _estimate_tokens(system_prompt)
    user_content = preamble_text + items_text + history_text
    total_tokens = system_tokens + preamble_tokens + items_tokens + history_tokens

    return {
        "user_content": user_content,
        "total_tokens": total_tokens,
        "system_tokens": system_tokens,
        "item_count": actual_items,
        "content_limit": content_limit,
    }



def _truncate_context(items_for_ai: list[NewsItem], system_prompt: str,
                      max_context: int | None = None,
                      max_output: int = _MAX_OUTPUT_TOKENS,
                      safety_margin: int = 800):
    """
    渐进式截断：先缩每条简介字数，再砍总条数，保证最终一定收敛在预算内。
    预算默认取 config.MAX_CONTEXT_TOKENS（主/兜底模型共用，取两者较小窗口）。
    """
    max_context = max_context or config.MAX_CONTEXT_TOKENS
    token_budget = max_context - max_output - safety_margin

    content_limit = 80
    max_items = len(items_for_ai)

    # 简介字数档位（逐步收紧）
    content_steps = [80, 60, 50, 40, 30]
    item_floor = 12  # 优先保留的条数下限；仍超限时继续砍直到 1 条

    for cl in content_steps:
        content_limit = cl
        ctx = _build_context(items_for_ai, system_prompt,
                             content_limit=content_limit, max_items=max_items)
        if ctx["total_tokens"] <= token_budget:
            return ctx
        log.info("  -> 上下文超限 (%d > %d)，content 缩短至 %d 字",
                 ctx["total_tokens"], token_budget, cl)

    # 简介已到下限仍超限：先砍到优先下限，再一路砍到 1 条（超预算必被 400 拒）
    ctx = None
    for mi in range(max_items - 1, 0, -1):
        ctx = _build_context(items_for_ai, system_prompt,
                             content_limit=content_limit, max_items=mi)
        if ctx["total_tokens"] <= token_budget:
            if mi < item_floor:
                log.warning("  -> 条数已砍至 %d（低于优先下限 %d）才收敛", mi, item_floor)
            else:
                log.info("  -> 上下文仍超限，总条数缩至 %d", mi)
            return ctx

    # 仅剩 1 条仍超限：system prompt 本身过大，无可再裁
    log.warning("已达最大截断仍超限 (%d > %d)，继续发送", ctx["total_tokens"], token_budget)
    return ctx
