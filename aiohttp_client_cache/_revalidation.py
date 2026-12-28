"""Identify and update a stored representation from a 304 (RFC 9111, 3.2 and 4.3.4)."""

from collections.abc import Mapping
from copy import copy
from http.cookies import SimpleCookie
from typing import Literal
from urllib.request import parse_http_list

from aiohttp import ClientResponse
from multidict import CIMultiDictProxy

from aiohttp_client_cache.cache_control import parse_http_date
from aiohttp_client_cache.response import CachedResponse

# These describe transfer handling, not the stored representation.
HOP_BY_HOP = {
    'connection',
    'keep-alive',
    'proxy-authenticate',
    'proxy-authorization',
    'proxy-authentication-info',
    'te',
    'trailer',
    'transfer-encoding',
    'upgrade',
}
# aiohttp has already read/decompressed the body and determined its text encoding.
PROCESSED_BODY_HEADERS = {'content-length', 'content-encoding', 'content-range', 'content-type'}


def classify_validators(
    stored: Mapping[str, str], refreshed: Mapping[str, str]
) -> Literal['compatible', 'incompatible', 'absent']:
    """Use the first applicable validator rule, with strong validators taking precedence."""
    etag = refreshed.get('ETag')
    old_etag = stored.get('ETag')
    if etag and not etag.startswith('W/'):
        return 'compatible' if old_etag == etag else 'incompatible'
    if etag and old_etag and etag.removeprefix('W/') == old_etag.removeprefix('W/'):
        return 'compatible'
    modified = refreshed.get('Last-Modified')
    if modified and stored.get('Last-Modified'):
        date = parse_http_date(modified)
        if date is not None and date == parse_http_date(stored['Last-Modified']):
            return 'compatible'
    return 'incompatible' if etag or modified else 'absent'


def update_cached_response(stored: CachedResponse, refreshed: ClientResponse) -> CachedResponse:
    """Copy stored body/status, replacing whole header fields and their derived cookies/links."""
    headers = stored.headers.copy()
    new_headers = refreshed.headers
    excluded = _excluded_headers(stored.headers, new_headers)
    for name in set(headers):
        if name.lower() in excluded or name.lower().startswith('proxy-'):
            headers.popall(name, None)
    for name in set(new_headers):
        if name.lower() not in excluded | PROCESSED_BODY_HEADERS and not name.lower().startswith(
            'proxy-'
        ):
            headers.popall(name, None)
            headers.extend((name, value) for value in new_headers.getall(name))

    updated = copy(stored)
    updated.raw_headers = tuple(
        (name.encode('utf-8', 'surrogateescape'), value.encode('utf-8', 'surrogateescape'))
        for name, value in headers.items()
    )
    updated._content = None
    if 'set-cookie' in excluded:
        updated.cookies = SimpleCookie()
    elif 'Set-Cookie' in new_headers:
        updated.cookies = copy(refreshed.cookies)
    else:
        updated.cookies = copy(stored.cookies)
    if 'link' in excluded:
        updated.links = {}
    elif 'Link' in new_headers:
        updated.links = refreshed.links
    return updated


def _excluded_headers(stored: CIMultiDictProxy[str], refreshed: CIMultiDictProxy[str]) -> set[str]:
    """Collect non-storable fields before applying replacement fields."""
    excluded = HOP_BY_HOP.copy()
    for source in (stored, refreshed):
        for connection in source.getall('Connection', []):
            excluded.update(name.strip().lower() for name in connection.split(','))
    # Qualified no-cache directives prohibit storing the named fields (RFC 9111, 3.1).
    for control in refreshed.getall('Cache-Control', []):
        for directive in parse_http_list(control):
            name, separator, value = directive.partition('=')
            if separator and name.strip().lower() == 'no-cache':
                excluded.update(field.strip().lower() for field in value.strip('"').split(','))
    return excluded
