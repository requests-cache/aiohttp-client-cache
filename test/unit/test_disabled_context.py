"""Temporary cache bypass must end when its block raises or is cancelled."""

import asyncio

import pytest
from aiohttp import web

from aiohttp_client_cache.backends import CacheBackend, SQLiteBackend
from aiohttp_client_cache.session import CachedSession

pytestmark = [pytest.mark.asyncio]


@pytest.mark.parametrize('persistent', [False, True], ids=['memory', 'sqlite'])
@pytest.mark.parametrize('cancel', [False, True], ids=['error', 'cancellation'])
async def test_disabled_context_restores_caching_after_failure(
    aiohttp_server, tmp_path, persistent, cancel
):
    requests = 0

    async def handler(request):
        nonlocal requests
        requests += 1
        return web.Response(text=str(requests))

    app = web.Application()
    app.router.add_get('/', handler)
    url = (await aiohttp_server(app)).make_url('/')
    cache = (
        SQLiteBackend(cache_name=str(tmp_path / 'responses'), autoclose=True)
        if persistent
        else CacheBackend(autoclose=True)
    )

    async def request_and_recover(session):
        response = await session.get(url)
        assert response.from_cache is False
        assert await response.text() == '1'

        error = asyncio.CancelledError if cancel else RuntimeError
        with pytest.raises(error):
            async with session.disabled():
                response = await session.get(url)
                assert response.from_cache is False
                assert await response.text() == '2'
                if cancel:
                    task = asyncio.current_task()
                    assert task is not None
                    task.cancel()
                    await asyncio.sleep(0)
                else:
                    raise RuntimeError('request processing failed')
        if cancel:
            # This task deliberately handles its cancellation and continues.
            task = asyncio.current_task()
            assert task is not None
            task.uncancel()

        response = await session.get(url)
        assert response.from_cache is True
        assert await response.text() == '1'
        assert requests == 2
        assert cache.disabled is False

    async with CachedSession(cache=cache) as session:
        # Keep deliberate cancellation and a failing old-code assertion inside
        # their own context, without changing the pytest task's contextvars.
        await asyncio.create_task(request_and_recover(session))


@pytest.mark.parametrize('initially_disabled', [False, True])
async def test_nested_disabled_context_preserves_previous_state(initially_disabled):
    cache = CacheBackend()
    cache.disabled = initially_disabled
    async with CachedSession(cache=cache) as session:
        async with session.disabled():
            assert cache.disabled is True
            with pytest.raises(RuntimeError):
                async with session.disabled():
                    raise RuntimeError('inner block failed')
            assert cache.disabled is True
        assert cache.disabled is initially_disabled
