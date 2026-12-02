"""Board tool implementations. Keep translations and source texts out of the DSH transcript."""
import asyncio
import hmac
import json
from datetime import datetime
from urllib.parse import urlsplit

from .model_calls import fingerprint
from .model_status import ModelRelayUnavailable
from .storage import atomic_json


class FormatError(ValueError):
    pass


def required(obj, key):
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise FormatError(f'{key} 必须是非空字符串')
    return value.strip()


def array(obj, key):
    value = obj.get(key)
    if not isinstance(value, list) or not value:
        raise FormatError(f'{key} 必须是非空数组')
    return value


def check_translation(value, count):
    if not isinstance(value, dict):
        raise FormatError('bilingual 必须是对象')
    required(value, 'title_en')
    parts = array(value, 'paragraphs')
    if len(parts) != count or not all(isinstance(x, str) and x.strip() for x in parts):
        raise FormatError(f'英文 paragraphs 必须有 {count} 个同序非空段落')


def normalized(text):
    return ' '.join(text.split())


class BoardEditor:
    def __init__(self, issues, models, folder, cache, cards, token):
        self.issues = {i['key']: i for i in issues}
        self.models, self.folder, self.cache, self.token = models, folder, cache, token
        self.cards = {c['url']: c for c in cards}
        self.originals = {c['url']: '\n'.join(c['quotes']) for c in cards}
        self.articles, self.finished, self.bad_translations = {}, {}, {}
        for path in (folder / 'reviewed').glob('*.json'):
            saved = json.loads(path.read_text())
            self.articles[tuple(saved['key'])] = saved['article']
        for path in (folder / 'sources').glob('*.json'):
            saved = json.loads(path.read_text())
            self.originals.update(saved)
        self.searched = (folder / 'search.json').is_file()
        self.clients = set()
        sections = len({s['id'] for i in issues for s in i['sections']})
        self.limits = {'search_news': min(12, sections + 2), 'read_original': max(6, sections * 3)}
        counter_file = folder / 'research-counts.json'
        self.counts = json.loads(counter_file.read_text()) if counter_file.exists() else {}

    async def connection(self, reader, writer):
        task = asyncio.current_task()
        self.clients.add(task)
        try:
            data = json.loads(await reader.readline())
            if not hmac.compare_digest(data['token'], self.token):
                return
            action, args = data['action'], data['args']
            if action == 'reserve':
                tool = args['tool']
                limit = self.limits[tool]
                count = self.counts.get(tool, 0)
                if count < limit:
                    self.counts[tool] = count + 1
                    atomic_json(self.folder / 'research-counts.json', self.counts)
                result = {'allowed': count < limit, 'remaining': max(0, limit - count - 1)}
            elif action == 'source':
                original = {url: args['text'] for url in (args['url'], args['final_url'])}
                self.originals.update(original)
                atomic_json(self.folder / 'sources' / (fingerprint(args['url']) + '.json'), original)
                url = args['final_url']
                text = args['text']
                if term := args.get('passage'):
                    ix = text.casefold().find(term.casefold())
                    result = {'url': url, 'passage': text[max(0,ix-160):ix+len(term)+280] if ix >= 0 else ''}
                elif url in self.cards:
                    result = self.cards[url]
                else:
                    data = {'url': url, 'body': text[:5500]}
                    card = await self.models.cached(self.cache, 'summarize', data, 1100)
                    quotes = [q[:260] for q in (card.get('quotes') or []) if isinstance(q, str) and q and q in text][:3]
                    result = {'url': url, 'title': str(card.get('title') or '')[:160],
                              'summary': str(card.get('summary') or '')[:360], 'quotes': quotes,
                              'date': card.get('date_note')}
                    if not quotes:
                        result['passage'] = text[:560]
                    self.cards[url] = result
            elif action == 'searched':
                self.searched = True
                atomic_json(self.folder / 'search.json', {'searched': True})
                result = {'ok': True}
            elif action == 'translate_article':
                result = await self.article(args)
            elif action == 'finish_issue':
                result = self.finish(args)
            else:
                raise FormatError('未知命令')
        except ModelRelayUnavailable:
            result = {'error': '模型连接失败，本轮已停止'}
        except (FormatError, KeyError, TypeError, ValueError, AttributeError, RuntimeError) as exc:
            result = {'error': str(exc)[:350] if isinstance(exc, (FormatError, RuntimeError)) else
                      f'字段类型或键名有误 ({type(exc).__name__})，请检查提交内容'}
        finally:
            try:
                if 'result' in locals():
                    writer.write((json.dumps(result, ensure_ascii=False) + '\n').encode())
                    await writer.drain()
            finally:
                writer.close()
                self.clients.discard(task)

    async def article(self, args):
        key, sid, article = args['issue'], args['section'], args['article']
        issue = self.issues[key]
        section = next((s for s in issue['sections'] if s['id'] == sid), None)
        if not section:
            raise FormatError('栏目不在本刊排期')
        article = dict(article)
        event = required(article, 'event_key')
        identity = (key, sid, event)
        for field in ('title', 'summary', 'published_at', 'importance', 'reliability', 'verification'):
            required(article, field)
        try:
            stamp = datetime.fromisoformat(article['published_at'])
        except ValueError:
            raise FormatError(f'{event} 的 published_at 需要带时区的 ISO 8601 时间') from None
        window = issue['window']
        if stamp.tzinfo is None or not datetime.fromisoformat(window['window_start']) < stamp <= datetime.fromisoformat(window['window_end']):
            raise FormatError(f'{event} 的披露时间须带时区并落在本刊窗口')
        rules = section.get('filter', {})
        for field, default in [('importance', ['重要', '重大']), ('reliability', ['A', 'B'])]:
            if article[field] not in rules.get(field, default):
                raise FormatError(f'{event} 的 {field} 不符合栏目要求')
        if article['verification'] not in {'official_statement', 'single_source', 'corroborated'}:
            raise FormatError('verification 无效')
        if type(article.setdefault('follow_up', False)) is not bool:
            raise FormatError('follow_up 应为布尔值')
        article.setdefault('new_facts', '')
        if article['follow_up']:
            required(article, 'new_facts')
        paras, urls = [], set()
        for ix, fact in enumerate(array(article, 'facts'), 1):
            paras.append(required(fact, 'text'))
            for ref in array(fact, 'evidence'):
                url, quote = required(ref, 'url'), required(ref, 'quote')
                required(ref, 'title')
                if url not in self.originals or normalized(quote) not in normalized(self.originals[url]):
                    raise FormatError(f'{event} 第 {ix} 段的 quote 和所填 URL 原文不匹配，请复用卡片引文或读取原文')
                urls.add(url)
        if img := article.get('image'):
            if (img.get('source_url') not in urls or urlsplit(required(img, 'url')).scheme != 'https'
                    or not required(img, 'caption')):
                raise FormatError('image 需要 HTTPS 原图、所引原文和图注')
        major = article['importance'] == '重大'
        fmt = section.get('format', {})
        length = fmt.get('max_major_characters' if major else 'max_characters',
                         1100 if sid == 'science' else 650 if major else 420)
        limit = fmt.get('max_major_paragraphs' if major else 'max_paragraphs',
                        6 if sid == 'science' else 4 if major else 3)
        if len(paras) > limit or sum(map(len, paras)) > length:
            raise FormatError(f'{event} 中文正文最多 {limit} 段、{length} 字符')
        zh = {'title': article['title'], 'paragraphs': paras}
        translation = article.pop('bilingual', None)
        if translation is None or self.bad_translations.get(identity) != zh:
            translation = await self.models.cached(self.cache, 'translate', zh, 2200)
        try:
            check_translation(translation, len(paras))
        except FormatError as exc:
            self.bad_translations[identity] = zh
            return {'error': str(exc), 'translation': translation, 'event_key': event}
        # Only copy fields that the renderer understands. Source references are assembled in finish().
        fields = ('event_key', 'title', 'summary', 'published_at', 'importance', 'reliability', 'verification',
                  'facts', 'follow_up', 'new_facts', 'image')
        article = {name: article[name] for name in fields if name in article}
        article['bilingual'] = translation
        atomic_json(self.folder / 'reviewed' / (fingerprint(identity) + '.json'), {'key': identity, 'article': article})
        self.articles[identity] = article
        return {'translated': event, 'paragraphs': len(paras)}

    def finish(self, args):
        key = args['issue']
        if not self.searched:
            raise FormatError('先用 search_news 补搜本板块，再提交刊期')
        if not self.originals:
            raise FormatError('缺少可核实的原文覆盖，请读取补搜原文后交稿')
        issue = self.issues[key]
        layout = args['sections']
        if set(layout) != {s['id'] for s in issue['sections']}:
            raise FormatError('sections 必须包含排期内全部栏目 ID')
        report = {'title': required(args, 'title'), 'summary': required(args, 'summary'),
                  'sections': [], 'sources': [], 'coverage_notes': [], 'highlights': []}
        sources, events = {}, set()
        for s in issue['sections']:
            sid = s['id']
            selected = layout[sid]
            target = {'id': sid, 'name': s['name'], 'articles': [], 'empty_reason': ''}
            report['sections'].append(target)
            if isinstance(selected, str) and selected.strip():
                target['empty_reason'] = selected
                continue
            if not isinstance(selected, list) or not selected:
                raise FormatError(f'{sid} 需要稿件编号数组或空栏目说明')
            for event in selected:
                article = self.articles.get((key, sid, event))
                if not article or event in events:
                    raise FormatError(f'{sid}/{event} 尚未成功送译或编号重复')
                events.add(event)
                check_translation(article['bilingual'], len(article['facts']))
                facts = []
                for fact in article['facts']:
                    evidence = []
                    for ref in fact['evidence']:
                        source = sources.setdefault(ref['url'], {'id': f's{len(sources)+1}', 'url': ref['url'],
                                                   'title': ref['title'], 'published_at': None})
                        evidence.append({'source_id': source['id'], 'quote': ref['quote']})
                    facts.append({'text': fact['text'], 'evidence': evidence})
                target['articles'].append({**article, 'facts': facts})
        report['sources'] = list(sources.values())
        self.finished[key] = report
        atomic_json(self.folder / 'receipts.json', self.finished)
        return {'accepted': key, 'articles': len(events)}
