"""Validation for the JSON Schema keywords used by the bundled operations."""

import json
import math
from functools import lru_cache
from importlib.resources import files

from ._i18n import t
from .errors import BadRequest


@lru_cache(maxsize=1)
def manifest():
    """Internal read-only manifest. The public function returns a fresh copy."""
    return json.loads(files(__package__).joinpath('capabilities.json').read_text(encoding='utf-8'))


@lru_cache(maxsize=1)
def operations_by_id():
    return {item['id']: item for item in manifest()['capabilities']}


_TYPES = {
    'object': lambda x: isinstance(x, dict),
    'array': lambda x: isinstance(x, list),
    'string': lambda x: isinstance(x, str),
    'integer': lambda x: type(x) is int,
    'number': lambda x: type(x) is int or (type(x) is float and math.isfinite(x)),
    'boolean': lambda x: type(x) is bool,
    'null': lambda x: x is None,
}


def _fail(path, rule):
    raise BadRequest(t('ops.invalid_value', path, rule), code='invalid_params')


def validate(value, schema, path='params'):
    """Validate one JSON value. Defaults are applied separately to top-level inputs."""
    kinds = schema.get('type', ())
    if isinstance(kinds, str):
        kinds = (kinds,)
    if kinds and not any(_TYPES[kind](value) for kind in kinds):
        _fail(path, ' | '.join(kinds))
    choices = schema.get('enum')
    if choices is not None and value not in choices:
        _fail(path, ' | '.join(map(str, choices)))
    for key, invalid in (
        ('minimum', lambda n: value < n),
        ('maximum', lambda n: value > n),
        ('minLength', lambda n: len(value.strip()) < n),
        ('minItems', lambda n: len(value) < n),
    ):
        if key in schema and value is not None and invalid(schema[key]):
            _fail(path, '%s %s' % (key, schema[key]))
    if isinstance(value, dict):
        props = schema.get('properties', {})
        for key in schema.get('required', ()):
            if key not in value:
                raise BadRequest(t('ops.required', key), code='invalid_params')
        for key, item in value.items():
            if key in props:
                validate(item, props[key], path + '.' + key)
            elif schema.get('additionalProperties') is False:
                raise BadRequest(t('ops.unknown_parameter', key), code='invalid_params')
    if isinstance(value, list) and 'items' in schema:
        for index, item in enumerate(value):
            validate(item, schema['items'], '%s[%d]' % (path, index))
    for rule in ('oneOf', 'anyOf'):
        if rule not in schema:
            continue
        options = schema[rule]
        matches = 0
        for option in options:
            try:
                validate(value, option, path)
            except BadRequest:
                continue
            matches += 1
        if rule == 'oneOf' and matches != 1:
            names = ', '.join('/'.join(option['required']) for option in options)
            raise BadRequest(t('ops.one_of', names), code='invalid_params')
        if not matches:
            raise BadRequest(t('ops.no_format', path), code='invalid_params')


def parameters(op_id, params):
    entry = operations_by_id().get(op_id) if isinstance(op_id, str) else None
    if entry is None:
        raise BadRequest(t('ops.unknown', op_id), code='unknown_operation')
    schema = entry['input_schema']
    if params is None:
        params = {}
    if not isinstance(params, dict) or any(not isinstance(key, str) for key in params):
        raise BadRequest(t('ops.params_json'), code='invalid_params')
    try:
        params = json.loads(json.dumps(params, allow_nan=False))
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise BadRequest(t('ops.params_json'), code='invalid_params') from None
    validate(params, schema)
    defaults = {name: prop['default'] for name, prop in schema['properties'].items() if 'default' in prop}
    return dict(defaults, **params)
