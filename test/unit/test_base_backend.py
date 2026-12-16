from __future__ import annotations

import pickle
from unittest.mock import MagicMock, patch

import pytest

from aiohttp_client_cache import CachedResponse
from aiohttp_client_cache.backends import CacheBackend, DictCache, get_placeholder_backend

TEST_URL = 'https://test.com'


def make_mock_cached_response(**kwargs):
    response_kwargs = {
        'url': TEST_URL,
        'method': 'GET',
        'status': 200,
        'is_expired': False,
        '_released': True,
        'history': (),
    }
    response_kwargs.update(kwargs)
    return MagicMock(spec=CachedResponse, **response_kwargs)


def test_get_placeholder_backend():
    class TestBackend:
        def __init__(self):
            import nonexistent_module  # noqa: F401

    try:
        TestBackend()
    except ImportError as e:
        placeholder = get_placeholder_backend(e)

    # Initializing the placeholder class should re-raise the original ImportError
    with pytest.raises(ImportError):
        placeholder()


async def test_get_response__cache_response_hit():
    cache = CacheBackend()
    mock_response = make_mock_cached_response()
    await cache.responses.write('request-key', mock_response)

    response = await cache.get_response('request-key')
    assert response == mock_response


async def test_get_response__cache_redirect_hit():
    # Set up a cache with a couple cached items and a redirect
    cache = CacheBackend()
    mock_response = make_mock_cached_response()
    await cache.responses.write('request-key', mock_response)
    await cache.redirects.write('redirect-key', 'request-key')

    response = await cache.get_response('redirect-key')
    assert response == mock_response


@patch.object(CacheBackend, 'delete')
async def test_get_response__cache_miss(mock_delete):

    response_1 = await CacheBackend().get_response('nonexistent-key')
    assert response_1 is None
    mock_delete.assert_not_called()


@patch.object(CacheBackend, 'delete')
@patch.object(CacheBackend, 'is_cacheable', return_value=False)
async def test_get_response__cache_expired(mock_is_cacheable, mock_delete):
    cache = CacheBackend()
    mock_response = make_mock_cached_response(is_expired=True)
    await cache.responses.write('request-key', mock_response)

    response = await cache.get_response('request-key')
    assert response is None
    mock_delete.assert_called_with('request-key')


@pytest.mark.parametrize('error_type', [AttributeError, KeyError, TypeError, pickle.PickleError])
@patch.object(CacheBackend, 'delete')
@patch.object(DictCache, 'read')
async def test_get_response__cache_invalid(mock_read, mock_delete, error_type):
    cache = CacheBackend()
    mock_read.side_effect = error_type
    mock_response = make_mock_cached_response()
    await cache.responses.write('request-key', mock_response)

    response = await cache.get_response('request-key')
    assert response is None
    mock_delete.assert_not_called()


@patch.object(DictCache, 'read', return_value=object())
async def test_get_response__quiet_serde_error(mock_read):
    """Test for a quiet deserialization error in which no errors are raised but attributes are
    missing
    """
    cache = CacheBackend()
    mock_response = make_mock_cached_response()
    await cache.responses.write('request-key', mock_response)

    response = await cache.get_response('request-key')
    assert response is None


async def test_save_response():
    cache = CacheBackend()
    mock_response = make_mock_cached_response()
    mock_response.history = [MagicMock(method='GET', url=f'{TEST_URL}/redirect', headers={})]
    redirect_key = cache.create_key('GET', f'{TEST_URL}/redirect')

    await cache.save_response(mock_response, 'key')
    cached_response = await cache.responses.read('key')
    assert cached_response and isinstance(cached_response, CachedResponse)
    assert await cache.redirects.read(redirect_key) == 'key'


OTHER_URL = 'https://other.com'


@pytest.mark.parametrize(
    'hop_urls, hop_headers, cache_control, expected_safe_hops',
    [
        # Same-origin redirect: aliased to the original key
        ([f'{TEST_URL}/a'], {}, False, [True]),
        # Explicit default port is the same origin
        ([f'{TEST_URL}:443/a'], {}, False, [True]),
        # Different origin (host, scheme, or port)
        ([f'{OTHER_URL}/a'], {}, False, [False]),
        (['http://test.com/a'], {}, False, [False]),
        ([f'{TEST_URL}:8443/a'], {}, False, [False]),
        # A no-store redirect is only unsafe if Cache-Control is respected
        ([f'{TEST_URL}/a'], {'Cache-Control': 'no-store'}, False, [True]),
        ([f'{TEST_URL}/a'], {'Cache-Control': 'no-store'}, True, [False]),
        # A/x -> B -> A/y: the other-origin hop chose where A/x led
        ([f'{TEST_URL}/x', f'{OTHER_URL}/b'], {}, False, [False, False]),
        # B/x -> A/a -> A/y: hops after the other-origin hop are still safe
        ([f'{OTHER_URL}/x', f'{TEST_URL}/a'], {}, False, [False, True]),
    ],
)
async def test_save_response__redirect_hops(
    hop_urls, hop_headers, cache_control, expected_safe_hops
):
    """A redirect hop should only be aliased to the final response if it and all later hops are
    same-origin with the final response, and not no-store (when respecting Cache-Control).
    Otherwise, the final response should be stored under its own URL instead of the original key.
    """
    cache = CacheBackend(cache_control=cache_control)
    mock_response = make_mock_cached_response(url=f'{TEST_URL}/final')
    mock_response.history = [
        MagicMock(method='GET', url=url, headers=hop_headers) for url in hop_urls
    ]
    original_key = cache.create_key('GET', hop_urls[0])
    final_key = cache.create_key('GET', f'{TEST_URL}/final')

    await cache.save_response(mock_response, original_key)

    expected_key = original_key if expected_safe_hops[0] else final_key
    assert await cache.responses.read(expected_key) is not None
    assert await cache.responses.size() == 1
    for url, is_safe in zip(hop_urls, expected_safe_hops, strict=True):
        alias = await cache.redirects.read(cache.create_key('GET', url))
        assert alias == (expected_key if is_safe else None)


async def test_save_response__removes_unsafe_redirect_entries():
    """If a URL that previously redirected safely now redirects to another origin, its previous
    cache entry and alias should be removed
    """
    cache = CacheBackend()
    original_key = cache.create_key('GET', f'{TEST_URL}/a')
    await cache.responses.write(original_key, make_mock_cached_response())
    await cache.redirects.write(original_key, 'some-other-key')

    mock_response = make_mock_cached_response(url=f'{OTHER_URL}/final')
    mock_response.history = [MagicMock(method='GET', url=f'{TEST_URL}/a', headers={})]
    await cache.save_response(mock_response, original_key)

    assert await cache.get_response(original_key) is None
    assert await cache.redirects.read(original_key) is None
    assert await cache.get_response(cache.create_key('GET', f'{OTHER_URL}/final')) is not None


async def test_save_response__manual_save():
    """Manually save a response with no cache key provided"""
    cache = CacheBackend()
    mock_response = make_mock_cached_response()

    await cache.save_response(mock_response)
    cached_response = [r async for r in cache.responses.values()][0]
    assert cached_response and isinstance(cached_response, CachedResponse)


async def test_clear():
    cache = CacheBackend()
    await cache.responses.write('key', 'value')
    await cache.redirects.write('key', 'value')
    await cache.clear()

    assert await cache.responses.size() == 0
    assert await cache.redirects.size() == 0


async def test_delete():
    cache = CacheBackend()
    mock_response = make_mock_cached_response()
    mock_response.history = [MagicMock(method='GET', url='test')]
    redirect_key = cache.create_key('GET', 'test')

    await cache.responses.write('key', mock_response)
    await cache.redirects.write(redirect_key, 'key')
    await cache.redirects.write('some_other_redirect', 'key')

    await cache.delete('key')
    assert await cache.responses.size() == 0
    assert await cache.redirects.size() == 1


async def test_delete_expired_responses():
    cache = CacheBackend()
    await cache.responses.write('request-key-1', make_mock_cached_response(is_expired=False))
    await cache.responses.write('request-key-2', make_mock_cached_response(is_expired=True))

    assert await cache.responses.size() == 2
    await cache.delete_expired_responses()
    assert await cache.responses.size() == 1


async def test_delete_url():
    cache = CacheBackend()
    mock_response = await CachedResponse.from_client_response(make_mock_cached_response())
    cache_key = cache.create_key('GET', TEST_URL, params={'param': 'value'})

    await cache.responses.write(cache_key, mock_response)
    assert await cache.responses.size() == 1
    await cache.delete_url(TEST_URL, params={'param': 'value'})
    assert await cache.responses.size() == 0


async def test_has_url():
    cache = CacheBackend()
    mock_response = await CachedResponse.from_client_response(make_mock_cached_response())
    cache_key = cache.create_key('GET', TEST_URL, params={'param': 'value'})

    await cache.responses.write(cache_key, mock_response)
    assert await cache.has_url(TEST_URL, params={'param': 'value'})
    assert not await cache.has_url('https://test.com/some_other_path')


@patch('aiohttp_client_cache.backends.base.create_key')
async def test_create_key(mock_create_key):
    """Actual logic is in cache_keys module; just test to make sure it gets called correctly"""
    headers = {'key': 'value'}
    ignored_params = ['ignored']
    cache = CacheBackend(include_headers=True, ignored_params=ignored_params)

    cache.create_key('GET', 'https://test.com', headers=headers)
    mock_create_key.assert_called_with(
        'GET',
        'https://test.com',
        include_headers=True,
        ignored_params=set(ignored_params),
        headers=headers,
    )


async def test_get_urls():
    cache = CacheBackend()
    for i in range(7):
        mock_response = make_mock_cached_response(url=f'https://test.com/{i}')
        await cache.responses.write(f'request-key-{i}', mock_response)

    urls = {url async for url in cache.get_urls()}
    assert urls == {f'https://test.com/{i}' for i in range(7)}


@pytest.mark.parametrize(
    'method, status, disabled, expired, filter_return, expected_result',
    [
        ('GET', 200, False, False, True, True),
        ('DELETE', 200, False, False, True, False),
        ('GET', 502, False, False, True, False),
        ('GET', 200, True, False, True, False),
        ('GET', 200, False, True, True, False),
        ('GET', 200, False, False, False, False),
    ],
)
async def test_is_cacheable(method, status, disabled, expired, filter_return, expected_result):
    mock_response = make_mock_cached_response(
        method=method,
        status=status,
        is_expired=expired,
    )
    cache = CacheBackend()
    cache.filter_fn = lambda x: filter_return
    cache.disabled = disabled
    assert await cache.is_cacheable(mock_response) is expected_result


@pytest.mark.parametrize(
    'method, status, disabled, expired, body, expected_result',
    [
        ('GET', 200, False, False, '{"content": "...", "success": true}', True),
        ('DELETE', 200, True, False, '{"content": "...", "success": true}', False),
        ('DELETE', 200, True, False, '{"content": "...", "success": false}', False),
        ('DELETE', 200, False, False, '{"content": "...", "success": true}', False),
        ('GET', 200, True, False, '{"content": "...", "success": false}', False),
        ('GET', 200, False, True, '{"content": "...", "success": true}', False),
    ],
)
async def test_is_cacheable_inspect(method, status, disabled, expired, body, expected_result):
    async def filter(resp):
        json_resp = await resp.json()

        return json_resp['success']

    mock_response = make_mock_cached_response(
        method=method, status=status, is_expired=expired, _body=body
    )

    cache = CacheBackend()
    cache.filter_fn = filter
    cache.disabled = disabled
    assert await cache.is_cacheable(mock_response) is expected_result
