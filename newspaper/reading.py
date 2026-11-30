"""Reader-facing views shared by HTML and Markdown; evidence stays in report JSON."""
from __future__ import annotations

from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .config import TZ

EVIDENCE_LABELS = {
    'official_statement': '官方陈述',
    'single_source': '单一来源报道',
    'corroborated': '独立多源核实',
}

SOURCE_NAMES = {
    'prtimes.jp': 'PR TIMES', 'xinhuanet.com': '新华社', 'news.cn': '新华社',
    'gov.cn': '中国政府网', 'cas.cn': '中国科学院', 'nature.com': 'Nature',
    'science.org': 'Science', 'arxiv.org': 'arXiv', 'nasa.gov': 'NASA',
    'esa.int': '欧洲航天局', 'deepseek.com': 'DeepSeek', 'anthropic.com': 'Anthropic',
    'reuters.com': '路透社', 'apnews.com': '美联社', 'store.steampowered.com': 'Steam',
}


def source_label(url: str) -> str:
    host = (urlsplit(url).hostname or '').removeprefix('www.')
    for domain, label in SOURCE_NAMES.items():
        if host == domain or host.endswith('.' + domain):
            return label
    return host


def display_time(value: str, pattern: str = '%m月%d日 %H:%M', timezone=TZ) -> str:
    moment = datetime.fromisoformat(value)
    return moment.astimezone(timezone).strftime(pattern)


def prior_article_links(article: dict, documents: dict | None) -> list[dict]:
    links = []
    for link in article.get('event_links', []):
        prior = (documents or {}).get(link['edition'])
        if prior is None:
            continue
        prefix = prior.get('edition', 'daily')
        for section_index, section in enumerate(prior.get('sections', []), 1):
            for article_index, old in enumerate(section['articles'], 1):
                if old['event_key'] != link['event_key']:
                    continue
                anchor = f'{prefix}-s{section_index}-a{article_index}'
                links.append({'url': '/daily/' + link['edition'] + '/#' + anchor,
                              'label': '此前报道' if link['kind']=='progress' else '相关报道',
                              'title': old['title']})
    return links


def archived_paragraph_pairs(sentences: list[dict], paragraphs: list[str]) -> list[dict]:
    """Render already published sentence pairs using their Chinese paragraph boundaries."""
    pairs = iter(sentences)
    result = []
    for paragraph in paragraphs:
        target = ''.join(paragraph.split())
        chinese = ''
        english = []
        while chinese != target:
            pair = next(pairs, None)
            if pair is None:
                return []
            chinese += ''.join(pair['zh'].split())
            english.append(pair['en'])
            if not target.startswith(chinese):
                return []
        result.append({'zh': paragraph, 'en': ' '.join(english)})
    return result


def report_view(doc: dict, key: str, settings=None, *, documents: dict | None = None) -> dict:
    timezone=ZoneInfo(settings.values.get('project',{}).get('timezone',TZ.key)) if settings else TZ
    sources = {s['id']: s for s in doc.get('sources', [])}
    prefix = doc.get('edition', 'daily')
    sections = []
    for si, section in enumerate(doc.get('sections', []), 1):
        if not section['articles']:
            continue
        articles = []
        for ai, article in enumerate(section['articles'], 1):
            references = {}
            for fact in article['facts']:
                for evidence in fact['evidence']:
                    source = sources[evidence['source_id']]
                    references.setdefault(source['url'], {
                        'url': source['url'], 'label': source_label(source['url']), 'title': source['title'],
                    })
            if doc.get('schema_version') == 3:
                paragraphs = [fact['text'] for fact in article['facts']]
                bilingual = [{'zh': zh, 'en': en} for zh, en in
                             zip(paragraphs, article['bilingual']['paragraphs'])]
            else:
                paragraphs = list(dict.fromkeys(f['text'].strip() for f in article['facts'] if f['text'].strip()))
                limit=6 if section['id']=='science' else 4 if article.get('importance')=='重大' else 3
                fmt=next((s.get('format',{}) for s in settings.sections if s['id']==section['id']),{}) if settings else {}
                limit=fmt.get('max_major_paragraphs' if article.get('importance')=='重大' else 'max_paragraphs',limit)
                if len(paragraphs)>limit:
                    size=(len(paragraphs)+limit-1)//limit
                    paragraphs=[' '.join(paragraphs[i:i+size]) for i in range(0,len(paragraphs),size)]
                paragraphs=paragraphs or [article['summary']]
                bilingual = archived_paragraph_pairs(article['bilingual']['sentences'], paragraphs) if article.get('bilingual') else []
            modes = {f.get('verification', article.get('verification')) for f in article['facts']
                     if f.get('kind', 'fact') == 'fact'}
            if not modes:
                modes = {article.get('verification')}
            articles.append({**article, 'evidence_labels': [label for mode, label in EVIDENCE_LABELS.items() if mode in modes],
                'prior_articles': prior_article_links(article, documents), 'anchor': f'{prefix}-s{si}-a{ai}',
                'paragraphs': paragraphs, 'bilingual_paragraphs': bilingual,
                'references': list(references.values()),
                'time': display_time(article['published_at'],timezone=timezone)})
        sections.append({'id':section['id'],'name': section['name'], 'anchor': f'{prefix}-s{si}', 'articles': articles})
    return {'key': key, 'date': doc['date'], 'title': doc['title'], 'sections': sections,
            'count': sum(len(s['articles']) for s in sections),
            'window': (display_time(doc['window_start'],timezone=timezone) + ' — ' + display_time(doc['window_end'],timezone=timezone))
                      if doc.get('window_start') else ''}
