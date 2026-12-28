"""Keep the cached cookie representation aligned with aiohttp's parsing on a 304."""

import pytest
from aiohttp import CookieJar, web

from aiohttp_client_cache import CacheBackend, CachedSession, SQLiteBackend

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('persistent', [False, True], ids=['memory', 'sqlite'])
@pytest.mark.parametrize('name', ['sid', 'sid[0]'], ids=['standard-name', 'aiohttp-extended-name'])
@pytest.mark.parametrize(
    'replace_cookie', [False, True], ids=['no-set-cookie', 'replace-set-cookie']
)
async def test_304_preserves_aiohttp_cookie_parsing(
    aiohttp_server, tmp_path, persistent, name, replace_cookie
):
    requests = 0

    async def handler(request):
        nonlocal requests
        requests += 1
        headers = {'ETag': '"v1"'}
        if requests == 1 or replace_cookie:
            value = 'old' if requests == 1 else 'new'
            headers['Set-Cookie'] = f'{name}={value}; Path=/'
        if requests == 1:
            return web.Response(text='body', headers=headers)
        return web.Response(status=304, headers=headers)

    app = web.Application()
    app.router.add_get('/', handler)
    url = (await aiohttp_server(app)).make_url('/')
    cache = (
        SQLiteBackend(cache_name=str(tmp_path / 'responses'), autoclose=True)
        if persistent
        else CacheBackend(autoclose=True)
    )
    async with CachedSession(cache=cache, cookie_jar=CookieJar(unsafe=True)) as session:
        first = await session.get(url)
        # aiohttp intentionally accepts bracketed cookie names; SimpleCookie.load rejects them.
        assert first.cookies[name].value == 'old'
        response = await session.get(url, refresh=True)
        expected = 'new' if replace_cookie else 'old'
        assert response.cookies[name].value == expected
        assert await response.text() == 'body'
        stored = await cache.responses.read(cache.create_key('GET', url))
        assert stored.cookies[name].value == expected
        assert stored.headers['Set-Cookie'] == f'{name}={expected}; Path=/'
        session.cookie_jar.clear()
        response = await session.get(url)
        assert response.from_cache
        assert response.cookies[name].value == expected
        assert session.cookie_jar.filter_cookies(url)[name].value == expected
        assert requests == 2
