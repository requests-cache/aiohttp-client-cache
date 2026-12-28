"""Revalidation must keep redirect aliases tied to the current representation and policy."""

import pytest
from aiohttp import web

from aiohttp_client_cache.backends import CacheBackend, SQLiteBackend
from aiohttp_client_cache.session import CachedSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(params=['memory', 'sqlite'])
def cache(request, tmp_path):
    options = {'cache_control': True, 'autoclose': True}
    if request.param == 'sqlite':
        return SQLiteBackend(cache_name=str(tmp_path / 'responses'), **options)
    return CacheBackend(**options)


async def test_revalidation_uses_current_redirect_storage_policy(aiohttp_server, cache):
    requests = 0

    async def target(request):
        nonlocal requests
        requests += 1
        if requests == 1:
            return web.Response(text='body', headers={'ETag': '"v1"'})
        return web.Response(status=304, headers={'ETag': '"v1"', 'X-Metadata': 'new'})

    async def redirect(request):
        # A previously cacheable redirect can become no-store during revalidation.
        response = web.Response(status=302, headers={'Location': '/target'})
        if requests:
            response.headers['Cache-Control'] = 'no-store'
        return response

    app = web.Application()
    app.router.add_get('/', redirect)
    app.router.add_get('/target', target)
    url = (await aiohttp_server(app)).make_url('/')
    async with CachedSession(cache=cache) as session:
        await session.get(url)
        response = await session.get(url, refresh=True)
        assert response.headers['X-Metadata'] == 'new'
        assert await response.text() == 'body'
        assert await cache.responses.read(cache.create_key('GET', url)) is None
        saved = await cache.get_response(cache.create_key('GET', url.joinpath('target')))
        assert saved.headers['X-Metadata'] == 'new'
        assert len(response.history) == 1
        assert response.history[0].headers['Cache-Control'] == 'no-store'


async def test_changed_redirect_target_does_not_validate_old_body(aiohttp_server, cache):
    requests = []
    target_path = '/original'

    async def redirect(request):
        return web.Response(status=302, headers={'Location': target_path})

    async def target(request):
        requests.append((request.path, request.headers.get('If-None-Match')))
        # ETags are scoped to the selected representation, not globally unique across URLs.
        if request.headers.get('If-None-Match'):
            return web.Response(status=304, headers={'ETag': '"v1"'})
        return web.Response(text=request.path, headers={'ETag': '"v1"'})

    app = web.Application()
    app.router.add_get('/', redirect)
    app.router.add_get('/original', target)
    app.router.add_get('/changed', target)
    url = (await aiohttp_server(app)).make_url('/')
    async with CachedSession(cache=cache) as session:
        await session.get(url)
        target_path = '/changed'
        response = await session.get(url, refresh=True)
        assert not response.from_cache
        assert await response.text() == '/changed'
        assert requests == [('/original', None), ('/changed', '"v1"'), ('/changed', None)]
        saved = await session.get(url)
        assert saved.from_cache
        assert await saved.text() == '/changed'
        assert len(requests) == 3


@pytest.mark.parametrize('change', ['query-order', 'ignored-query'])
async def test_equivalent_redirect_cache_keys_preserve_validated_body(
    aiohttp_server, cache, change
):
    requests = []
    destination = '/target?a=1&b=2'
    if change == 'ignored-query':
        destination += '&tracking=old'
        cache.ignored_params = {'tracking'}
    cache.include_headers = True

    async def redirect(request):
        return web.Response(status=302, headers={'Location': destination})

    async def target(request):
        requests.append(request.query_string)
        if request.headers.get('If-None-Match'):
            return web.Response(status=304, headers={'ETag': '"v1"', 'X-Metadata': 'new'})
        return web.Response(text='body', headers={'ETag': '"v1"', 'X-Metadata': 'old'})

    app = web.Application()
    app.router.add_get('/', redirect)
    app.router.add_get('/target', target)
    url = (await aiohttp_server(app)).make_url('/')
    async with CachedSession(cache=cache, headers={'X-Client': 'one'}) as session:
        await session.get(url)
        destination = '/target?b=2&a=1'
        if change == 'ignored-query':
            destination += '&tracking=new'
        response = await session.get(url, refresh=True)
        assert response.from_cache
        assert await response.text() == 'body'
        assert response.headers['X-Metadata'] == 'new'
        assert len(requests) == 2
        response = await session.get(url)
        assert response.from_cache
        assert response.headers['X-Metadata'] == 'new'
        assert len(requests) == 2
