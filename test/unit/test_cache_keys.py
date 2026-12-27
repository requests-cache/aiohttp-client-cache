"""The cache_keys module is mostly covered indirectly via other tests.
This just contains tests for some extra edge cases not covered elsewhere.
"""

from __future__ import annotations

import tracemalloc
from copy import copy
from decimal import Decimal
from http.cookies import SimpleCookie
from json import dumps

import pytest
from aiohttp import BasicAuth, web
from multidict import MultiDict

from aiohttp_client_cache.backends import CacheBackend
from aiohttp_client_cache.cache_keys import create_key, encode_auth, encode_cookies
from aiohttp_client_cache.session import CachedSession

BODY_SIZE = 10 * 1024 * 1024


@pytest.mark.parametrize(
    'url, params',
    [
        ('https://example.com?foo=bar&param=1', None),
        ('https://example.com?foo=bar&param=1', {}),
        ('https://example.com?foo=bar&param=1&', {}),
        ('https://example.com?param=1&foo=bar', {}),
        ('https://example.com?param=1', {'foo': 'bar'}),
        ('https://example.com?foo=bar', {'param': '1'}),
        ('https://example.com', {'param': '1', 'foo': 'bar'}),
        ('https://example.com', {'foo': 'bar', 'param': '1'}),
        ('https://example.com', {'foo': 'bar', 'param': 1}),
        ('https://example.com?', {'foo': 'bar', 'param': '1'}),
        ('https://example.com?', (('foo', 'bar'), ('param', '1'))),
    ],
)
def test_normalize_url_params(url, params):
    """All of these variations should produce the same cache key"""
    original_params = copy(params) if params is not None else params
    cache_key = '17ac68009d0c70c25e7a7b1810a89683a84d437b009c0900c02fb2bb5b18c9f5'
    assert create_key('GET', url, params=params) == cache_key
    assert original_params == params  # Make sure we didn't modify the original params object


@pytest.mark.parametrize(
    'url, params',
    [
        ('https://example.com?param1=value1&param1=value2', {}),
        ('https://example.com?param1=value1', {'param1': 'value2'}),
        ('https://example.com', (('param1', 'value1'), ('param1', 'value2'))),
        ('https://example.com', MultiDict((('param1', 'value1'), ('param1', 'value2')))),
    ],
)
def test_encode_duplicate_params(url, params):
    """All means of providing request params with duplicate parameter names should result in a
    cache key distinct from a request with only one of that parameter name.
    """
    assert (
        create_key('GET', url, params=params)
        != create_key('GET', 'http://url.com?param1=value1')
        != create_key('GET', 'http://url.com?param1=value2')
    )


@pytest.mark.parametrize(
    'field, body',
    [
        ('data', {'foo': 'bar'}),
        ('json', {'foo': 'bar'}),
        ('data', '{"foo": "bar"}'),
        ('json', '{"foo": "bar"}'),
        ('data', b'{"foo": "bar"}'),
    ],
)
def test_encode_request_body(body, field):
    """JSON values and raw data bodies should produce cache keys"""
    cache_key = create_key('GET', 'https://example.com', **{field: body})
    assert isinstance(cache_key, str)


@pytest.mark.parametrize(
    'body_1, body_2',
    [
        ({'a': 'b&c=d'}, {'a': 'b', 'c': 'd'}),
        ({'a=b': 'c'}, {'a': 'b=c'}),
        ({'a': 1}, {'a': '1'}),
        ({'a': True}, {'a': 'True'}),
        ({'a': None}, {'a': 'None'}),
        ({'a': {'b': 1}}, {'a': "{'b': 1}"}),
        ({'a': [1]}, {'a': '[1]'}),
        ([1], '[1]'),
        (False, 0),
        ({}, []),
        ({}, None),
        ('', False),
    ],
)
def test_json_cache_keys_distinguish_bodies(body_1, body_2):
    assert create_key('POST', 'https://example.com', json=body_1) != create_key(
        'POST', 'https://example.com', json=body_2
    )


def test_json_cache_keys_preserve_object_order():
    assert create_key('POST', 'https://example.com', json={'a': 1, 'b': 2}) == create_key(
        'POST', 'https://example.com', json={'b': 2, 'a': 1}
    )


def test_json_cache_keys_preserve_ignored_parameters():
    body = {'ignored': 'first', 'value': 1}
    assert create_key(
        'POST', 'https://example.com', json=body, ignored_params=['ignored']
    ) == create_key(
        'POST',
        'https://example.com',
        json={'value': 1, 'ignored': 'second'},
        ignored_params=['ignored'],
    )
    assert body == {'ignored': 'first', 'value': 1}


def test_json_cache_keys_accept_mixed_object_keys():
    assert isinstance(create_key('POST', 'https://example.com', json={1: 'a', 'b': 2}), str)


@pytest.mark.parametrize('key, alias', [(False, 'false'), (True, 'true'), (None, 'null')])
def test_json_cache_keys_preserve_aliased_key_order(key, alias):
    assert create_key('POST', 'https://example.com', json={key: 1, alias: 2}) != create_key(
        'POST', 'https://example.com', json={alias: 2, key: 1}
    )


def test_json_cache_keys_use_custom_serializer():
    def serialize(body):
        return dumps(body, default=float)

    decimal_key = create_key(
        'POST', 'https://example.com', json={'a': Decimal('1.5')}, json_serialize=serialize
    )
    assert decimal_key == create_key('POST', 'https://example.com', json={'a': 1.5})
    assert decimal_key != create_key('POST', 'https://example.com', json={'a': '1.5'})


@pytest.mark.parametrize(
    'request_1, request_2',
    [
        ({'data': b'false'}, {'json': False}),
        ({'data': '"a"'}, {'json': 'a'}),
        ({'data': b'x=1'}, {'headers': {'x': '1'}}),
    ],
)
def test_cache_key_components_do_not_run_together(request_1, request_2):
    assert create_key(
        'POST', 'https://example.com', include_headers=True, **request_1
    ) != create_key('POST', 'https://example.com', include_headers=True, **request_2)


@pytest.mark.parametrize(
    'data_1, data_2',
    [
        (b'x', 'x'),
        ({'a': 1}, 'a=1'),
        ({'a': 'b&c=d'}, {'a': 'b', 'c': 'd'}),
        ({}, b''),
        (b'', ''),
        ('', None),
        ({'a': b'x'}, {'a': 'x'}),
        ({'a': b'x', 'b': 'y'}, {'a': b'x', 'b': b'y'}),
        ({'a': [1, 2]}, {'a': '[1, 2]'}),
        ([('a', 'x')], "[('a', 'x')]"),
    ],
)
def test_data_cache_keys_distinguish_bodies(data_1, data_2):
    assert create_key('POST', 'https://example.com', data=data_1) != create_key(
        'POST', 'https://example.com', data=data_2
    )


@pytest.mark.parametrize(
    'data_1, data_2',
    [
        (bytearray(b'x'), b'x'),
        ({'a': 1}, {'a': '1'}),
        ({'a': '1', 'b': '2'}, {'b': '2', 'a': '1'}),
        ({'a': [1, 2]}, MultiDict([('a', 1), ('a', 2)])),
        ({'a': b'x'}, {'a': bytearray(b'x')}),
    ],
)
def test_data_cache_keys_match_equivalent_bodies(data_1, data_2):
    assert create_key('POST', 'https://example.com', data=data_1) == create_key(
        'POST', 'https://example.com', data=data_2
    )


@pytest.mark.parametrize(
    'make_data',
    [
        lambda body: body,
        bytearray,
        lambda body: {'a': memoryview(body)},
    ],
    ids=['bytes', 'bytearray', 'multipart'],
)
def test_data_cache_keys_do_not_copy_body(make_data):
    data = make_data(bytes(BODY_SIZE))
    tracemalloc.start()
    try:
        create_key('POST', 'https://example.com', data=data)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < BODY_SIZE // 10


@pytest.mark.asyncio
@pytest.mark.filterwarnings('ignore:In v4, passing bytes:DeprecationWarning')
@pytest.mark.parametrize(
    'data_1, data_2',
    [
        ({'a': b'x'}, {'a': 'x'}),
        ({'a': [1, 2]}, {'a': '[1, 2]'}),
    ],
)
async def test_data_bodies_sent_differently_cache_separately(aiohttp_server, data_1, data_2):
    async def echo(request):
        body = '' if request.content_type.startswith('multipart/') else await request.text()
        return web.Response(text=f'{request.content_type} {body}')

    app = web.Application()
    app.router.add_post('/', echo)
    server = await aiohttp_server(app)
    async with CachedSession(cache=CacheBackend(allowed_methods=['POST'])) as session:
        response_1 = await session.post(server.make_url('/'), data=data_1)
        response_2 = await session.post(server.make_url('/'), data=data_2)
        assert not response_2.from_cache
        assert await response_1.text() != await response_2.text()


@pytest.mark.filterwarnings('ignore:.*auth.*:DeprecationWarning')
def test_auth_in_cache_key_with_include_headers():
    url = 'https://example.com'
    key_1 = create_key('GET', url, include_headers=True, auth=BasicAuth('user', 'pass-1'))
    key_2 = create_key('GET', url, include_headers=True, auth=BasicAuth('user', 'pass-2'))
    assert key_1 != key_2
    assert key_1 == create_key('GET', url, include_headers=True, auth=BasicAuth('user', 'pass-1'))
    assert key_1 != create_key('GET', url, include_headers=True)


def test_cookies_in_cache_key_with_include_headers():
    url = 'https://example.com'
    key_1 = create_key('GET', url, include_headers=True, cookies={'session': '1', 'theme': 'dark'})
    key_2 = create_key('GET', url, include_headers=True, cookies={'session': '2', 'theme': 'dark'})
    assert key_1 != key_2
    assert key_1 == create_key(
        'GET', url, include_headers=True, cookies={'theme': 'dark', 'session': '1'}
    )
    assert key_1 == create_key(
        'GET', url, include_headers=True, cookies=[('theme', 'dark'), ('session', '1')]
    )
    assert key_1 != create_key('GET', url, include_headers=True)


@pytest.mark.filterwarnings('ignore:.*auth.*:DeprecationWarning')
@pytest.mark.parametrize(
    'auth, expected',
    [
        (BasicAuth('user', 'pass'), b'Basic dXNlcjpwYXNz'),
        (b'Basic dXNlcjpwYXNz', b'Basic dXNlcjpwYXNz'),
        (bytearray(b'Basic dXNlcjpwYXNz'), b'Basic dXNlcjpwYXNz'),
        ('Basic dXNlcjpwYXNz', b'Basic dXNlcjpwYXNz'),
        (('user', 'pass'), b'user:pass'),
        (['user', 'pass'], b'user:pass'),
        (12345, b'12345'),
    ],
)
def test_encode_auth(auth, expected):
    assert encode_auth(auth) == expected


def test_encode_cookies_forms_match_effective_values():
    simple = SimpleCookie()
    simple['session'] = '1'
    simple['session']['expires'] = 'Wed, 01 Jan 2030 00:00:00 GMT'
    simple['theme'] = 'dark'
    expected = b'session=1&theme=dark'
    assert encode_cookies({'session': '1', 'theme': 'dark'}) == expected
    assert encode_cookies([('theme', 'dark'), ('session', '1')]) == expected
    assert encode_cookies(simple) == expected
    assert encode_cookies({'session': simple['session'], 'theme': 'dark'}) == expected
    assert encode_cookies([('session', simple['session']), ('theme', 'dark')]) == expected


@pytest.mark.filterwarnings('ignore:.*auth.*:DeprecationWarning')
def test_auth_and_cookies_not_in_cache_key_without_include_headers():
    url = 'https://example.com'
    assert create_key('GET', url, auth=BasicAuth('user', 'pass')) == create_key('GET', url)
    assert create_key('GET', url, cookies={'session': '1'}) == create_key('GET', url)


@pytest.mark.filterwarnings('ignore:.*auth.*:DeprecationWarning')
@pytest.mark.parametrize(
    'ignored_params, kwargs_1, kwargs_2',
    [
        (
            ['Authorization'],
            {'auth': BasicAuth('user', 'pass-1')},
            {'auth': BasicAuth('user', 'pass-2')},
        ),
        (['auth'], {'auth': BasicAuth('user', 'pass-1')}, {'auth': BasicAuth('user', 'pass-2')}),
        (['Cookie'], {'cookies': {'session': '1'}}, {'cookies': {'session': '2'}}),
        (['cookies'], {'cookies': {'session': '1'}}, {'cookies': {'session': '2'}}),
    ],
)
def test_auth_and_cookies_respect_ignored_params(ignored_params, kwargs_1, kwargs_2):
    url = 'https://example.com'
    assert create_key(
        'GET', url, include_headers=True, ignored_params=ignored_params, **kwargs_1
    ) == create_key('GET', url, include_headers=True, ignored_params=ignored_params, **kwargs_2)
    # Ignoring one component must not ignore the other.
    other_1 = (
        {'cookies': {'session': '1'}}
        if 'auth' in kwargs_1
        else {'auth': BasicAuth('user', 'pass-1')}
    )
    other_2 = (
        {'cookies': {'session': '2'}}
        if 'auth' in kwargs_1
        else {'auth': BasicAuth('user', 'pass-2')}
    )
    assert create_key(
        'GET', url, include_headers=True, ignored_params=ignored_params, **other_1
    ) != create_key('GET', url, include_headers=True, ignored_params=ignored_params, **other_2)


@pytest.mark.filterwarnings('ignore:.*auth.*:DeprecationWarning')
@pytest.mark.parametrize('vary', ['auth', 'cookies'])
async def test_auth_and_cookies_cache_separately(aiohttp_server, vary):
    upstream_requests = 0

    async def echo(request):
        nonlocal upstream_requests
        upstream_requests += 1
        return web.Response(
            text=f'{request.headers.get("Authorization", "")} {request.headers.get("Cookie", "")}'
        )

    app = web.Application()
    app.router.add_get('/', echo)
    server = await aiohttp_server(app)
    if vary == 'auth':
        kwargs_1 = {'auth': BasicAuth('user', 'pass-1')}
        kwargs_2 = {'auth': BasicAuth('user', 'pass-2')}
    else:
        kwargs_1 = {'cookies': {'session': '1'}}
        kwargs_2 = {'cookies': {'session': '2'}}

    async with CachedSession(cache=CacheBackend(include_headers=True)) as session:
        response_1 = await session.get(server.make_url('/'), **kwargs_1)
        response_2 = await session.get(server.make_url('/'), **kwargs_2)
        assert not response_2.from_cache
        assert await response_1.text() != await response_2.text()
        assert upstream_requests == 2

        response_3 = await session.get(server.make_url('/'), **kwargs_2)
        assert response_3.from_cache
        assert upstream_requests == 2

        response_4 = await session.get(server.make_url('/'), **kwargs_1)
        assert response_4.from_cache
        assert upstream_requests == 2


@pytest.mark.filterwarnings('ignore:.*auth.*:DeprecationWarning')
@pytest.mark.parametrize('vary', ['auth', 'cookies'])
async def test_session_level_auth_and_cookies_cache_separately(aiohttp_server, vary):
    upstream_requests = 0

    async def echo(request):
        nonlocal upstream_requests
        upstream_requests += 1
        return web.Response(
            text=f'{request.headers.get("Authorization", "")} {request.headers.get("Cookie", "")}'
        )

    app = web.Application()
    app.router.add_get('/', echo)
    server = await aiohttp_server(app)
    cache = CacheBackend(include_headers=True)
    if vary == 'auth':
        session_kwargs_1 = {'auth': BasicAuth('user', 'pass-1')}
        session_kwargs_2 = {'auth': BasicAuth('user', 'pass-2')}
    else:
        session_kwargs_1 = {'cookies': {'session': '1'}}
        session_kwargs_2 = {'cookies': {'session': '2'}}

    async with CachedSession(cache=cache, **session_kwargs_1) as session:
        response_1 = await session.get(server.make_url('/'))
        assert not response_1.from_cache
    async with CachedSession(cache=cache, **session_kwargs_2) as session:
        response_2 = await session.get(server.make_url('/'))
        assert not response_2.from_cache
        assert await response_1.text() != await response_2.text()
        assert upstream_requests == 2

        response_3 = await session.get(server.make_url('/'))
        assert response_3.from_cache
        assert upstream_requests == 2


async def test_per_request_cookies_override_session_cookies_in_cache_key(aiohttp_server):
    upstream_requests = 0

    async def echo(request):
        nonlocal upstream_requests
        upstream_requests += 1
        return web.Response(text=request.headers.get('Cookie', ''))

    app = web.Application()
    app.router.add_get('/', echo)
    server = await aiohttp_server(app)

    async with CachedSession(
        cache=CacheBackend(include_headers=True), cookies={'session': '1', 'theme': 'dark'}
    ) as session:
        response_1 = await session.get(server.make_url('/'))
        assert await response_1.text() == 'session=1; theme=dark'

        response_2 = await session.get(server.make_url('/'), cookies={'session': '2'})
        assert not response_2.from_cache
        assert await response_2.text() == 'session=2; theme=dark'
        assert upstream_requests == 2

        response_3 = await session.get(server.make_url('/'), cookies={'session': '2'})
        assert response_3.from_cache
        assert upstream_requests == 2


def test_session_cookies_merged_in_cache_key():
    """Session (jar) cookies key like per-request ones, and per-request
    cookies override session cookies of the same name.
    """
    url = 'https://example.com'
    key = create_key(
        'GET', url, include_headers=True, session_cookies={'session': '1', 'theme': 'dark'}
    )
    assert key == create_key(
        'GET', url, include_headers=True, cookies={'session': '1', 'theme': 'dark'}
    )
    assert key == create_key(
        'GET',
        url,
        include_headers=True,
        session_cookies={'session': 'old', 'theme': 'dark'},
        cookies={'session': '1'},
    )
    assert key != create_key(
        'GET', url, include_headers=True, session_cookies={'session': '2', 'theme': 'dark'}
    )
    assert create_key('GET', url, session_cookies={'session': '1'}) == create_key('GET', url)


def test_create_key_positional_include_headers_unchanged():
    """Existing positional calls keep include_headers in its old position"""
    url = 'https://example.com'
    headers = {'Accept': 'application/json'}
    positional = create_key('GET', url, None, None, None, headers, True)
    assert positional == create_key('GET', url, headers=headers, include_headers=True)
    assert positional != create_key('GET', url, headers=headers)
