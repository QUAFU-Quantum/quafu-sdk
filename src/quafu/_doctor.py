"""Read-only setup diagnostics and local issue drafting."""

import re
import sys
from importlib import metadata
from urllib.parse import urlunsplit

from ._i18n import settings_path, t
from .credentials import TOKEN_PREFIX, config_dir
from .errors import BadRequest, QuafuError

_REPOS = (
    ('quafu-sdk', 'QUAFU-Quantum/quafu-sdk'),
    ('quafu-for-ai', 'QUAFU-Quantum/quafu-skill'),
    ('quafu-algorithms', 'QUAFU-Quantum/quafu-algorithms'),
    ('quafu-tsingge', 'QUAFU-Quantum/quafu-tsingge'),
    ('quantum-computing-complete-guide', 'QUAFU-Quantum/quantum-computing-complete-guide'),
)
_HOST = 'github.com'
_SECRET = re.compile(
    r'(\b' + re.escape(TOKEN_PREFIX) + r'[0-9A-Za-z]+)|'
    r'(\bbearer\s+[^\s,;"\']+)|'
    r'((?:authorization|api[ _-]?key|access[ _-]?token|password|secret)\s*["\']?\s*[=:]\s*["\']?)([^\s,;"\']+)',
    re.IGNORECASE,
)


def redact(text):
    """Remove credential-like values from copied diagnostics."""
    return _SECRET.sub(lambda m: (m.group(3) or '') + '[redacted]', text)


def _github(path):
    return urlunsplit(('https', _HOST, '/' + path, '', ''))


def repos():
    return {'repositories': [
        {'name': name, 'slug': slug, 'url': _github(slug), 'issues_url': _github(slug + '/issues')}
        for name, slug in _REPOS
    ]}


def issue_draft(repo, title, summary, error_text=None, job_id=None, reproduction=None):
    key = repo.casefold()
    entry = next((r for r in repos()['repositories']
                  if key in (r['name'].casefold(), r['slug'].casefold(), r['slug'].split('/')[1].casefold())), None)
    if entry is None:
        raise BadRequest(t('supportmsg.unknown_repo', repo), code='unknown_repository')
    if isinstance(reproduction, list):
        if any(not isinstance(step, str) for step in reproduction):
            raise BadRequest(t('supportmsg.reproduction'), code='invalid_params')
        reproduction = '\n'.join('%d. %s' % (i, step) for i, step in enumerate(reproduction, 1))
    sections = (
        (t('supportmsg.summary'), summary),
        (t('supportmsg.repro'), reproduction),
        (t('supportmsg.error'), error_text),
        (t('supportmsg.job'), job_id),
    )
    return {'repo': entry['slug'], 'title': redact(title), 'issues_url': entry['issues_url'],
            'body': '\n\n'.join('## %s\n\n%s' % (heading, redact(value)) for heading, value in sections if value)}


def doctor(base_url, online, new_client):
    from . import __version__

    optional = {}
    for distribution in ('qiskit', 'quafu-algorithms'):
        try:
            optional[distribution] = metadata.version(distribution)
        except metadata.PackageNotFoundError:
            optional[distribution] = None
    checks = {'optional_dependencies': optional}
    ok = True
    if online:
        try:
            health = new_client()._request('GET', '/healthz', auth=False, retry='none', read_timeout=5,
                                           connect_timeout=5)
        except QuafuError as error:
            checks['platform'] = {'ok': False, 'error': redact(str(error))}
            ok = False
        else:
            checks['platform'] = {'ok': True, 'contract_version': health.get('contract_version')}
    return {'sdk_version': __version__, 'python_version': '.'.join(map(str, sys.version_info[:3])),
            'base_url': base_url, 'config_dir': config_dir(), 'settings_path': str(settings_path()),
            'checks': checks, 'ok': ok}
