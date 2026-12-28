"""Filter results must be evaluated consistently on HTTP requests and cache maintenance."""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime

import pytest
from aiohttp import web

from aiohttp_client_cache import CacheBackend, CachedSession, SQLiteBackend

pytestmark = pytest.mark.asyncio


@dataclass
class FilterState:
    filtering: bool = False
    error: bool = False
    calls: list[str] = field(default_factory=list)


@pytest.fixture(params=['memory', 'sqlite'])
def cache(request, tmp_path):
    if request.param == 'sqlite':
        return SQLiteBackend(cache_name=str(tmp_path / 'responses'), autoclose=True)
    return CacheBackend(autoclose=True)


@pytest.fixture(params=['sync', 'async-function', 'async-object', 'coroutine-wrapper'])
def filter_kind(request):
    return request.param


def make_filter(kind, state):
    def evaluate(response, keep):
        state.calls.append(response.url.path)
        if state.error:
            raise RuntimeError('filter failed')
        return not state.filtering or keep

    def sync_filter(response):
        return evaluate(response, response.url.path == '/keep')

    async def async_filter(response):
        return evaluate(response, (await response.json())['keep'])

    class AsyncFilter:
        async def __call__(self, response):
            return await async_filter(response)

    def coroutine_wrapper(response):
        return async_filter(response)

    return {
        'sync': sync_filter,
        'async-function': async_filter,
        'async-object': AsyncFilter(),
        'coroutine-wrapper': coroutine_wrapper,
    }[kind]


async def start_server(aiohttp_server):
    requests = []

    async def handler(request):
        requests.append(request.path)
        return web.json_response({'keep': request.path == '/keep'})

    app = web.Application()
    app.router.add_get('/{name}', handler)
    return await aiohttp_server(app), requests


async def test_cleanup_obeys_filter_without_deleting_accepted_entries(
    aiohttp_server, cache, filter_kind
):
    state = FilterState()
    cache.filter_fn = make_filter(filter_kind, state)
    server, requests = await start_server(aiohttp_server)
    keep, drop = server.make_url('/keep'), server.make_url('/drop')
    async with CachedSession(cache=cache) as session:
        for url in (keep, drop):
            await (await session.get(url)).read()
        state.calls.clear()
        state.filtering = True
        # Cleanup is limited to expiration/filtering, rather than every request cacheability rule.
        cache.disabled = True
        await session.delete_expired_responses()
        assert await cache.responses.read(cache.create_key('GET', keep)) is not None
        assert await cache.responses.read(cache.create_key('GET', drop)) is None
        assert sorted(state.calls) == ['/drop', '/keep']
        assert requests == ['/keep', '/drop']


async def test_rejected_filter_result_prevents_cache_writes(aiohttp_server, cache, filter_kind):
    state = FilterState(filtering=True)
    cache.filter_fn = make_filter(filter_kind, state)
    server, requests = await start_server(aiohttp_server)
    url = server.make_url('/drop')
    async with CachedSession(cache=cache) as session:
        for _ in range(2):
            response = await session.get(url)
            assert not response.from_cache
            assert await response.json() == {'keep': False}
        assert await cache.responses.read(cache.create_key('GET', url)) is None
        assert state.calls == ['/drop', '/drop']
        assert requests == ['/drop', '/drop']


async def test_updated_filter_rejects_existing_cache_hit(aiohttp_server, cache, filter_kind):
    state = FilterState()
    cache.filter_fn = make_filter(filter_kind, state)
    server, requests = await start_server(aiohttp_server)
    url = server.make_url('/drop')
    async with CachedSession(cache=cache) as session:
        await (await session.get(url)).read()
        state.calls.clear()
        state.filtering = True
        response = await session.get(url)
        assert not response.from_cache
        assert await response.json() == {'keep': False}
        assert await cache.responses.read(cache.create_key('GET', url)) is None
        assert state.calls == ['/drop', '/drop']  # Existing hit, then the fresh HTTP response.
        assert requests == ['/drop', '/drop']


async def test_cleanup_propagates_filter_errors(aiohttp_server, cache, filter_kind):
    state = FilterState()
    cache.filter_fn = make_filter(filter_kind, state)
    server, requests = await start_server(aiohttp_server)
    url = server.make_url('/keep')
    async with CachedSession(cache=cache) as session:
        await (await session.get(url)).read()
        state.calls.clear()
        state.error = True
        with pytest.raises(RuntimeError, match='filter failed'):
            await session.delete_expired_responses()
        assert await cache.responses.read(cache.create_key('GET', url)) is not None
        assert state.calls == ['/keep']
        assert requests == ['/keep']


async def test_expired_entry_is_deleted_without_running_filter(aiohttp_server, cache, filter_kind):
    state = FilterState()
    cache.filter_fn = make_filter(filter_kind, state)
    server, requests = await start_server(aiohttp_server)
    url = server.make_url('/keep')
    key = cache.create_key('GET', url)
    async with CachedSession(cache=cache) as session:
        await (await session.get(url)).read()
        stored = await cache.responses.read(key)
        stored.expires = datetime.min
        await cache.responses.write(key, stored)
        state.calls.clear()
        state.error = True
        await session.delete_expired_responses()
        assert await cache.responses.read(key) is None
        assert not state.calls
        assert requests == ['/keep']


@pytest.mark.parametrize('mutation', ['add', 'delete'])
async def test_cleanup_snapshots_keys_and_skips_disappearing_entries(
    aiohttp_server, cache, mutation
):
    server, requests = await start_server(aiohttp_server)
    urls = [server.make_url('/keep'), server.make_url('/drop')]
    new_url = server.make_url('/new')
    entered, changed = asyncio.Event(), asyncio.Event()
    seen = []

    async def predicate(response):
        seen.append(response.url.path)
        if response.url.path == '/new':
            return True
        if not entered.is_set():
            entered.set()
            await changed.wait()
        return False

    async with CachedSession(cache=cache) as session:
        for url in urls:
            await (await session.get(url)).read()
        cache.filter_fn = predicate

        async def mutate_cache():
            await entered.wait()
            if mutation == 'add':
                await (await session.get(new_url)).read()
            else:
                # One response is already being filtered; the other disappears before its read.
                for url in urls:
                    await cache.responses.delete(cache.create_key('GET', url))
            changed.set()

        await asyncio.wait_for(
            asyncio.gather(session.delete_expired_responses(), mutate_cache()), timeout=5
        )
        for url in urls:
            assert await cache.responses.read(cache.create_key('GET', url)) is None
        if mutation == 'add':
            assert await cache.responses.read(cache.create_key('GET', new_url)) is not None
            assert sorted(seen) == ['/drop', '/keep', '/new']
            assert requests == ['/keep', '/drop', '/new']
        else:
            assert (
                # The vanished snapshot entry is skipped, without calling the filter.
                len(seen) == 1
            )
            assert requests == ['/keep', '/drop']
