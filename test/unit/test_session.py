from __future__ import annotations

import json
from decimal import Decimal
from functools import partial
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import ClientResponse, CookieJar, web
from yarl import URL

from aiohttp_client_cache.backends import CacheBackend, SQLiteBackend
from aiohttp_client_cache.response import CachedResponse
from aiohttp_client_cache.session import CachedSession, CacheMixin, ClientSession

pytestmark = [pytest.mark.asyncio]


@pytest.mark.parametrize('persistent', [False, True])
async def test_session_json_custom_loader(aiohttp_server, tmp_path, persistent):
    requests = 0

    async def handler(request):
        nonlocal requests
        requests += 1
        return web.Response(text='{"value": 1.234567890123456789}', content_type='application/json')

    app = web.Application()
    app.router.add_get('/', handler)
    url = (await aiohttp_server(app)).make_url('/')
    cache = (
        SQLiteBackend(cache_name=str(tmp_path / 'responses'), autoclose=True)
        if persistent
        else CacheBackend(autoclose=True)
    )
    loads = partial(json.loads, parse_float=Decimal)
    async with CachedSession(cache=cache) as session:
        for from_cache in (False, True):
            response = await session.get(url)
            assert response.from_cache is from_cache
            assert await response.json(loads=loads) == {'value': Decimal('1.234567890123456789')}
        assert requests == 1


@pytest.mark.parametrize(
    'expires, expire_after, from_cache',
    [
        ('0', None, False),
        ('-1', None, False),
        ('0', 60, True),
        ('Fri, 01 Jan 2100 00:00:00 GMT', None, True),
    ],
)
async def test_session__expires_header(aiohttp_server, expires, expire_after, from_cache):
    async def handler(request):
        return web.Response(headers={'Expires': expires})

    app = web.Application()
    app.router.add_get('/', handler)
    url = (await aiohttp_server(app)).make_url('/')
    cache = CacheBackend(cache_control=True, expire_after=expire_after)
    async with CachedSession(cache=cache) as session:
        assert (await session.get(url)).from_cache is False
        assert (await session.get(url)).from_cache is from_cache


aiohttp_314 = tuple(int(x) for x in aiohttp.__version__.split('.')[:2]) >= (3, 14)
extra_args = {'stream_writer': MagicMock()} if aiohttp_314 else {}
FakeCachedResponse = CachedResponse(method='GET', reason='OK', status=200, url='url', version='1.1')
FakeClientResponse = ClientResponse(
    method='GET',
    url=URL('http://example.com'),
    writer=None,
    continue100=None,
    timer=None,  # type: ignore[arg-type]
    request_info=None,  # type: ignore[arg-type]
    traces=None,  # type: ignore[arg-type]
    # loop=asyncio.get_event_loop(),
    loop=MagicMock(),
    session=None,  # type: ignore[arg-type]
    **extra_args,  # type: ignore[arg-type]
)


async def test_session__init_kwargs():
    cookie_jar = MagicMock()
    base_url = 'https://test.com'

    async with CachedSession(
        cache=MagicMock(spec=CacheBackend), base_url=base_url, cookie_jar=cookie_jar
    ) as session:
        assert session._base_url == URL(base_url)
        assert session._cookie_jar is cookie_jar


async def test_custom_session__init_kwargs():
    """Ensure ClientSession kwargs are passed through even with a custom class with modified init
    signature
    """

    class CustomSession(CachedSession, ClientSession):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)

    cookie_jar = MagicMock()
    base_url = 'https://test.com'

    async with CustomSession(
        cache=MagicMock(spec=CacheBackend), base_url=base_url, cookie_jar=cookie_jar
    ) as session:
        assert session._base_url == URL(base_url)
        assert session._cookie_jar is cookie_jar


async def test_session__init_posarg():
    base_url = 'https://test.com'
    async with CachedSession(base_url, cache=MagicMock(spec=CacheBackend)) as session:
        assert session._base_url == URL(base_url)


@patch.object(ClientSession, '_request', return_value=FakeCachedResponse)
async def test_session__cache_hit(mock_request):
    cache = MagicMock(spec=CacheBackend)
    response = AsyncMock(is_expired=False, url=URL('https://test.com'))
    cache.request.return_value = response

    async with CachedSession(cache=cache) as session:
        await session.get('http://test.url')

    assert mock_request.called is False


@patch.object(ClientSession, '_request', return_value=FakeCachedResponse)
async def test_session__cache_expired_or_invalid(mock_request):
    cache = MagicMock(spec=CacheBackend)
    cache.request.return_value = None

    async with CachedSession(cache=cache) as session:
        await session.get('http://test.url')

    assert mock_request.called is True


@patch.object(ClientSession, '_request', return_value=FakeCachedResponse)
async def test_session__cache_miss(mock_request):
    cache = MagicMock(spec=CacheBackend)
    cache.request.return_value = None

    async with CachedSession(cache=cache) as session:
        await session.get('http://test.url')

    assert mock_request.called is True


@patch.object(ClientSession, '_request', return_value=FakeCachedResponse)
async def test_session__request_expire_after(mock_request):
    cache = MagicMock(spec=CacheBackend)
    cache.request.return_value = None

    async with CachedSession(cache=cache) as session:
        await session.get('http://test.url', expire_after=10)

    assert mock_request.called is True
    assert 'expire_after' not in mock_request.call_args


@patch.object(ClientSession, '_request', return_value=FakeClientResponse)
async def test_session__default_attrs(mock_request):
    cache = MagicMock(spec=CacheBackend)
    cache.request.return_value = None

    async with CachedSession(cache=cache) as session:
        response = await session.get('http://test.url')

    assert response.from_cache is False and response.is_expired is False


@pytest.mark.parametrize(
    'params',
    [
        {'param': 'value'},  # Dict of strings
        {'param': 4.2},  # Dict of floats
        (('param', 'value'),),  # Tuple of (key, value) pairs
        'param',  # string
    ],
)
@patch.object(ClientSession, '_request', return_value=FakeClientResponse)
async def test_all_param_types(mock_request, params) -> None:
    """Ensure that CachedSession.request() accepts all the same parameter types as aiohttp"""
    cache = MagicMock(spec=CacheBackend)
    cache.request.return_value = None

    async with CachedSession(cache=cache) as session:
        response = await session.get('http://test.url', params=params)

    assert response.from_cache is False


@patch.object(ClientSession, '_request', return_value=FakeCachedResponse)
async def test_session__cookies(mock_request):
    cache = MagicMock(spec=CacheBackend)
    response = AsyncMock(
        is_expired=False,
        url=URL('https://test.com'),
        cookies=SimpleCookie({'test_cookie': 'value'}),
    )
    cache.request.return_value = response

    async with CachedSession(cache=cache) as session:
        session.cookie_jar.clear()
        await session.get('http://test.url')
        cookies = session.cookie_jar.filter_cookies(URL('https://test.com'))

    assert cookies['test_cookie'].value == 'value'


@pytest.mark.parametrize(
    'cache_kwargs, expected_cookies',
    [
        ({}, {'sid': 'old', 'redirect_cookie': 'value'}),
        ({'restore_cookies': False}, {'sid': 'new'}),
    ],
    ids=['default', 'disabled'],
)
@pytest.mark.parametrize('refresh', [False, True], ids=['cache-hit', 'no-validator'])
async def test_session__cookie_restoration(aiohttp_server, cache_kwargs, expected_cookies, refresh):
    async def redirect(request):
        response = web.HTTPFound('/intermediate')
        response.set_cookie('redirect_cookie', 'first')
        raise response

    async def intermediate(request):
        response = web.HTTPFound('/content')
        response.set_cookie('redirect_cookie', 'value')
        response.set_cookie('sid', 'redirect')
        raise response

    async def content(request):
        response = web.Response()
        response.set_cookie('sid', 'old')
        return response

    app = web.Application()
    app.router.add_get('/redirect', redirect)
    app.router.add_get('/intermediate', intermediate)
    app.router.add_get('/content', content)
    url = (await aiohttp_server(app)).make_url('/redirect')

    cache = CacheBackend(**cache_kwargs)
    async with CachedSession(cache=cache, cookie_jar=CookieJar(unsafe=True)) as session:
        response = await session.get(url)
        assert response.from_cache is False
        cookies = session.cookie_jar.filter_cookies(url)
        assert {name: cookie.value for name, cookie in cookies.items()} == {
            'sid': 'old',
            'redirect_cookie': 'value',
        }

        session.cookie_jar.clear()
        session.cookie_jar.update_cookies({'sid': 'new'}, url)
        response = await session.get(url, refresh=refresh)
        assert response.from_cache is True
        assert len(response.history) == 2
        cookies = session.cookie_jar.filter_cookies(url)
        assert {name: cookie.value for name, cookie in cookies.items()} == expected_cookies


@pytest.mark.parametrize(
    'refresh_status, refresh_cookie, expected_sid',
    [(200, 'fresh', 'fresh'), (304, None, 'new'), (304, 'fresh', 'fresh')],
    ids=['modified', 'not-modified', 'not-modified-with-cookie'],
)
@pytest.mark.parametrize(
    'cache_kwargs', [{}, {'restore_cookies': False}], ids=['default', 'disabled']
)
async def test_session__refresh_cookies(
    aiohttp_server, refresh_status, refresh_cookie, expected_sid, cache_kwargs
):
    request_etags = []

    async def content(request):
        request_etags.append(request.headers.get('If-None-Match'))
        if request_etags[-1] == '"v1"':
            response = web.Response(
                status=refresh_status, text='updated content' if refresh_status == 200 else None
            )
            if refresh_cookie is not None:
                response.set_cookie('sid', refresh_cookie)
        else:
            response = web.Response(headers={'ETag': '"v1"'}, text='original content')
            response.set_cookie('sid', 'old')
        return response

    app = web.Application()
    app.router.add_get('/', content)
    url = (await aiohttp_server(app)).make_url('/')

    cache = CacheBackend(**cache_kwargs)
    async with CachedSession(cache=cache, cookie_jar=CookieJar(unsafe=True)) as session:
        response = await session.get(url)
        assert response.from_cache is False
        assert session.cookie_jar.filter_cookies(url)['sid'].value == 'old'

        session.cookie_jar.update_cookies({'sid': 'new'}, url)
        response = await session.get(url, refresh=True)
        assert request_etags == [None, '"v1"']
        assert response.from_cache is (refresh_status == 304)
        assert await response.text() == (
            'original content' if refresh_status == 304 else 'updated content'
        )
        assert session.cookie_jar.filter_cookies(url)['sid'].value == expected_sid


@patch.object(ClientSession, '_request', return_value=FakeCachedResponse)
async def test_session__redirect_cookies(mock_request):
    cache = MagicMock(spec=CacheBackend)
    redirect = MagicMock(
        url=URL('https://redirect.com'), cookies=SimpleCookie({'redirect_cookie': 'value'})
    )
    response = AsyncMock(
        is_expired=False, url=URL('https://test.com'), cookies=None, history=[redirect]
    )
    cache.request.return_value = response

    async with CachedSession(cache=cache) as session:
        session.cookie_jar.clear()
        await session.get('http://test.url')
        cookies = session.cookie_jar.filter_cookies(URL('https://redirect.com'))

    assert cookies['redirect_cookie'].value == 'value'


@patch.object(ClientSession, '_request', return_value=FakeCachedResponse)
async def test_session__empty_cookies(mock_request):
    """Previous versions didn't set cookies if they were empty. Just make sure it doesn't explode."""
    cache = MagicMock(spec=CacheBackend)
    response = AsyncMock(is_expired=False, url=URL('https://test.com'), cookies=None)
    cache.request.return_value = response

    async with CachedSession(cache=cache) as session:
        session.cookie_jar.clear()
        await session.get('http://test.url')
        assert not session.cookie_jar.filter_cookies(URL('https://test.com'))


@patch.object(ClientSession, '_request', return_value=FakeCachedResponse)
async def test_mixin(mock_request):
    """Ensure that CacheMixin can be used as a mixin with a custom session class"""

    class CustomSession(CacheMixin, ClientSession):
        pass

    cache = MagicMock(spec=CacheBackend)
    response = AsyncMock(is_expired=False, url=URL('https://test.com'))
    cache.request.return_value = response

    async with CustomSession(cache=cache) as session:
        await session.get('http://test.url')

    assert mock_request.called is False


@patch.object(ClientSession, '_request', return_value=FakeClientResponse)
async def test_session__locks_do_not_leak(mock_request):
    """Locks are only needed while requests are actively contending for a cache key, so distinct
    keys should not accumulate indefinitely.
    """
    cache = MagicMock(spec=CacheBackend)
    cache.request.return_value = None
    cache.create_key.side_effect = lambda method, url, **kwargs: str(url)

    async with CachedSession(cache=cache) as session:
        for i in range(1000):
            await session.get(f'http://test.url/{i}')

        assert len(session._locks) == 0


@patch.object(ClientSession, '_request', return_value=FakeCachedResponse)
async def test_session__cache_include_headers(mock_request):
    async with CachedSession(cache=CacheBackend(include_headers=True)) as session:
        await session.get('https://test.com')

        assert mock_request.called is True
        mock_request.called = False

        session.headers.update({'key': 'value'})
        await session.get('https://test.com')

        assert mock_request.called is True


async def test_session_url_helpers_include_session_headers(aiohttp_server):
    async def ok(request):
        return web.Response()

    app = web.Application()
    app.router.add_get('/', ok)
    server = await aiohttp_server(app)
    url = server.make_url('/')
    cache = CacheBackend(include_headers=True)
    async with CachedSession(cache=cache, headers={'X-Test': '1'}) as session:
        await session.get(url)
        assert await session.has_url(url)
        await session.delete_url(url)
        assert await cache.responses.size() == 0


async def test_session__base_url_in_cache_key(aiohttp_server):
    base_urls = []
    for text in ['a', 'b']:

        async def handler(request, text=text):
            return web.Response(text=text)

        app = web.Application()
        app.router.add_get('/x', handler)
        base_urls.append((await aiohttp_server(app)).make_url('/'))

    cache = CacheBackend()
    for base_url, expected_text in zip(base_urls, ['a', 'b'], strict=True):
        async with CachedSession(base_url, cache=cache) as session:
            response = await session.get('/x')
            assert await response.text() == expected_text
            assert response.from_cache is False
            assert await session.has_url('/x')
            assert await session.has_url(base_url / 'x')

    async with CachedSession(base_urls[0], cache=cache) as session:
        await session.delete_url('/x')
        assert not await cache.has_url(base_urls[0] / 'x')
        assert await cache.has_url(base_urls[1] / 'x')


@pytest.mark.parametrize('cache_control', [True, False])
async def test_session__cross_origin_redirect(aiohttp_server, cache_control):
    """A redirect to another origin should not cache that origin's response for the original URL,
    so the original URL is requested again once it stops redirecting
    """
    a_redirects = True

    async def handle_a(request):
        if a_redirects:
            raise web.HTTPFound(b_url, headers={'Cache-Control': 'no-store'})
        return web.Response(text='A-real-content', headers={'Cache-Control': 'no-store'})

    async def handle_b(request):
        return web.Response(
            text='B-attacker-content', headers={'Cache-Control': 'public, max-age=31536000'}
        )

    app_a, app_b = web.Application(), web.Application()
    app_a.router.add_get('/direct', handle_a)
    app_b.router.add_get('/content', handle_b)
    a_url = (await aiohttp_server(app_a)).make_url('/direct')
    b_url = (await aiohttp_server(app_b)).make_url('/content')

    async with CachedSession(cache=CacheBackend(cache_control=cache_control)) as session:
        response = await session.get(a_url)
        assert await response.text() == 'B-attacker-content'
        assert not await session.cache.has_url(a_url)

        # The final response is still cached under its own URL
        response = await session.get(b_url)
        assert response.from_cache is True

        a_redirects = False
        response = await session.get(a_url)
        assert await response.text() == 'A-real-content'
        assert response.from_cache is False


async def test_session__same_origin_redirect(aiohttp_server):
    """A same-origin redirect should still be cached for the original URL"""

    async def handle_redirect(request):
        raise web.HTTPFound('/content')

    async def handle_content(request):
        return web.Response(text='content')

    app = web.Application()
    app.router.add_get('/redirect', handle_redirect)
    app.router.add_get('/content', handle_content)
    url = (await aiohttp_server(app)).make_url('/redirect')

    async with CachedSession(cache=CacheBackend()) as session:
        await session.get(url)
        response = await session.get(url)
        assert await response.text() == 'content'
        assert response.from_cache is True


async def test_cache_key_kwargs__unsafe_cookie_jar_localhost():
    """Cookies an unsafe jar sends to localhost must reach the cache key,
    not be silently dropped by filter_cookies().
    """
    url = URL('http://localhost/')
    async with CachedSession(
        cache=CacheBackend(include_headers=True), cookie_jar=CookieJar(unsafe=True)
    ) as session:
        session.cookie_jar.update_cookies({'sid': '1'}, url)
        key_kwargs = session._cache_key_kwargs(url)
    assert key_kwargs['session_cookies'] == {'sid': '1'}


async def test_cache_key_kwargs__dummy_cookie_jar():
    """Sessions with a DummyCookieJar (no unsafe attr) must not fail"""
    async with CachedSession(
        cache=CacheBackend(include_headers=True), cookie_jar=aiohttp.DummyCookieJar()
    ) as session:
        key_kwargs = session._cache_key_kwargs(URL('http://localhost/'))
    assert 'session_cookies' not in key_kwargs
