"""Knowledge base transport, catalog parsing, retrieval, and cache behavior."""
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from quafu import _kb
from quafu.errors import BadRequest, ProtocolError, QuafuError, ServerUnavailable
from quafu.operations import run_envelope
from quafu.transport import Response

from ..helpers import BASE

INDEX = '/industry-frame/guide/kb-index.json'
LEGACY = '/industry-frame/guide/kb-index.js'
SOURCE = '/industry-frame/guide/SOURCE.json'
ARTICLE = '/industry-frame/guide/bell.html'


class Site:
    def __init__(self):
        self.routes = {}
        self.calls = []
        self.offline = False

    def request(self, method, url, headers, body, connect_timeout, read_timeout):
        assert method == 'GET' and body is None and 'Authorization' not in headers
        assert connect_timeout > 0 and read_timeout > 0
        path = urlsplit(url).path
        self.calls.append((url, headers))
        if self.offline:
            raise ServerUnavailable('offline')
        status, payload, *headers = self.routes.get(path, (404, ''))
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload, ensure_ascii=False)
        return Response(status, headers[0] if headers else {}, payload.encode('utf-8'))


@pytest.fixture
def kb(monkeypatch, tmp_path):
    monkeypatch.setattr(_kb, 'config_dir', lambda: str(tmp_path))
    monkeypatch.setenv('QUAFU_LANG', 'en')
    site = Site()

    def run(action, **params):
        return _kb.dispatch(action, params, base_url=BASE, transport=site)

    return run, site


def entry(slug='bell', **changes):
    return {
        'slug': slug, 'title': 'Bell states', 'url': '/quantumpedia/' + slug,
        'html_url': '/industry-frame/guide/' + slug + '.html', 'status': 'ready',
        'chapter': 'circuits', 'parent': 'states', 'headings': ['Entanglement'],
        'summary': 'A Bell state entangles two qubits.', 'body_chars': 600, **changes,
    }


def index(*entries, commit='revision-a'):
    return 200, {
        'schema_version': 1, 'commit': commit, 'built_at': '2026-12-18T01:00:00Z',
        'counts': {'total': len(entries)}, 'entries': list(entries),
    }, {'etag': 'catalog-v1', 'last-modified': 'Fri, 18 Dec 2026 01:00:00 GMT'}


def html(body, title='Bell states'):
    return f'''<!doctype html><html><head><title>Outside title</title></head><body>
      <nav>site navigation</nav><main><aside>sidebar words</aside><article>
        <nav>breadcrumbs</nav><h1>{title}</h1>{body}
        <h2 id="related">Related links</h2><ul class="rel"><li>irrelevant link</li></ul>
        <script>tracking script</script><p hidden>ignored text</p>
      </article></main><footer>site footer</footer></body></html>'''


def sitemap(*paths):
    locs = ''.join('<url><loc>https://another.test' + path + '</loc></url>' for path in paths)
    return 200, '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + locs + '</urlset>'


def test_primary_search_token_bigram_empty_filter_and_qa(kb):
    run, site = kb
    site.routes[INDEX] = index(
        entry(title='量子纠缠', summary='A Bell state entangles two qubits.'),
        entry('bell-stub', title='Bell draft', status='stub', body_chars=220),
        entry('bell-empty', title='Bell placeholder', status='empty', summary='', body_chars=0),
    )
    first = run('search', query='量子纠缠', section='quantumpedia')
    assert [row['id'] for row in first['results']] == ['bell']
    assert first['results'][0]['url'] == BASE + '/quantumpedia/bell'
    assert first['results'][0]['empty_notice'] is None
    assert not first['stale']
    assert {row['id'] for row in run('search', query='bell')['results']} == {'bell', 'bell-stub'}
    result = run('qa', question='What is a Bell state?')
    assert result['answer'] == 'A Bell state entangles two qubits.'
    found = {item['id']: item for item in result['results']}
    assert found['bell-stub']['empty_notice']
    assert found['bell-empty']['empty_notice']
    assert all(url.split(BASE)[1] not in (LEGACY, SOURCE) for url, _ in site.calls)
    assert run('status')['commit'] == 'revision-a'
    assert run('search', query='bell', limit=1)['results'][0]['id'] == 'bell'
    assert run('search', query='the')['results'] == []
    with pytest.raises(BadRequest, match='section'):
        run('search', query='bell', section='unrecognized')


@pytest.mark.parametrize('size, has_heading, expected', [
    (180, False, 'empty'), (181, False, 'stub'), (500, True, 'stub'), (501, False, 'ready'), (10, True, 'stub'),
])
def test_html_article_classification_and_clean_text(kb, size, has_heading, expected):
    run, site = kb
    body = 'a' * size
    site.routes[INDEX] = index(entry())
    heading = '<h2>Core <em>concept</em></h2>' if has_heading else ''
    site.routes[ARTICLE] = 200, html(heading + '<p>' + body + '</p>')
    result = run('get', id='bell')
    assert result['status'] == expected
    assert result['body_chars'] == len(body)
    assert result['headings'] == (['Core concept'] if has_heading else [])
    assert result['summary'] == body[:360]
    assert result['text'] == ('Core concept\n\n' if has_heading else '') + body
    assert bool(result['empty_notice']) == (expected != 'ready')
    assert site.calls[-1][0] == BASE + ARTICLE


def test_validators_offline_cache_and_isolation(kb, tmp_path):
    run, site = kb
    site.routes[INDEX] = index(entry())
    site.routes[ARTICLE] = (
        200, html('<h2>Introduction</h2><p>A generic summary.</p>'
                  '<p>The distinctive teleportation keyword. ' + 'x' * 520 + '</p>'),
        {'etag': 'article-v1', 'last-modified': 'Fri, 18 Dec 2026 01:00:00 GMT'},
    )
    current = run('get', id='bell')
    assert current['status'] == 'ready'
    assert run('search', query='teleportation')['results'][0]['id'] == 'bell'
    assert run('qa', question='What is teleportation?')['answer'].startswith('The distinctive teleportation keyword.')
    site.routes[INDEX] = (304, '')
    site.routes[ARTICLE] = (304, '')
    cached = run('get', id='bell')
    assert cached == current
    sent = dict(site.calls)
    assert sent[BASE + INDEX]['If-None-Match'] == 'catalog-v1'
    assert sent[BASE + ARTICLE]['If-None-Match'] == 'article-v1'
    assert sent[BASE + ARTICLE]['If-Modified-Since'].endswith('GMT')
    assert list((tmp_path / 'kb-cache').glob('site-*.sqlite3'))

    site.offline = True
    assert run('get', id='bell') == dict(current, stale=True)
    offline = run('search', query='teleportation')
    assert offline['stale'] and offline['results'][0]['stale']
    calls = len(site.calls)
    assert run('status')['stale']
    assert len(site.calls) == calls
    other = _kb.dispatch('status', {}, base_url='https://other.test', transport=site)
    assert not other['available'] and other['entry_count'] == 0

    site.offline = False
    assert not run('refresh')['stale']


def test_legacy_js_sitemap_language_and_source_invalidation(kb):
    run, site = kb
    site.routes[LEGACY] = (200, '/* catalog */ window.KB_INDEX = [["bell","Bell states"]];')
    site.routes[SOURCE] = (200, {'commit': 'revision-a', 'built_at': 'timestamp-a'})
    site.routes['/sitemap.xml'] = sitemap(
        '/docs/sdk/open-job', '/en/docs/sdk/open-job', '/algorithms/qaoa', '/cases/demo', '/glossary', '/account/settings',
    )
    site.routes['/en/docs/sdk/open-job'] = (200, html('<h2>Open jobs</h2><p>Job documentation.</p>', 'Open job'))
    site.routes[ARTICLE] = (200, html('<p>First revision.</p>'), {'etag': 'article-v1'})
    result = run('refresh')
    assert (result['source'], result['commit'], result['entry_count']) == ('fallback', 'revision-a', 6)
    assert [u.split(BASE)[1] for u, _ in site.calls] == [INDEX, LEGACY, '/sitemap.xml', SOURCE]

    translated = run('get', id='docs/sdk/open-job', lang='en')
    assert translated['lang'] == 'en'
    assert translated['url'] == BASE + '/en/docs/sdk/open-job'
    assert run('get', id='/en/docs/sdk/open-job')['lang'] == 'en'
    matches = run('search', query='open job', section='docs')
    assert [row['url'] for row in matches['results']] == [translated['url']]
    with pytest.raises(BadRequest, match='not found'):
        run('get', id='/account/settings')

    assert run('get', id='bell')['text'] == 'First revision.'
    site.routes[SOURCE] = (200, {'commit': 'revision-b', 'built_at': 'timestamp-b'})
    site.routes[ARTICLE] = (200, html('<p>Second revision.</p>'), {'etag': 'article-v2'})
    assert run('get', id='bell')['text'] == 'Second revision.'
    assert 'If-None-Match' not in site.calls[-1][1]
    assert run('status')['commit'] == 'revision-b'


def test_primary_catalog_keeps_sitemap_sections_and_fetches_only_local_paths(kb):
    run, site = kb
    site.routes[INDEX] = index(entry(url='https://foreign.test/quantumpedia/bell',
                                     html_url='https://foreign.test/industry-frame/guide/bell.html'))
    site.routes['/sitemap.xml'] = sitemap('/algorithms/qaoa', '/docs/sdk/../../account/settings')
    site.routes['/algorithms/qaoa'] = (200, html('<h2>QAOA</h2><p>Algorithm overview.</p>', 'QAOA'))
    site.routes[ARTICLE] = 200, html('<p>Short article.</p>')
    assert run('get', id='bell')['url'] == BASE + '/quantumpedia/bell'
    assert run('search', query='qaoa')['results'][0]['section'] == 'algorithms'
    assert run('status')['entry_count'] == 2
    assert all(url.startswith(BASE + '/') for url, _ in site.calls)


def test_no_cache_bad_index_or_network_failures_and_cached_metadata(kb):
    run, site = kb
    assert not run('status')['available']
    site.offline = True
    with pytest.raises(ServerUnavailable):
        run('search', query='Bell')
    site.offline = False
    site.routes[INDEX] = 200, 'incorrect payload'
    with pytest.raises(ProtocolError, match='Invalid'):
        run('refresh')
    site.routes[INDEX] = index(entry())
    run('refresh')
    site.routes[INDEX] = 200, {'schema_version': 8, 'entries': []}
    result = run('get', id='bell')
    assert result['stale'] and result['summary'] and result['text'] == ''
    assert run('refresh')['entry_count'] == 1
    assert run('status')['stale']


def test_snapshot_replaces_removed_entries_and_index_terms(kb):
    run, site = kb
    site.routes[INDEX] = index(entry())
    assert run('search', query='Bell')['results']
    site.routes[INDEX] = index(entry('other', title='Other directions', summary='Unique topic.'), commit='b')
    assert not run('search', query='Bell')['results']
    assert run('search', query='topic')['results'][0]['id'] == 'other'
    with pytest.raises(BadRequest, match='not found'):
        run('get', id='bell')


def test_invalid_cache_directory_returns_sdk_error(kb, monkeypatch, tmp_path):
    run, _ = kb
    root = Path(tmp_path) / 'unwritable'
    root.write_text('not a directory')
    monkeypatch.setattr(_kb, 'config_dir', lambda: str(root))
    with pytest.raises(QuafuError) as error:
        run('refresh')
    assert error.value.code == 'kb_cache'


def test_shared_dispatch_returns_the_same_kb_data(kb):
    run, site = kb
    site.routes[INDEX] = index(entry())
    params = {'query': 'Bell'}
    result = run_envelope('kb.search', params, base_url=BASE, _transport=site)
    assert result == {'schema_version': 1, 'ok': True, 'data': run('search', **params)}
    missing = run_envelope('kb.get', {'id': 'unknown'}, base_url=BASE, _transport=site)
    assert not missing['ok'] and missing['error']['code'] == 'kb_not_found'
