from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest
from aiohttp import ClientResponseError, web
from multidict import MultiDictProxy
from yarl import URL

from aiohttp_client_cache.cache_control import utcnow
from aiohttp_client_cache.response import CachedResponse, RequestInfo, UnsupportedExpiresError


async def fetch_test_response(client_factory, url='/', headers=None, **kwargs):
    app = web.Application()
    app.router.add_route('GET', '/valid_url', mock_handler)
    app.router.add_route('GET', '/json', json_mock_handler)
    app.router.add_route('GET', '/empty_content', empty_mock_handler)
    app.router.add_route('GET', '/null_content', null_mock_handler)
    client = await client_factory(app)
    client_response = await client.get(url, headers=headers)

    return await CachedResponse.from_client_response(client_response, **kwargs)


async def mock_handler(request):
    return web.Response(
        body=b'Hello, world',
        headers={
            'Link': '<https://example.com>; rel="preconnect"',
            'Content-Disposition': 'attachment; name="test-param"; filename="img.jpg"',
            'Content-Type': 'text/plain; charset=utf-8',
            'Content-Length': '12',
        },
    )


async def json_mock_handler(request):
    return web.Response(body=b'{"key": "value"}')


# Note: Empty string vs null can trigger different corner cases
async def empty_mock_handler(request):
    return web.Response(body=b' ')


async def null_mock_handler(request):
    return web.Response(body=None)


async def test_basic_attrs(aiohttp_client):
    response = await fetch_test_response(aiohttp_client)

    assert response.method == 'GET'
    assert response.reason == 'Not Found'
    assert response.status == 404
    assert isinstance(response.url, URL)
    assert response.encoding == 'utf-8'
    assert response.headers['Content-Type'] == 'text/plain; charset=utf-8'
    assert await response.text() == '404: Not Found'
    assert response.history == ()
    assert response._released is True


@mock.patch('aiohttp_client_cache.response.utcnow')
async def test_is_expired(mock_utcnow, aiohttp_client):
    mock_utcnow.return_value = utcnow()
    expires = utcnow() + timedelta(seconds=0.02)

    response = await fetch_test_response(aiohttp_client, expires=expires)

    assert response.expires == expires
    assert response.is_expired is False

    mock_utcnow.return_value += timedelta(0.02)
    assert response.is_expired is True


async def test_is_expired__invalid(aiohttp_client):
    with pytest.raises(AttributeError, match="'str' object has no attribute 'tzinfo'"):
        await fetch_test_response(aiohttp_client, expires='asdf')
    with pytest.raises(UnsupportedExpiresError, match='Expected a naive datetime'):
        await fetch_test_response(aiohttp_client, expires=datetime.now(UTC))


async def test_content_disposition(aiohttp_client):
    response = await fetch_test_response(aiohttp_client, '/valid_url')
    assert response.content_disposition.type == 'attachment'
    assert response.content_disposition.filename == 'img.jpg'
    assert response.content_disposition.parameters.get('name') == 'test-param'


async def test_encoding(aiohttp_client):
    response = await fetch_test_response(aiohttp_client)
    assert response.encoding == response.get_encoding() == 'utf-8'


async def test_request_info(aiohttp_client):
    response = await fetch_test_response(
        aiohttp_client, '/valid_url', headers={'Custom-Header': 'value'}
    )
    request_info = response.request_info

    assert isinstance(request_info, RequestInfo)
    assert request_info.method == 'GET'
    assert request_info.url == request_info.real_url
    assert str(request_info.url).endswith('/valid_url')
    assert request_info.headers['Custom-Header'] == 'value'


async def test_headers(aiohttp_client):
    response = await fetch_test_response(aiohttp_client)
    raw_headers = dict(response.raw_headers)

    assert b'Content-Type' in raw_headers and b'Content-Length' in raw_headers
    assert 'Content-Type' in response.headers and 'Content-Length' in response.headers
    assert response._headers == response.headers
    with pytest.raises(TypeError):
        response.headers['key'] = 'value'


async def test_headers__mixin_attributes(aiohttp_client):
    response = await fetch_test_response(aiohttp_client, '/valid_url')
    assert response.charset == 'utf-8'
    assert response.content_length == 12
    assert response.content_type == 'text/plain'


async def test_headers__case_insensitive_multidict(aiohttp_client):
    """Headers should be case-insensitive and allow multiple values"""
    response = await fetch_test_response(aiohttp_client)
    response.raw_headers += ((b'Cache-Control', b'public'),)
    response.raw_headers += ((b'Cache-Control', b'max-age=360'),)

    assert response.headers['Cache-Control'] == 'public'
    assert response.headers.get('Cache-Control') == 'public'
    assert response.headers.get('CACHE-CONTROL') == 'public'
    assert set(response.headers.getall('Cache-Control')) == {'max-age=360', 'public'}


async def test_links(aiohttp_client):
    response = await fetch_test_response(aiohttp_client, '/valid_url')
    expected_links = [('preconnect', [('rel', 'preconnect'), ('url', 'https://example.com')])]
    assert response._links == expected_links
    assert isinstance(response.links, MultiDictProxy)
    assert response.links['preconnect']['url'] == URL('https://example.com')


# TODO
async def test_history(aiohttp_client):
    pass


async def test_json(aiohttp_client):
    response = await fetch_test_response(aiohttp_client, '/json')
    assert await response.json() == {'key': 'value'}


async def test_json__custom_loader(aiohttp_client):
    response = await fetch_test_response(aiohttp_client, '/json')
    loads = mock.Mock(return_value=mock.sentinel.decoded)
    assert await response.json(loads=loads) is mock.sentinel.decoded
    loads.assert_called_once_with('{"key": "value"}')


async def test_json__custom_loader_error(aiohttp_client):
    response = await fetch_test_response(aiohttp_client, '/json')
    loads = mock.Mock(side_effect=ValueError('custom decoder failed'))
    with pytest.raises(ValueError, match='custom decoder failed'):
        await response.json(loads=loads)
    loads.assert_called_once_with('{"key": "value"}')


@pytest.mark.parametrize('url', ['/empty_content', '/null_content'])
async def test_json__empty_content_custom_loader(aiohttp_client, url):
    response = await fetch_test_response(aiohttp_client, url)
    loads = mock.Mock(side_effect=AssertionError('empty bodies should not be decoded'))
    assert await response.json(loads=loads) is None
    loads.assert_not_called()


@pytest.mark.parametrize('value', [['value'], 'value', 1, 1.5, True, None])
async def test_json__non_object(value):
    response = CachedResponse(
        method='GET',
        reason='OK',
        status=200,
        url='https://example.com',
        version='1.1',
        body=json.dumps(value).encode(),
    )
    assert await response.json() == value


async def test_json__empty_content(aiohttp_client):
    response = await fetch_test_response(aiohttp_client, '/empty_content')
    assert await response.json() is None


async def test_json__null_content(aiohttp_client):
    response = await fetch_test_response(aiohttp_client, '/null_content')
    assert await response.json() is None


async def test_json__non_json_content(aiohttp_client):
    response = await fetch_test_response(aiohttp_client)
    with pytest.raises(ValueError):
        await response.json()


async def test_raise_for_status__200(aiohttp_client):
    response = await fetch_test_response(aiohttp_client, '/valid_url')
    assert not response.raise_for_status()
    assert response.ok is True


async def test_raise_for_status__404(aiohttp_client):
    response = await fetch_test_response(aiohttp_client, '/invalid_url')
    with pytest.raises(ClientResponseError):
        response.raise_for_status()
    assert response.ok is False


async def test_text(aiohttp_client):
    response = await fetch_test_response(aiohttp_client)
    assert await response.text() == '404: Not Found'


async def test_read(aiohttp_client):
    response = await fetch_test_response(aiohttp_client)
    assert await response.read() == b'404: Not Found'


async def test_no_ops(aiohttp_client):
    # Just make sure CachedResponse doesn't explode if extra ClientResponse methods are called
    response = await fetch_test_response(aiohttp_client)

    await response.start()
    response.release()
    response.close()
    assert response.closed is True
    await response.wait_for_close()
    await response.terminate()
    assert response.connection is None
    assert response._released is True
