# -*- coding: utf-8 -*-
"""Command-line interface for the bundled QUAFU operation manifest."""
import argparse
import json
import os
import sys
from pathlib import Path

from ._conflict import ConflictError, check as check_conflict
from ._i18n import safe_streams, t

VERSION = '0.3.1'                   # 与 quafu.__version__ 同值（测试核对）；这里不 import quafu 取它，理由见上

# 测试注入传输层用；正常运行恒为 None（走真实网络）
_transport = None

def _kind(kind):
    return t('cli.kind.' + kind) if kind in ('api_key', 'oauth') else kind


def _source(source):
    return t('cli.source.' + source) if source in ('argument', 'env', 'saved') else source


def _when(iso):
    from .client import _date
    return _date(iso) if iso else t('cli.never_expires')


def _quafu_error():
    from .errors import QuafuError
    return QuafuError


def cmd_login(args):
    from .operations import dispatch
    from .errors import QuafuError
    key = None
    if args.api_key == '-':
        key = sys.stdin.readline()
        if not key.strip():
            raise QuafuError(t('cli.stdin_empty'))
    params = {'force': args.force, 'open_browser': not args.no_browser}
    if key is not None:
        params['api_key'] = key
    info = dispatch('auth.login', params, **_connection(args))
    print(t('cli.logged_in', info.get('name') or '', info.get('public_id') or '', _kind(info['kind']),
            _when(info.get('expires_at'))))
    print(t('cli.saved_to', info['base_url'], info['saved_to']))


def cmd_logout(args):
    from .operations import dispatch
    print(dispatch('auth.logout', **_connection(args))['message'])


def cmd_whoami(args):
    from .client import Client
    from .operations import dispatch

    if args.json:
        info = dispatch('auth.whoami', **_connection(args))
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return
    client = Client(**_connection(args))
    client._require_creds()
    info = dispatch('auth.whoami', client=client)
    print(t('cli.whoami.account', info.get('name') or '', info.get('public_id') or ''))
    print(t('cli.whoami.platform', info['base_url']))
    print(t('cli.whoami.credential', _kind(info['kind']), info['credential'], _source(info['source'])))
    print(t('cli.whoami.expires', _when(info.get('expires_at'))))


def _env_note(saved):
    """QUAFU_LANG 盖过本机保存的设置时提示一句（stderr，不进 stdout，方便脚本取值）。"""
    from . import _i18n
    lang, source = _i18n.resolve()
    if source == 'env' and lang != saved:
        sys.stderr.write(t('cli.config.env_overrides', os.environ.get(_i18n.ENV_LANG)) + '\n')


def cmd_config_get(args):
    from .operations import dispatch

    result = dispatch('config' + '.get', {'key': args.key})
    print(result['value'])
    _env_note(result['saved'])


def cmd_config_set(args):
    from . import _i18n
    from .operations import dispatch

    result = dispatch('config' + '.set', {'key': args.key, 'value': args.value})
    if _i18n.resolve()[1] != 'env':
        print(t('cli.config.language_set'))
    else:
        _env_note(result['saved'])


def _connection(args):
    return {'base_url': args.base_url, 'proxy': args.proxy, 'ca_bundle': args.ca_bundle, '_transport': _transport}


def _read_value(raw, mode):
    from .errors import BadRequest

    try:
        if raw == '-':
            raw = sys.stdin.read()
        elif raw.startswith('@'):
            raw = Path(raw[1:]).read_text(encoding='utf-8')
        if mode == 'text':
            return raw
        if mode == 'text_or_json' and not raw.lstrip().startswith(('[', '{', '"')):
            return raw
        return json.loads(raw)
    except (OSError, UnicodeError, ValueError) as error:
        raise BadRequest(t('cli.input_error', type(error).__name__), code='invalid_params') from error


def _collect_params(args):
    from .errors import BadRequest

    payload = _read_value(args.input_json, 'json') if args.input_json is not None else {}
    if not isinstance(payload, dict):
        raise BadRequest(t('ops.params_json'), code='invalid_params')
    values = {}
    stdin_reads = int(args.input_json == '-')
    for name, schema in args.op['input_schema']['properties'].items():
        pos = getattr(args, 'pos_' + name, None)
        flag = getattr(args, 'field_' + name, None)
        if isinstance(pos, list) and not pos:
            pos = None
        if (pos is not None and flag is not None) or (name in payload and (pos is not None or flag is not None)):
            raise BadRequest(t('cli.duplicate_input', name), code='invalid_params')
        raw = pos if pos is not None else flag
        if raw is None:
            continue
        kinds = schema.get('type')
        if kinds == 'boolean':
            values[name] = raw
            continue
        if isinstance(raw, list):
            if len(raw) == 1 and (raw[0] == '-' or raw[0].startswith('@') or raw[0].lstrip().startswith('[')):
                if raw[0] == '-':
                    stdin_reads += 1
                if stdin_reads > 1:
                    raise BadRequest(t('cli.stdin_twice'), code='invalid_params')
                values[name] = _read_value(raw[0], 'json')
            else:
                values[name] = raw
            continue
        mode = 'text' if kinds == 'string' else 'json'
        if isinstance(kinds, list) and 'string' in kinds:
            mode = 'text_or_json'
        if raw == '-':
            stdin_reads += 1
        if stdin_reads > 1:
            raise BadRequest(t('cli.stdin_twice'), code='invalid_params')
        values[name] = _read_value(raw, mode)
    payload.update(values)
    return payload


def cmd_operation(args):
    from .errors import QuafuError
    from .operations import error_envelope, run_envelope

    try:
        params = _collect_params(args)
    except QuafuError as error:
        envelope = error_envelope(error)
    else:
        envelope = run_envelope(args.op['id'], params, **_connection(args))
    print(json.dumps(envelope, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if envelope['ok'] else 1


class _Formatter(argparse.HelpFormatter):
    """帮助里 argparse 自带的「usage:」也跟界面语言走。"""

    def add_usage(self, usage, actions, groups, prefix=None):
        # prefix='' 是 argparse 自己在算子命令的 prog，不能动
        return super().add_usage(usage, actions, groups, t('cli.usage') if prefix is None else prefix)


def _parser(factory, positionals_key, **kw):
    """建一个 parser：-h 的说明、两个参数分组的标题都用消息表里的文案（argparse 自带的是英文）。"""
    p = factory(add_help=False, formatter_class=_Formatter, **kw)
    p._positionals.title = t(positionals_key)
    p._optionals.title = t('cli.options')
    p.add_argument('-h', '--help', action='help', help=t('cli.help.help'))
    return p


def _extended_commands(root_sub):
    from ._ops_schema import manifest

    groups = {}
    for op in manifest()['capabilities']:
        if op['mcp_tool'] is None or op['id'] == 'auth.whoami':
            continue
        path = op['cli_path']
        sub = root_sub
        if len(path) == 2:
            parent = path[0]
            if parent not in groups:
                help_text = t(_GROUP_HELP[parent])
                group = _parser(root_sub.add_parser, 'cli.commands', name=parent, help=help_text,
                                description=help_text)
                groups[parent] = group.add_subparsers(metavar=t('cli.metavar.command'))
                group.set_defaults(func=lambda args, current=group: current.print_help() or 2)
            sub = groups[parent]
        help_text = t(_OP_HELP[op['mcp_tool']])
        parser = _parser(sub.add_parser, 'cli.arguments', name=path[-1], help=help_text, description=help_text)
        parser.add_argument('--json', action='store_true', help=t('cli.help.json'))
        parser.add_argument('--input-json', metavar='JSON', help=t('cli.help.input_json'))
        props = op['input_schema']['properties']
        for name in _POSITIONALS.get(op['mcp_tool'], ()):
            nargs = '*' if props.get(name, {}).get('type') == 'array' else '?'
            parser.add_argument('pos_' + name, metavar=name.upper(), nargs=nargs, help=t('cli.help.positional'))
        for name, schema in props.items():
            flag = '--' + name.replace('_', '-')
            dest = 'field_' + name
            kinds = schema.get('type')
            if kinds == 'boolean':
                parser.add_argument(flag, dest=dest, action=argparse.BooleanOptionalAction, default=None,
                                    help=t('cli.help.boolean_field', name))
            elif kinds == 'string':
                flags = [flag, flag + '-file'] if name in ('qasm', 'template', 'input') else [flag]
                parser.add_argument(*flags, dest=dest, metavar=name.upper(), help=t('cli.help.text_field', name),
                                    action=_FileOrValue if len(flags) == 2 else 'store')
            else:
                mixed = isinstance(kinds, list) and 'string' in kinds
                help_key = 'cli.help.mixed_field' if mixed else 'cli.help.json_field'
                parser.add_argument(flag, dest=dest, metavar='VALUE' if mixed else 'JSON', help=t(help_key, name))
        parser.set_defaults(func=cmd_operation, op=op)


class _FileOrValue(argparse.Action):
    def __call__(self, parser, namespace, value, option_string=None):
        setattr(namespace, self.dest, '@' + value if option_string.endswith('-file') and value != '-' else value)


_GROUP_HELP = {
    'layout': 'cli.group.layout', 'job': 'cli.group.job', 'ising': 'cli.group.ising', 'qubo': 'cli.group.qubo',
    'qiskit': 'cli.group.qiskit', 'algorithm': 'cli.group.algorithm', 'kb': 'cli.group.kb',
    'repo': 'cli.group.repo', 'issue': 'cli.group.issue',
}
_POSITIONALS = {
    'quafu_device': ('target',), 'quafu_calibration': ('target',), 'quafu_layout_recommend': ('target',),
    'quafu_layout_compare': ('targets',), 'quafu_submit': ('target',), 'quafu_sweep': ('target',),
    'quafu_open_job': ('target',), 'quafu_job_status': ('job_id',), 'quafu_job_wait': ('job_id',),
    'quafu_job_results': ('job_id',), 'quafu_job_table': ('job_id',), 'quafu_job_append': ('job_id',),
    'quafu_job_close': ('job_id',), 'quafu_job_cancel': ('job_id',), 'quafu_ising_solve': ('target',),
    'quafu_ising_submit': ('target',), 'quafu_qubo_solve': ('target',), 'quafu_qiskit_backend': ('target',),
    'quafu_qiskit_transpile': ('target',), 'quafu_qiskit_sweep': ('target',),
    'quafu_algorithm_describe': ('name',), 'quafu_algorithm_run': ('name',), 'quafu_kb_search': ('query',),
    'quafu_kb_get': ('id',), 'quafu_kb_qa': ('question',), 'quafu_issue_draft': ('repo',),
}


_OP_HELP = {
    'quafu_devices': 'cli.operation.devices',
    'quafu_device': 'cli.operation.device',
    'quafu_calibration': 'cli.operation.calibration',
    'quafu_layout_recommend': 'cli.operation.layout_recommend',
    'quafu_layout_compare': 'cli.operation.layout_compare',
    'quafu_submit': 'cli.operation.submit',
    'quafu_sweep': 'cli.operation.sweep',
    'quafu_open_job': 'cli.operation.open_job',
    'quafu_job_status': 'cli.operation.job_status',
    'quafu_job_wait': 'cli.operation.job_wait',
    'quafu_job_results': 'cli.operation.job_results',
    'quafu_job_table': 'cli.operation.job_table',
    'quafu_job_append': 'cli.operation.job_append',
    'quafu_job_close': 'cli.operation.job_close',
    'quafu_job_cancel': 'cli.operation.job_cancel',
    'quafu_stats': 'cli.operation.stats',
    'quafu_ising_solve': 'cli.operation.ising_solve',
    'quafu_ising_submit': 'cli.operation.ising_submit',
    'quafu_qubo_solve': 'cli.operation.qubo_solve',
    'quafu_energy': 'cli.operation.energy',
    'quafu_qiskit_backends': 'cli.operation.qiskit_backends',
    'quafu_qiskit_backend': 'cli.operation.qiskit_backend',
    'quafu_qiskit_transpile': 'cli.operation.qiskit_transpile',
    'quafu_qiskit_bind': 'cli.operation.qiskit_bind',
    'quafu_qiskit_sweep': 'cli.operation.qiskit_sweep',
    'quafu_algorithm_list': 'cli.operation.algorithm_list',
    'quafu_algorithm_describe': 'cli.operation.algorithm_describe',
    'quafu_algorithm_run': 'cli.operation.algorithm_run',
    'quafu_kb_search': 'cli.operation.kb_search',
    'quafu_kb_get': 'cli.operation.kb_get',
    'quafu_kb_qa': 'cli.operation.kb_qa',
    'quafu_kb_refresh': 'cli.operation.kb_refresh',
    'quafu_kb_status': 'cli.operation.kb_status',
    'quafu_doctor': 'cli.operation.doctor',
    'quafu_repo_list': 'cli.operation.repo_list',
    'quafu_issue_draft': 'cli.operation.issue_draft',
    'quafu_capabilities': 'cli.operation.capabilities',
}


def build_parser():
    p = _parser(argparse.ArgumentParser, 'cli.commands', prog='quafu', description=t('cli.description'))
    p.add_argument('--version', action='version', version='quafu-sdk %s' % VERSION, help=t('cli.help.version'))
    p.add_argument('--base-url', metavar='URL', default=None, help=t('cli.help.base_url'))
    p.add_argument('--json', dest='top_json', action='store_true', help=t('cli.help.json'))
    p.add_argument('--proxy', metavar='HOST:PORT', help=t('cli.help.proxy'))
    p.add_argument('--ca-bundle', metavar='PEM', help=t('cli.help.ca_bundle'))
    sub = p.add_subparsers(dest='cmd', metavar=t('cli.metavar.command'))

    def add(name, help_key):
        return _parser(sub.add_parser, 'cli.arguments', name=name, help=t(help_key), description=t(help_key))

    s = add('login', 'cli.help.login')
    s.add_argument('--api-key', choices=['-'], help=t('cli.help.api_key'))
    s.add_argument('--no-browser', action='store_true', help=t('cli.help.no_browser'))
    s.add_argument('--force', action='store_true', help=t('cli.help.force'))
    s.set_defaults(func=cmd_login)

    s = add('logout', 'cli.help.logout')
    s.set_defaults(func=cmd_logout)

    s = add('whoami', 'cli.help.whoami')
    s.add_argument('--json', action='store_true', help=t('cli.help.json'))
    s.set_defaults(func=cmd_whoami)

    s = add('config', 'cli.help.config')
    s._positionals.title = t('cli.commands')
    csub = s.add_subparsers(dest='config_cmd', metavar=t('cli.metavar.command'))
    s.set_defaults(func=lambda args, cp=s: cp.print_help() or 2)
    for name, help_key, func in (('get', 'cli.help.config_get', cmd_config_get),
                                 ('set', 'cli.help.config_set', cmd_config_set)):
        c = _parser(csub.add_parser, 'cli.arguments', name=name, help=t(help_key), description=t(help_key))
        c.add_argument('key', metavar='KEY', help=t('cli.help.config_key'))
        if name == 'set':
            c.add_argument('value', metavar='VALUE', help=t('cli.help.config_value'))
        c.set_defaults(func=func)
    _extended_commands(sub)
    return p


def main(argv=None):
    safe_streams()              # 重定向到 cp1252 这类写不出中文的编码时换成「?」，不崩
    try:
        check_conflict(os.path.dirname(os.path.abspath(__file__)))
    except ConflictError as e:
        sys.stderr.write(t('cli.error', e) + '\n')
        return 1
    parser = build_parser()
    args = parser.parse_args(argv)
    args.json = bool(getattr(args, 'json', False) or getattr(args, 'top_json', False))
    if not getattr(args, 'func', None):
        parser.print_help()
        return 2
    QuafuError = _quafu_error()
    from .errors import LoginExpired, NotLoggedIn
    try:
        return args.func(args) or 0
    except (NotLoggedIn, LoginExpired) as e:
        # 不能交互又没登录：说明打到 stdout（计划任务、后台脚本常常只收 stdout），同时 SDK 已记了一条 WARNING 日志
        print(t('cli.error', e))
        return 1
    except QuafuError as e:
        sys.stderr.write(t('cli.error', e) + '\n')
        return 1
    except KeyboardInterrupt:
        sys.stderr.write('\n' + t('cli.interrupted') + '\n')
        return 130


if __name__ == '__main__':
    sys.exit(main())
