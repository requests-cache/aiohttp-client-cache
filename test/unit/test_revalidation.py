"""Conditional HTTP requests must update only the identified stored representation."""

import gzip
from datetime import timedelta

import pytest
from aiohttp import CookieJar, web
from multidict import CIMultiDict

from aiohttp_client_cache.backends import CacheBackend, SQLiteBackend
from aiohttp_client_cache.cache_control import utcnow
from aiohttp_client_cache.session import CachedSession

pytestmark = pytest.mark.asyncio
DATE = 'Wed, 21 Oct 2015 07:28:00 GMT'


@pytest.fixture(params=['memory', 'sqlite'])
def cache(request, tmp_path):
    options = {'cache_control': True, 'autoclose': True}
    if request.param == 'sqlite':
        return SQLiteBackend(cache_name=str(tmp_path / 'responses'), **options)
    return CacheBackend(**options)


async def start_server(aiohttp_server, responses):
    requests = []

    async def handler(request):
        requests.append(request.headers.copy())
        status, headers, body = responses[min(len(requests) - 1, len(responses) - 1)]
        return web.Response(status=status, headers=headers, text=body)

    app = web.Application()
    app.router.add_route('*', '/', handler)
    return (await aiohttp_server(app)).make_url('/'), requests


@pytest.mark.parametrize(
    'stored,validated',
    [
        ({'ETag': '"v1"'}, {'ETag': '"v1"'}),
        ({'ETag': '"v1"'}, {'ETag': 'W/"v1"'}),
        ({'ETag': 'W/"v1"'}, {'ETag': 'W/"v1"'}),
        ({'Last-Modified': DATE}, {'Last-Modified': DATE}),
    ],
    ids=['strong-etag', 'weak-against-strong', 'weak-etag', 'last-modified'],
)
async def test_compatible_validators_update_stored_metadata(
    aiohttp_server, cache, stored, validated
):
    initial = CIMultiDict(
        {**stored, 'Cache-Control': 'max-age=10', 'X-Metadata': 'old', 'X-Keep': 'kept'}
    )
    initial.add('X-Repeated', 'old one')
    initial.add('x-repeated', 'old two')
    refreshed = CIMultiDict({**validated, 'Cache-Control': 'max-age=600', 'x-metadata': 'new'})
    refreshed.add('X-Repeated', 'one')
    refreshed.add('X-Repeated', 'two')
    url, requests = await start_server(
        aiohttp_server, [(200, initial, 'body'), (304, refreshed, None)]
    )
    async with CachedSession(cache=cache) as session:
        first = await session.get(url)
        old = await cache.get_response(cache.create_key('GET', url))
        old_expiration = old.expires
        response = await session.get(url, refresh=True)
        assert response.status == first.status == 200
        assert response.from_cache
        assert await response.text() == 'body'
        assert response.headers['X-Metadata'] == 'new'
        assert response.headers.getall('X-Repeated') == ['one', 'two']
        assert response.headers['X-Keep'] == 'kept'
        saved = await cache.responses.read(cache.create_key('GET', url))
        assert saved.headers == response.headers
        assert 588 < (saved.expires - old_expiration).total_seconds() < 592
        assert (await session.get(url)).headers['X-Metadata'] == 'new'
        assert len(requests) == 2


@pytest.mark.parametrize(
    'stored,validated',
    [
        ({'ETag': '"v1"'}, {'ETag': '"v2"'}),
        ({'ETag': 'W/"v1"'}, {'ETag': '"v1"'}),
        ({'Last-Modified': DATE}, {'ETag': '"v2"', 'Last-Modified': DATE}),
        ({'ETag': '"v1"'}, {'ETag': 'W/"v2"'}),
    ],
    ids=['strong-mismatch', 'strong-not-stored', 'strong-precedes-date', 'weak-mismatch'],
)
async def test_incompatible_validators_retry_once(aiohttp_server, cache, stored, validated):
    url, requests = await start_server(
        aiohttp_server,
        [
            (200, {**stored, 'X-Metadata': 'old'}, 'old body'),
            (304, {**validated, 'X-Metadata': 'wrong'}, None),
            (200, {'ETag': '"v3"', 'X-Metadata': 'fresh'}, 'fresh body'),
        ],
    )
    async with CachedSession(cache=cache) as session:
        await session.get(url)
        old = await cache.get_response(cache.create_key('GET', url))
        original_headers = old.raw_headers
        response = await session.get(url, refresh=True)
        assert not response.from_cache
        assert await response.text() == 'fresh body'
        assert len(requests) == 3
        assert 'If-None-Match' not in requests[-1]
        assert 'If-Modified-Since' not in requests[-1]
        assert old.raw_headers == original_headers
        saved = await session.get(url)
        assert saved.from_cache
        assert saved.headers['ETag'] == '"v3"'
        assert len(requests) == 3


async def test_retry_preserves_caller_preconditions_and_never_stores_304(aiohttp_server, cache):
    cache.allowed_codes = (200, 304)
    url, requests = await start_server(
        aiohttp_server,
        [(200, {'ETag': '"v1"'}, 'body'), (304, {'ETag': '"v2"'}, None)],
    )
    caller_headers = {'If-None-Match': '"caller"', 'If-Modified-Since': DATE, 'X-Caller': 'kept'}
    async with CachedSession(cache=cache) as session:
        await session.get(url)
        response = await session.get(url, refresh=True, headers=caller_headers)
        assert response.status == 304
        assert not response.from_cache
        assert len(requests) == 3
        for name, value in caller_headers.items():
            assert requests[-1][name] == value
        assert await cache.responses.read(cache.create_key('GET', url)) is None


@pytest.mark.parametrize(
    'method,validated', [('GET', {}), ('POST', {}), ('POST', {'ETag': '"v2"'})]
)
async def test_unidentified_entries_remain_unchanged(aiohttp_server, cache, method, validated):
    cache.allowed_methods = ('GET', 'POST')
    url, requests = await start_server(
        aiohttp_server,
        [
            (200, {'ETag': '"v1"', 'X-Metadata': 'old', 'Cache-Control': 'max-age=60'}, 'body'),
            (304, {**validated, 'X-Metadata': 'wrong', 'Cache-Control': 'max-age=600'}, None),
        ],
    )
    async with CachedSession(cache=cache) as session:
        await session.request(method, url)
        old = await cache.responses.read(cache.create_key(method, url))
        expected = old.raw_headers, old.expires
        response = await session.request(method, url, refresh=True)
        assert response.status == (304 if validated else 200)
        saved = await cache.responses.read(cache.create_key(method, url))
        assert (saved.raw_headers, saved.expires) == expected
        assert len(requests) == 2


@pytest.mark.parametrize(
    'cache_control,expire_after,seconds',
    [(True, -1, 600), (True, 120, 120), (False, 120, 120), (False, -1, None)],
)
async def test_updated_expiration_respects_settings(
    aiohttp_server, cache, cache_control, expire_after, seconds
):
    cache.cache_control = cache_control
    cache.expire_after = expire_after
    url, _ = await start_server(
        aiohttp_server,
        [
            (200, {'ETag': '"v1"', 'Cache-Control': 'max-age=10'}, 'body'),
            (304, {'ETag': '"v1"', 'Cache-Control': 'max-age=600'}, None),
        ],
    )
    async with CachedSession(cache=cache) as session:
        await session.get(url)
        response = await session.get(url, refresh=True)
        if seconds is None:
            assert response.expires is None
        else:
            assert (
                abs((response.expires - utcnow() - timedelta(seconds=seconds)).total_seconds()) < 2
            )


@pytest.mark.parametrize('directive', ['no-store', 'max-age=0'])
async def test_updated_directives_delete_uncacheable_entry(aiohttp_server, cache, directive):
    url, requests = await start_server(
        aiohttp_server,
        [
            (200, {'ETag': '"v1"'}, 'body'),
            (304, {'ETag': '"v1"', 'Cache-Control': directive}, None),
        ],
    )
    async with CachedSession(cache=cache) as session:
        await session.get(url)
        response = await session.get(url, refresh=True)
        assert response.status == 200
        assert await response.text() == 'body'
        assert response.headers['Cache-Control'] == directive
        assert await cache.responses.read(cache.create_key('GET', url)) is None
        assert len(requests) == 2


async def test_updated_cookies_survive_later_cache_hit(aiohttp_server, cache):
    initial = {'ETag': '"v1"', 'Set-Cookie': 'sid=old; Path=/'}
    updated = CIMultiDict({'ETag': '"v1"', 'Set-Cookie': 'sid=new; Path=/'})
    updated.add('Set-Cookie', 'other=fresh; Path=/')
    url, requests = await start_server(
        aiohttp_server, [(200, initial, 'body'), (304, updated, None)]
    )
    async with CachedSession(cache=cache, cookie_jar=CookieJar(unsafe=True)) as session:
        await session.get(url)
        response = await session.get(url, refresh=True)
        assert session.cookie_jar.filter_cookies(url)['sid'].value == 'new'
        assert len(response.headers.getall('Set-Cookie')) == 2
        session.cookie_jar.clear()
        response = await session.get(url)
        assert response.from_cache
        assert session.cookie_jar.filter_cookies(url)['sid'].value == 'new'
        assert session.cookie_jar.filter_cookies(url)['other'].value == 'fresh'
        assert len(requests) == 2


async def test_filter_can_reject_updated_entry(aiohttp_server, cache):
    cache.filter_fn = lambda response: response.headers.get('X-Metadata') != 'new'
    url, _ = await start_server(
        aiohttp_server,
        [
            (200, {'ETag': '"v1"', 'X-Metadata': 'old'}, 'body'),
            (304, {'ETag': '"v1"', 'X-Metadata': 'new'}, None),
        ],
    )
    async with CachedSession(cache=cache) as session:
        await session.get(url)
        response = await session.get(url, refresh=True)
        assert response.headers['X-Metadata'] == 'new'
        assert await cache.responses.read(cache.create_key('GET', url)) is None


async def test_header_exclusions_preserve_processed_body(aiohttp_server, cache):
    requests = 0

    async def handler(request):
        nonlocal requests
        requests += 1
        if requests == 1:
            return web.Response(
                body=gzip.compress(b'body'),
                headers={
                    'ETag': '"v1"',
                    'Content-Encoding': 'gzip',
                    'Content-Type': 'text/plain; charset=utf-8',
                    'X-Hop': 'old',
                    'Connection': 'X-Hop',
                },
            )
        return web.Response(
            status=304,
            headers={
                'ETag': '"v1"',
                'Content-Encoding': 'br',
                'Content-Type': 'text/html; charset=utf-16',
                'Connection': 'X-Hop, X-New-Hop',
                'X-Hop': 'wrong',
                'X-New-Hop': 'wrong',
                'Proxy-Authenticate': 'wrong',
                'X-Metadata': 'new',
            },
        )

    app = web.Application()
    app.router.add_get('/', handler)
    url = (await aiohttp_server(app)).make_url('/')
    async with CachedSession(cache=cache) as session:
        await session.get(url)
        response = await session.get(url, refresh=True)
        assert await response.read() == b'body'
        assert await response.text() == 'body'
        assert response.headers['Content-Encoding'] == 'gzip'
        assert response.headers['Content-Type'] == 'text/plain; charset=utf-8'
        for name in ['Connection', 'X-Hop', 'X-New-Hop', 'Proxy-Authenticate']:
            assert name not in response.headers
        assert response.headers['X-Metadata'] == 'new'
        saved = await cache.responses.read(cache.create_key('GET', url))
        assert saved.headers == response.headers


async def test_qualified_no_cache_removes_stored_cookie_fields(aiohttp_server, cache):
    url, _ = await start_server(
        aiohttp_server,
        [
            (200, {'ETag': '"v1"', 'Set-Cookie': 'sid=old', 'X-Private': 'old'}, 'body'),
            (304, {'ETag': '"v1"', 'Cache-Control': 'no-cache="Set-Cookie, X-Private"'}, None),
        ],
    )
    async with CachedSession(cache=cache) as session:
        await session.get(url)
        response = await session.get(url, refresh=True)
        assert 'Set-Cookie' not in response.headers
        assert 'X-Private' not in response.headers
        assert not response.cookies


async def test_sqlite_reopened_session_uses_updated_metadata_and_cookies(aiohttp_server, tmp_path):
    path = str(tmp_path / 'persistent')
    url, requests = await start_server(
        aiohttp_server,
        [
            (
                200,
                {'ETag': '"v1"', 'Set-Cookie': 'sid=old; Path=/', 'Cache-Control': 'max-age=10'},
                'body',
            ),
            (
                304,
                {'ETag': '"v1"', 'Set-Cookie': 'sid=new; Path=/', 'Cache-Control': 'max-age=600'},
                None,
            ),
        ],
    )
    async with CachedSession(
        cache=SQLiteBackend(cache_name=path, cache_control=True, autoclose=True)
    ) as session:
        await session.get(url)
        await session.get(url, refresh=True)
    async with CachedSession(
        cache=SQLiteBackend(cache_name=path, cache_control=True, autoclose=True),
        cookie_jar=CookieJar(unsafe=True),
    ) as session:
        response = await session.get(url)
        assert response.from_cache
        assert await response.text() == 'body'
        assert response.headers['Cache-Control'] == 'max-age=600'
        assert session.cookie_jar.filter_cookies(url)['sid'].value == 'new'
        assert (response.expires - utcnow()).total_seconds() > 598
        assert len(requests) == 2


async def test_head_retries_once_without_generated_preconditions(aiohttp_server, cache):
    url, requests = await start_server(
        aiohttp_server,
        [
            (200, {'ETag': '"v1"'}, None),
            (304, {'ETag': '"v2"'}, None),
            (200, {'ETag': '"v2"', 'X-Metadata': 'new'}, None),
        ],
    )
    async with CachedSession(cache=cache) as session:
        await session.head(url)
        response = await session.head(url, refresh=True)
        assert not response.from_cache
        assert len(requests) == 3
        assert 'If-None-Match' not in requests[-1]
        assert (await session.head(url)).headers['X-Metadata'] == 'new'
        assert len(requests) == 3
