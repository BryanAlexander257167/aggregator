# -*- coding: utf-8 -*-

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import utils
from config.parse import Node
from crawl.models import ChannelResult
from logger import logger
from origin import Origin

from .base import PluginContext, ScriptPlugin, register_plugin

_DATE = re.compile(r"(?<!\d)(\d{4})\s*[-/.\u5e74]\s*(\d{1,2})\s*[-/.\u6708]\s*(\d{1,2})(?!\d)")
_TEXT_URL = re.compile(r"https?://[^\s<>\"']+", re.I)
_MAX_HTML_SIZE = 2 * 1024 * 1024


@dataclass
class _Anchor:
    href: str
    title: str
    text: list[str] = field(default_factory=list)


class _Page(HTMLParser):
    def __init__(self, content: str) -> None:
        super().__init__()
        self.anchors: list[_Anchor] = []
        self.text: list[str] = []
        self._anchor: _Anchor | None = None
        self._hidden = ""
        self.feed(content)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._hidden:
            return
        if tag in {"script", "style", "template"}:
            self._hidden = tag
        elif tag == "a":
            fields = dict(attrs)
            self._anchor = None
            if href := fields.get("href"):
                self._anchor = _Anchor(href, fields.get("title") or "")
                self.anchors.append(self._anchor)

    def handle_endtag(self, tag: str) -> None:
        if self._hidden:
            if tag == self._hidden:
                self._hidden = ""
        elif tag == "a":
            self._anchor = None

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.text.append(data)
            if self._anchor is not None:
                self._anchor.text.append(data)


def _web_url(value: str, base: str = "") -> str:
    try:
        value = value.strip()
        if not value or value.startswith("#") or re.search(r"\s|\\", value):
            return ""
        parts = urlsplit(urljoin(base, value))
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            return ""
        if parts.port == 0:
            return ""
        return parts._replace(fragment="").geturl()
    except ValueError:
        return ""


def _origin(url: str) -> tuple[str, str | None, int]:
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def _article_date(*values: str) -> date | None:
    for value in values:
        for match in _DATE.finditer(value):
            try:
                return date(*map(int, match.groups()))
            except ValueError:
                continue
    return None


@dataclass(frozen=True)
class ArticleSubscriptionsConfig:
    url: str
    article_pattern: re.Pattern[str]
    subscribe_pattern: re.Pattern[str]

    def latest_article(self, content: str) -> str:
        origin = _origin(self.url)
        articles: dict[str, date | None] = {}
        for anchor in _Page(content).anchors:
            url = _web_url(anchor.href, self.url)
            if not url or url == self.url or _origin(url) != origin or not self.article_pattern.fullmatch(url):
                continue
            if articles.get(url) is None:
                articles[url] = _article_date(urlsplit(url).path, anchor.title, " ".join(anchor.text))
        return max(articles, key=lambda url: articles[url] or date.min, default="")

    def subscriptions(self, article: str, content: str) -> list[str]:
        page = _Page(content)
        candidates = [_web_url(anchor.href, article) for anchor in page.anchors]
        for text in page.text:
            for match in _TEXT_URL.finditer(text):
                value = match.group()
                candidates.append(_web_url(value))
                stripped = value.rstrip(".,;!)]\u3002\uff0c\uff09\uff1b")
                if stripped != value and not self.subscribe_pattern.fullmatch(value):
                    candidates.append(_web_url(stripped))
        return list(
            dict.fromkeys(
                url
                for url in candidates
                if url and self.subscribe_pattern.fullmatch(url) and not utils.is_suspicious_url(url)
            )
        )


class ArticleSubscriptionsPlugin(ScriptPlugin[ArticleSubscriptionsConfig]):
    name = "article_subscriptions"

    def parse(self, ctx: PluginContext) -> ArticleSubscriptionsConfig:
        options = Node(ctx.params, self.name).object()
        url = _web_url(options.string("url", required=True, allow_empty=False) or "")
        if not url:
            options.field("url").fail("must be an absolute HTTP(S) URL without credentials")

        patterns: list[re.Pattern[str]] = []
        for key in ("article_pattern", "subscribe_pattern"):
            expression = options.string(key, required=True, allow_empty=False) or ""
            try:
                patterns.append(re.compile(expression))
            except re.error as exc:
                options.field(key).fail(f"is not a valid regex: {exc}")
        return ArticleSubscriptionsConfig(url, *patterns)

    def run(self, config: ArticleSubscriptionsConfig, ctx: PluginContext) -> ChannelResult:
        result = ChannelResult()
        task = ctx.crawl.task.merge(ctx.task)
        if not task.push_to:
            logger.warning("[ArticleSubscriptions] configure task.push_to before crawling")
            return result

        listing = utils.http_get(config.url, retry=2, max_size=_MAX_HTML_SIZE)
        latest = config.latest_article(listing)
        if not latest:
            logger.warning(f"[ArticleSubscriptions] no matching article on {utils.hide(config.url)}")
            return result

        content = utils.http_get(latest, retry=2, max_size=_MAX_HTML_SIZE)
        subscriptions = config.subscriptions(latest, content)
        if not subscriptions:
            logger.warning(f"[ArticleSubscriptions] no matching subscription in {utils.hide(latest)}")
            return result

        for url in subscriptions:
            result.add_subscribe(
                url, Origin.PAGE.name, task=task, skip_cache=True, allow_nonstandard=True, discovered=True
            )
        logger.info(f"[ArticleSubscriptions] discovered {len(subscriptions)} subscriptions in {utils.hide(latest)}")
        return result


register_plugin(ArticleSubscriptionsPlugin())
