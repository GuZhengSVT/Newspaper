"""Fetch configured sources once and pass compact, traceable evidence cards to the editor."""
import asyncio
from datetime import datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import re
from urllib.parse import urldefrag, urljoin, urlsplit
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import httpx

from .storage import atomic_json


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.link = None
        self.tag = ''
        self.links, self.parts, self.title = [], [], []
        self.date = ''

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in {'script', 'style', 'nav', 'footer', 'header', 'noscript', 'svg'}:
            self.hidden += 1
        if not self.hidden:
            if tag == 'a':
                self.link = [a.get('href') or '', []]
            if tag in {'p', 'h1', 'h2', 'title', 'time', 'article'}:
                self.tag = tag
            if tag == 'meta' and (a.get('property') or a.get('name') or '').lower() in {
                'article:published_time', 'datepublished', 'pubdate', 'publishdate', 'datepublishedtime'}:
                self.date = a.get('content') or self.date

    def handle_endtag(self, tag):
        if tag in {'script', 'style', 'nav', 'footer', 'header', 'noscript', 'svg'}:
            self.hidden = max(0, self.hidden - 1)
        if tag == 'a' and self.link:
            self.links.append((self.link[0], ' '.join(self.link[1]).strip()))
            self.link = None
        if tag == self.tag:
            self.tag = ''

    def handle_data(self, text):
        if self.hidden or not (text := ' '.join(text.split())):
            return
        if self.link:
            self.link[1].append(text)
        if self.tag == 'title':
            self.title.append(text)
        elif self.tag:
            self.parts.append(text)


def timestamp(raw, zone):
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        try:
            moment = parsedate_to_datetime(raw)
        except (ValueError, TypeError, OverflowError):
            return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=ZoneInfo(zone)) if zone else None
    return moment


def public_link(base, href):
    url = urldefrag(urljoin(base, href))[0]
    p = urlsplit(url)
    return url if p.scheme in {'http', 'https'} and p.hostname and not p.username and not p.password else None


def entries(text, base, source):
    kind = source.get('kind', 'index')
    if kind == 'page':
        return [(base, '', '')]
    if kind == 'rss':
        root = ET.fromstring(text)
        found = []
        for node in root.iter():
            if node.tag.split('}')[-1] not in {'item', 'entry'}:
                continue
            fields = {e.tag.split('}')[-1]: e.text or '' for e in node}
            link = next((e.get('href') for e in node if e.tag.split('}')[-1] == 'link'
                         and e.get('rel', 'alternate') == 'alternate' and e.get('href')), fields.get('link'))
            if link and (url := public_link(base, link)):
                found.append((url, fields.get('title', ''), fields.get('published') or fields.get('pubDate')
                              or fields.get('date') or fields.get('updated', '')))
        return found
    page = Page()
    page.feed(text)
    pattern = source.get('link_pattern')
    result = []
    for href, title in page.links:
        url = public_link(base, href)
        if not url or url == base or urlsplit(url).hostname != urlsplit(base).hostname:
            continue
        if pattern and not re.search(pattern, url):
            continue
        if not pattern and (len(title) < 8 or len(urlsplit(url).path.strip('/')) < 10):
            continue
        result.append((url, title, ''))
    return result


class Collector:
    def __init__(self, client, models, cache, zones):
        self.client, self.models, self.cache, self.zones = client, models, cache, zones
        self.slots = asyncio.Semaphore(16)
        self.pages = {}

    async def fetch(self, url):
        if url not in self.pages:
            self.pages[url] = asyncio.create_task(self._fetch(url))
        return await self.pages[url]

    async def _fetch(self, url):
        async with self.slots:
            try:
                async with asyncio.timeout(16), self.client.stream('GET', url, follow_redirects=True,
                        headers={'User-Agent': 'Mozilla/5.0 (compatible; Newspaper/1.0; RSS reader)'}) as response:
                    response.raise_for_status()
                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        chunks.append(chunk)
                        size += len(chunk)
                        if size >= 1_000_000:
                            break
                    data = b''.join(chunks)
                    encoding = response.charset_encoding or 'utf-8'
                    return str(response.url), data.decode(encoding, errors='replace')
            except (httpx.HTTPError, TimeoutError, LookupError, ValueError):
                return url, ''

    async def collect(self, issues, directory):
        assignments = {}
        for issue in issues:
            for section in issue['sections']:
                for source in section.get('sources', []):
                    if source.get('enabled', True):
                        identity = (source['url'], source.get('kind', 'index'), source.get('link_pattern', ''))
                        assignments.setdefault(identity, (source, []))[1].append((section['id'], issue['window']))

        async def discover(source, destinations):
            url, body = await self.fetch(source['url'])
            try:
                links = entries(body, url, source) if body else []
            except (ET.ParseError, ValueError):
                links = []
            selected = {}
            for sid, window in destinations:
                count = 0
                seen = set()
                for link, title, raw in links:
                    when = timestamp(raw, self.zones.get(urlsplit(link).hostname))
                    if when and not datetime.fromisoformat(window['window_start']) < when <= datetime.fromisoformat(window['window_end']):
                        continue
                    if link in seen:
                        continue
                    seen.add(link)
                    selected.setdefault(link, (title, raw, []))[2].append((sid, window))
                    count += 1
                    if count >= 3:
                        break
            return source['url'], bool(body and links), selected

        discovered = await asyncio.gather(*(discover(*pair) for pair in assignments.values()))
        targets, unavailable = {}, []
        for url, ok, links in discovered:
            if not ok:
                unavailable.append(url)
            for link, (title, raw, scopes) in links.items():
                targets.setdefault(link, (title, raw, []))[2].extend(scopes)

        board_slots = asyncio.Semaphore(4)

        async def summarize(link, title, raw, scopes):
            url, body = await self.fetch(link)
            page = Page()
            page.feed(body)
            excerpt = '\n'.join(page.parts)[:5500]
            if len(excerpt) < 70:
                return None
            date = page.date or raw
            when = timestamp(date, self.zones.get(urlsplit(url).hostname))
            sections = sorted({sid for sid, w in scopes if not when or
                               datetime.fromisoformat(w['window_start']) < when <= datetime.fromisoformat(w['window_end'])})
            if not sections:
                return None
            data = {'url': url, 'title': ' '.join(page.title) or title, 'published': date, 'body': excerpt}
            async with board_slots:
                result = await self.models.cached(self.cache, 'summarize', data, 1100)
            quotes = [q for q in (result.get('quotes') or []) if isinstance(q, str) and q.strip() and q in excerpt][:3]
            if result.get('skip') or not quotes or not isinstance(result.get('summary'), str):
                return None
            return {'url': url, 'title': str(result.get('title') or title)[:180], 'date': date or result.get('date_note'),
                    'sections': sections, 'summary': result['summary'][:360], 'quotes': [q[:260] for q in quotes]}

        cards = await asyncio.gather(*(summarize(url, *item) for url, item in targets.items()))
        output = {'sources_checked': len(assignments), 'unavailable': unavailable, 'articles_fetched': len(targets),
                  'cards': [c for c in cards if c]}
        atomic_json(directory / 'candidates.json', output)
        return output
