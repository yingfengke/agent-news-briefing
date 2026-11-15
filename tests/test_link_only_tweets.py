"""纯链接/无实质正文推文的识别与观测测试（当前只计数、不剔除）。"""
from src.analysis.context import _prescreen_items, _is_link_only_tweet
from src.core.models import NewsItem


def _tweet(i, content, title=None):
    return NewsItem(
        id=str(i), title=title or f"推文{i}", content=content,
        url=f"https://x.com/tester/status/{i}", source="Twitter @tester",
        lang="en", source_type="rss", crawled_at="",
    )


def _article(i, content):
    return NewsItem(
        id=f"a{i}", title=f"普通新闻{i}", content=content,
        url=f"https://example.com/{i}", source="TechCrunch AI",
        lang="en", source_type="rss", crawled_at="",
    )


def test_link_only_tweets_not_removed_yet():
    """当前只观测不剔除：真实出现率未实测，行为不能先变。"""
    items = [
        _tweet(1, "https://t.co/abc123"),
        _tweet(2, "https://t.co/def456  https://t.co/ghi789"),
        _tweet(3, "RT @someone: https://t.co/xyz"),
        _tweet(4, "New model released today with open weights and a full technical report"),
    ]
    out = _prescreen_items(items)
    assert {it.title for it in out} == {"推文1", "推文2", "推文3", "推文4"}


def test_tweet_with_link_and_text_kept():
    items = [_tweet(1, "Released the new eval suite, results here https://t.co/abc123")]
    out = _prescreen_items(items)
    assert len(out) == 1
    assert out[0].title == "推文1"


def test_non_twitter_link_only_content_kept():
    """规则只作用于推文，普通 RSS 源的短摘要不能被误杀。"""
    items = [_article(1, "https://example.com/full-article-link")]
    out = _prescreen_items(items)
    assert len(out) == 1
    assert out[0].title == "普通新闻1"


def test_is_link_only_tweet_boundaries():
    assert _is_link_only_tweet(_tweet(1, "https://t.co/a"))
    assert _is_link_only_tweet(_tweet(2, "https://t.co/a ..."))
    assert _is_link_only_tweet(_tweet(3, ""))
    assert not _is_link_only_tweet(
        _tweet(4, "We open sourced the agent runtime today https://t.co/b"))


def test_observation_does_not_change_twitter_dedup():
    """观测不干预既有去重：同标题推文仍按正文长度保留最完整的一条。"""
    items = [
        _tweet(1, "https://t.co/a", title="同一条推文标题"),
        _tweet(2, "同一条推文标题的完整内容，包含模型发布细节与技术说明",
               title="同一条推文标题"),
    ]
    out = _prescreen_items(items)
    assert len(out) == 1
    assert out[0].content.startswith("同一条推文标题的完整内容")
