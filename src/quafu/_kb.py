"""Public QUAFU knowledge base with a per-site SQLite catalog and article cache."""
import hashlib
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree

from ._i18n import t
from .client import CONNECT_TIMEOUT, READ_TIMEOUT, user_agent
from .credentials import config_dir
from .errors import BadRequest, ProtocolError, QuafuError, ServerUnavailable

_GUIDE = '/industry-frame/guide/'
_INDEX = _GUIDE + 'kb-index.json'
_LEGACY = _GUIDE + 'kb-index.js'
_SOURCE = _GUIDE + 'SOURCE.json'
_SECTIONS = {'/docs/sdk': 'sdk', '/algorithms': 'algorithms', '/cases': 'cases', '/glossary': 'glossary'}
_SECTION_ALIASES = {'quantumpedia': 'guide', 'docs': 'sdk'}
_STATUSES = ('ready', 'stub', 'empty')
_WORDS = re.compile(r'[\u3400-\u9fff]+|(?:(?![\u3400-\u9fff])[^\W_])+')
_CJK = re.compile(r'[\u3400-\u9fff]')
_GUIDE_SLUG = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]*')
_STOP = frozenset('a an and are do does for how in is of on or that the this to what when where which with'.split())
_SCHEMA = '''
    CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, data TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS responses (
        path TEXT PRIMARY KEY, body BLOB NOT NULL, etag TEXT, modified TEXT
    );
    CREATE TABLE IF NOT EXISTS entries (
        path TEXT PRIMARY KEY, source TEXT NOT NULL, data TEXT NOT NULL,
        article TEXT, generation TEXT, etag TEXT, modified TEXT
    );
    CREATE TABLE IF NOT EXISTS terms (
        term TEXT NOT NULL, path TEXT NOT NULL REFERENCES entries(path) ON DELETE CASCADE,
        weight INTEGER NOT NULL, PRIMARY KEY (term, path)
    );
    CREATE INDEX IF NOT EXISTS terms_path ON terms (path);
'''


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _terms(text):
    for token in _WORDS.findall(text.casefold()):
        if _CJK.match(token):
            yield from token
            yield from (token[i:i + 2] for i in range(len(token) - 1))
        elif token not in _STOP:
            yield token


def _path(value):
    if not isinstance(value, str):
        return ''
    try:
        path = unquote(urlsplit(value).path).rstrip('/')
    except ValueError:
        return ''
    if not path.startswith('/') or any(p in ('', '.', '..') for p in path[1:].split('/')):
        return ''
    if '\\' in path or any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return ''
    return quote(path, safe='/-._~')


def _clean(text):
    return ' '.join(text.split())


def _classification(body_chars, has_h2):
    if not has_h2 and body_chars <= 180:
        return 'empty'
    return 'stub' if body_chars <= 500 else 'ready'


def _headings(items):
    headings = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict):
            item = item.get('text') or item.get('title')
        elif isinstance(item, list) and len(item) == 2:
            item = item[1]
        if isinstance(item, str) and item.strip():
            headings.append(_clean(item))
    return headings


def _entry(row):
    """Separate the public path and fetch path before indexing."""
    public, html = _path(row.get('url')), _path(row.get('html_url'))
    slug = row.get('slug') or ''
    lang = 'en' if public.startswith('/en/') else 'zh'
    path = public[3:] if lang == 'en' else public
    section = next((name for prefix, name in _SECTIONS.items()
                    if path == prefix or path.startswith(prefix + '/')), None)
    if section is None:
        guide_path = html or public
        if guide_path.startswith(_GUIDE) and guide_path.endswith('.html'):
            slug = guide_path[len(_GUIDE):-5]
        elif public.startswith('/quantumpedia/'):
            slug = public.removeprefix('/quantumpedia/')
        if not isinstance(slug, str) or not _GUIDE_SLUG.fullmatch(slug):
            return None
        public, html = '/quantumpedia/' + slug, _GUIDE + slug + '.html'
        section, lang = 'guide', 'zh'
        entry_id = slug
    else:
        slug = unquote(path.rsplit('/', 1)[-1])
        html = public
        entry_id = unquote(path.lstrip('/'))
    title = row.get('title')
    summary = row.get('summary')
    status = row.get('status')
    size = row.get('body_chars')
    return public, html, {
        'id': entry_id, 'slug': slug,
        'title': _clean(title) if isinstance(title, str) and title.strip() else slug.replace('-', ' '),
        'section': section, 'lang': lang,
        'chapter': row.get('chapter'), 'parent': row.get('parent'), 'children': row.get('children') or [],
        'breadcrumbs': row.get('breadcrumbs') or [],
        'headings': _headings(row.get('headings')),
        'summary': _clean(summary) if isinstance(summary, str) else '',
        'body_chars': size if type(size) is int and size >= 0 else 0,
        'status': status if status in _STATUSES else None,
    }


class _Article(HTMLParser):
    """Read visible article/main content, preserving block and heading boundaries."""

    _void = frozenset('area base br col embed hr img input link meta param source track wbr'.split())
    _skip = frozenset('aside button footer form header nav noscript script style svg template'.split())
    _furniture = frozenset('backlinks breadcrumb breadcrumbs cited-by crumbs eyebrow m-toc on-this-page '
                           'page-toc pager refs rel related search skip toc topics'.split())
    _blocks = frozenset('address blockquote br dd div dl dt hr li ol pre section table td tr ul'.split())
    _focus = frozenset(('h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p'))

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.values = {'article': [], 'main': [], 'body': []}
        self.seen = {'body'}
        self.description = ''

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'meta' and (attrs.get('name') or '').lower() == 'description':
            self.description = _clean(attrs.get('content') or '')
        skipped = (tag in self._skip or tag == 'head' or 'hidden' in attrs or
                   attrs.get('aria-hidden') == 'true' or
                   tag == 'h2' and attrs.get('id') in ('children', 'related', 'topics') or
                   bool(self._furniture.intersection((attrs.get('class') or '').split())))
        if tag not in self._void:
            if tag in self.values and not skipped:
                self.seen.add(tag)
            self.stack.append((tag, skipped))
        if tag in self._blocks or tag in self._focus:
            self._record('start', tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self._void:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in self._blocks or tag in self._focus:
            self._record('end', tag)
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self._record('text', data)

    def _record(self, kind, value):
        if any(skipped for _, skipped in self.stack):
            return
        path = {tag for tag, _ in self.stack}
        for region in self.values:
            if region == 'body' or region in path:
                self.values[region].append((kind, value))

    def extract(self):
        region = next(region for region in self.values if region in self.seen)
        title, first_paragraph, paragraphs, prose, headings = '', '', [], [], []
        block, chunks, has_h2 = None, [], False

        def finish():
            nonlocal title, first_paragraph, has_h2
            value = _clean(''.join(chunks))
            chunks.clear()
            if not value:
                return
            if block == 'h1':
                title = title or value
            else:
                paragraphs.append(value)
                if block == 'p':
                    first_paragraph = first_paragraph or value
                if block in self._focus and block != 'p':
                    headings.append(value)
                    has_h2 = has_h2 or block == 'h2'
                else:
                    prose.append(value)

        for kind, value in self.values[region]:
            if kind == 'text':
                chunks.append(value)
            elif kind == 'start':
                finish()
                block = value if value in self._focus else None
            else:
                finish()
                block = None
        finish()
        body = '\n\n'.join(paragraphs)
        size = len(' '.join(prose))
        return {'title': title, 'text': body, 'headings': headings, 'body_chars': size,
                'summary': (first_paragraph or self.description or _clean(body))[:360],
                'status': _classification(size, has_h2)}


def _json(raw, path):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        raise ProtocolError(t('kbmsg.invalid', path)) from None


def _catalog(raw, path):
    if path == _INDEX:
        payload = _json(raw, path)
        if (not isinstance(payload, dict) or payload.get('schema_version') != 1
                or not isinstance(payload.get('entries'), list)):
            raise ProtocolError(t('kbmsg.invalid', path))
        return [row for row in payload['entries'] if isinstance(row, dict)], payload
    try:
        content = raw.decode('utf-8-sig')
        assignment = re.search(r'\bwindow\.KB_INDEX\s*=\s*', content)
        rows, _ = json.JSONDecoder().raw_decode(content, assignment.end())
        if not isinstance(rows, list):
            raise ValueError
    except (AttributeError, ValueError):
        raise ProtocolError(t('kbmsg.invalid', path)) from None
    rows = [dict(slug=row[0], title=row[1]) if isinstance(row, list) else row for row in rows
            if isinstance(row, dict) or isinstance(row, list) and len(row) == 2]
    return rows, {}


def _sitemap(raw):
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        raise ProtocolError(t('kbmsg.invalid', '/sitemap.xml')) from None
    return [{'url': node.text} for node in root.findall('./{*}url/{*}loc')]


def _merged(row):
    data = json.loads(row['data'])
    if row['article']:
        article = json.loads(row['article'])
        data.update({k: v for k, v in article.items() if k != 'title' or v})
    return data


def _reindex(db, path, data):
    weighted = Counter()
    for weight, value in (
        (6, data['title'] + ' ' + data['slug'] + ' ' + path.replace('-', ' ')),
        (3, data['summary']), (2, ' '.join(data['headings'])), (1, data.get('text', ''))
    ):
        weighted.update({term: weight for term in set(_terms(value))})
    db.execute('DELETE FROM terms WHERE path = ?', (path,))
    db.executemany('INSERT INTO terms VALUES (?, ?, ?)',
                   ((term, path, weight) for term, weight in weighted.items()))


class _Cache:
    def __init__(self, db, base_url, transport):
        self.db, self.base_url, self.transport = db, base_url, transport

    def state(self):
        row = self.db.execute('SELECT data FROM state WHERE id = 1').fetchone()
        return json.loads(row['data']) if row else {}

    def save_state(self, state):
        self.db.execute('INSERT OR REPLACE INTO state VALUES (1, ?)', (json.dumps(state),))

    def request(self, path, etag=None, modified=None):
        headers = {'User-Agent': user_agent()}
        if etag:
            headers['If-None-Match'] = etag
        if modified:
            headers['If-Modified-Since'] = modified
        response = self.transport.request('GET', self.base_url + path, headers, None, CONNECT_TIMEOUT, READ_TIMEOUT)
        if response.status in (200, 304, 404):
            return response
        error = ServerUnavailable if response.status == 429 or response.status >= 500 else ProtocolError
        raise error(t('kbmsg.http', response.status, path), status=response.status)

    def index_response(self, path, updates):
        cached = self.db.execute('SELECT * FROM responses WHERE path = ?', (path,)).fetchone()
        response = self.request(path, cached['etag'] if cached else None, cached['modified'] if cached else None)
        if response.status == 404:
            updates[path] = None
            return None
        if response.status == 304:
            if cached is None:
                raise ProtocolError(t('kbmsg.invalid', path))
            raw = cached['body']
        else:
            raw = response.body
        updates[path] = (path, raw,
                         response.headers.get('etag', cached['etag'] if response.status == 304 else None),
                         response.headers.get('last-modified', cached['modified'] if response.status == 304 else None))
        return raw

    def sitemap(self, updates, *, supplemental=False):
        path = '/sitemap.xml'
        try:
            raw = self.index_response(path, updates)
            return _sitemap(raw) if raw is not None else []
        except (ServerUnavailable, ProtocolError):
            if not supplemental:
                raise
            cached = self.db.execute('SELECT * FROM responses WHERE path = ?', (path,)).fetchone()
            if cached is not None:
                updates[path] = tuple(cached)
                return _sitemap(cached['body'])
            updates.pop(path, None)
            return []

    def refresh(self):
        previous = self.state()
        updates = {}
        try:
            raw = self.index_response(_INDEX, updates)
            if raw is not None:
                rows, metadata = _catalog(raw, _INDEX)
                rows.extend(self.sitemap(updates, supplemental=True))
                source = 'json'
            else:
                raw = self.index_response(_LEGACY, updates)
                if raw is None:
                    raise ProtocolError(t('kbmsg.http', 404, _LEGACY), status=404)
                rows, metadata = _catalog(raw, _LEGACY)
                rows.extend(self.sitemap(updates))
                source_json = self.index_response(_SOURCE, updates)
                if source_json is not None:
                    metadata = _json(source_json, _SOURCE)
                    if not isinstance(metadata, dict):
                        raise ProtocolError(t('kbmsg.invalid', _SOURCE))
                source = 'fallback'
        except (ServerUnavailable, ProtocolError):
            if not previous:
                raise
            with self.db:
                self.db.execute('UPDATE state SET data = data WHERE id = 1')
                state = dict(self.state(), stale=True, checked_at=_now())
                self.save_state(state)
            return state

        generation = hashlib.sha256()
        for path, update in sorted(updates.items()):
            if update:
                generation.update(path.encode())
                generation.update(hashlib.sha256(update[1]).digest())
        generation = generation.hexdigest()
        with self.db:
            # Lock only while reconciling the catalog, never during HTTP.
            self.db.execute('UPDATE state SET data = data WHERE id = 1')
            current = self.state()
            if current.get('generation') not in (previous.get('generation'), generation):
                return current
            for path, update in updates.items():
                if update is None:
                    self.db.execute('DELETE FROM responses WHERE path = ?', (path,))
                else:
                    self.db.execute('INSERT OR REPLACE INTO responses VALUES (?, ?, ?, ?)', update)
            if current.get('generation') != generation:
                self.replace_entries(rows)
            state = {'source': source, 'generation': generation, 'stale': False, 'checked_at': _now(),
                     **{key: metadata.get(key) for key in ('commit', 'built_at', 'counts')}}
            self.save_state(state)
        return state

    def replace_entries(self, rows):
        old = {row['path']: row for row in self.db.execute('SELECT * FROM entries')}
        seen = set()
        for raw in rows:
            entry = _entry(raw)
            if not entry:
                continue
            path, source, data = entry
            if path in seen:
                continue
            seen.add(path)
            prior = old.get(path)
            if prior and prior['source'] == source:
                self.db.execute('UPDATE entries SET data = ? WHERE path = ?', (json.dumps(data), path))
                data = _merged(dict(prior, data=json.dumps(data)))
            else:
                self.db.execute('DELETE FROM entries WHERE path = ?', (path,))
                self.db.execute('INSERT INTO entries (path, source, data) VALUES (?, ?, ?)',
                                (path, source, json.dumps(data)))
            _reindex(self.db, path, data)
        self.db.executemany('DELETE FROM entries WHERE path = ?', ((path,) for path in old.keys() - seen))

    def status(self):
        state = self.state()
        entry_count = self.db.execute('SELECT COUNT(*) FROM entries').fetchone()[0]
        counts = state.get('counts')
        if not isinstance(counts, dict):
            entries = self.db.execute('SELECT data, article FROM entries')
            local = Counter(_merged(row)['status'] or 'unknown' for row in entries)
            counts = {'total': entry_count, **{status: local[status] for status in _STATUSES}}
            if local['unknown']:
                counts['unknown'] = local['unknown']
        return {'available': bool(state), 'stale': state.get('stale', True), 'counts': counts,
                'entry_count': entry_count,
                **{key: state.get(key) for key in ('source', 'commit', 'built_at', 'checked_at')}}

    def article(self, row, state):
        if state['stale']:
            return _merged(row), True
        current = state['generation'] == row['generation']
        try:
            response = self.request(row['source'], row['etag'] if current else None,
                                    row['modified'] if current else None)
        except (ServerUnavailable, ProtocolError):
            return _merged(row), True
        if response.status != 200:
            return _merged(row), response.status != 304 or not current or not row['article']

        parser = _Article()
        parser.feed(response.body.decode('utf-8-sig', errors='replace'))
        parser.close()
        article = json.dumps(parser.extract())
        with self.db:
            changed = self.db.execute(
                'UPDATE entries SET article = ?, generation = ?, etag = ?, modified = ? '
                'WHERE path = ? AND source = ? AND (SELECT data FROM state WHERE id = 1) = ?',
                (article, state['generation'], response.headers.get('etag'), response.headers.get('last-modified'),
                 row['path'], row['source'], json.dumps(state))).rowcount
            data = _merged(dict(row, article=article))
            if changed:
                _reindex(self.db, row['path'], data)
        return data, False

    def public(self, data, path, stale, *, include_text=False):
        data = dict(data)
        status = data['status'] or 'empty'
        text = data.pop('text', '')
        if include_text:
            data['text'] = text
        notice = {'empty': 'kbmsg.empty', 'stub': 'kbmsg.stub'}.get(status)
        return dict(data, status=status, url=self.base_url + path, stale=stale,
                    empty_notice=t(notice) if notice else None)

    def get(self, entry_id, lang, state):
        path = _path(entry_id)
        if path.startswith('/en/'):
            lang = 'en'
        paths = []
        for row in self.db.execute('SELECT * FROM entries ORDER BY path'):
            data = json.loads(row['data'])
            bare_path = row['path'][3:] if row['path'].startswith('/en/') else row['path']
            if path and path in (row['path'], bare_path, row['source']):
                rank = 0
            elif entry_id in (data['id'], data['slug'], data['section'] + '/' + data['slug']):
                rank = 1
            else:
                continue
            paths.append((rank, data['lang'] != lang, row['path'], row))
        if not paths:
            raise BadRequest(t('kbmsg.not_found', entry_id), code='kb_not_found')
        _, _, path, row = min(paths)
        data, stale = self.article(row, state)
        return self.public(data, path, stale, include_text=True)

    def search(self, query, section, limit, include_empty, state, *, excerpts=False):
        section = _SECTION_ALIASES.get(section, section)
        if section not in ('all', 'guide', *_SECTIONS.values()):
            raise BadRequest(t('kbmsg.section', section))
        terms = list(dict.fromkeys(_terms(query)))[:128]
        if not terms:
            return []
        binds = ','.join('?' for _ in terms)
        ranked = self.db.execute(
            'SELECT entries.*, SUM(terms.weight) AS rank FROM terms JOIN entries USING (path) '
            f'WHERE term IN ({binds}) GROUP BY path ORDER BY rank DESC, path', terms).fetchall()
        qnorm = query.strip().casefold()

        def _pre_key(row):
            meta = json.loads(row['data'])
            title = (meta.get('title') or '').strip()
            slug = (meta.get('slug') or '').strip()
            exact = title.casefold() == qnorm or slug.casefold() == qnorm
            return (0 if exact else 1, -row['rank'], len(title) or 999, row['path'])

        ranked = sorted(ranked, key=_pre_key)
        scan_cap = max(limit * 3, 8) if excerpts else limit * 2
        candidates = []
        scanned = 0
        for row in ranked:
            data, stale = _merged(row), state['stale']
            if section != 'all' and data['section'] != section:
                continue
            if not stale and (data['status'] is None or row['article'] and row['generation'] != state['generation']):
                data, stale = self.article(row, state)
            scanned += 1
            if include_empty or data['status'] not in (None, 'empty'):
                result = self.public(data, row['path'], stale)
                if excerpts:
                    result['excerpt'] = _excerpt(data, set(terms))
                exact = (data.get('title') or '').strip().casefold() == qnorm or (data.get('slug') or '').strip().casefold() == qnorm
                status_rank = 0 if exact else {'ready': 1, 'stub': 2, 'empty': 3}.get(result['status'], 3)
                candidates.append((status_rank, -row['rank'], len(data.get('title') or '') or 999, row['path'], result))
            if not excerpts and len(candidates) >= limit:
                break
            if excerpts and scanned >= scan_cap and sum(1 for c in candidates if c[0] <= 2) >= limit:
                break
            if excerpts and scanned >= max(scan_cap, limit * 4):
                break
        if excerpts:
            candidates.sort(key=lambda item: item[:4])
        return [item[4] for item in candidates[:limit]]


def _relevance(text, terms):
    return sum(2 if len(term) > 1 else 1 for term in terms.intersection(_terms(text)))


def _excerpt(data, terms):
    if data['status'] in ('empty', None):
        return None
    candidates = [data['summary'], *data.get('text', '').split('\n\n')]
    return max(candidates, key=lambda text: _relevance(text, terms))[:360] or None


def _answer(question, results):
    terms = set(_terms(question))
    excerpts = [row['excerpt'] for row in results if row['excerpt']]
    return max(excerpts, default=None, key=lambda text: _relevance(text, terms))


def dispatch(action, params, *, base_url, transport):
    """Use cached metadata and articles when the public site cannot be reached."""
    root = Path(config_dir())
    directory = root / 'kb-cache'
    filename = 'site-' + hashlib.sha256(base_url.encode()).hexdigest() + '.sqlite3'
    try:
        if action == 'status' and not (directory / filename).exists():
            return {'available': False, 'stale': True, 'entry_count': 0,
                    'counts': {status: 0 for status in ('total', *_STATUSES)},
                    'source': None, 'commit': None, 'built_at': None, 'checked_at': None}
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.mkdir(mode=0o700, exist_ok=True)
        with closing(sqlite3.connect(str(directory / filename))) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys = ON')
            db.executescript(_SCHEMA)
            cache = _Cache(db, base_url, transport)
            if action == 'status':
                return cache.status()
            state = cache.refresh()
            if action == 'refresh':
                return cache.status()
            if action == 'get':
                return cache.get(params['id'], params.get('lang', 'zh'), state)
            qa = action == 'qa'
            field = 'question' if qa else 'query'
            query, section = params[field], params.get('section', 'all')
            results = cache.search(query, section, params.get('limit', 5 if qa else 10),
                                   params.get('include_empty', qa), state, excerpts=qa)
            out = {field: query, 'section': section, 'results': results,
                   'stale': state['stale'] or any(row['stale'] for row in results)}
            if qa:
                out['answer'] = _answer(query, results)
            return out
    except (OSError, sqlite3.Error) as error:
        raise QuafuError(t('kbmsg.cache', type(error).__name__), code='kb_cache') from error
