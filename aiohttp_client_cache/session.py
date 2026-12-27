"""Core functions for cache configuration"""

from __future__ import annotations

import warnings
from asyncio import Lock
from collections.abc import Callable
from contextlib import asynccontextmanager, nullcontext
from logging import getLogger
from typing import TYPE_CHECKING, Any, Self, cast
from weakref import WeakValueDictionary

from aiohttp import ClientSession, CookieJar
from aiohttp.typedefs import StrOrURL
from yarl import URL

from aiohttp_client_cache.backends import CacheBackend, get_valid_kwargs
from aiohttp_client_cache.cache_control import CacheActions, ExpirationTime, compose_refresh_headers
from aiohttp_client_cache.response import AnyResponse, CachedResponse, set_response_defaults
from aiohttp_client_cache.signatures import extend_signature

if TYPE_CHECKING:
    from typing import Unpack

    from aiohttp.client import _RequestContextManager, _RequestOptions

    class _ExpandedRequestOptions(_RequestOptions, total=False):
        expire_after: ExpirationTime
        refresh: bool

    MIXIN_BASE = ClientSession

else:
    MIXIN_BASE = object

logger = getLogger(__name__)


class CacheMixin(MIXIN_BASE):
    """A mixin class for :py:class:`aiohttp.ClientSession` that adds caching support"""

    @extend_signature(ClientSession.__init__)
    def __init__(
        self,
        base_url: StrOrURL | None = None,
        *,
        cache: CacheBackend | None = None,
        **kwargs,
    ):
        self.cache = cache or CacheBackend()
        # Drops a key's Lock as soon as nothing is contending for it
        self._locks: WeakValueDictionary[str, Lock] = WeakValueDictionary()
        self._null_lock = nullcontext()

        # Pass along any valid kwargs for ClientSession (or custom session superclass)
        session_kwargs = get_valid_kwargs(super().__init__, {**kwargs, 'base_url': base_url})
        super().__init__(**session_kwargs)

    @property
    def _cache_json_serialize(self) -> Callable[[Any], str | bytes]:
        json_serialize_bytes = getattr(self, '_json_serialize_bytes', None)
        return self.json_serialize if json_serialize_bytes is None else json_serialize_bytes

    @extend_signature(ClientSession._request)
    async def _request(
        self,
        method: str,
        str_or_url: StrOrURL,
        expire_after: ExpirationTime = None,
        refresh: bool = False,
        **kwargs,
    ) -> CachedResponse:
        """Wrapper around :py:meth:`.SessionClient._request` that adds caching"""
        if not self.cache.is_method_allowed(method):
            logger.debug(f'Method {method} is not cached; making request to {str_or_url}')
            return set_response_defaults(await super()._request(method, str_or_url, **kwargs))

        # Attempt to fetch cached response
        headers = self._prepare_headers(kwargs.get('headers', None))
        kwargs['headers'] = headers
        url = self._resolve_url(str_or_url)
        key = self.cache.create_key(method, url, **self._cache_key_kwargs(url, **kwargs))
        actions = self.cache.create_cache_actions(
            key, url, expire_after=expire_after, refresh=refresh, **kwargs
        )

        if actions.skip_read:
            lock: Lock | nullcontext = self._null_lock
        else:
            try:
                lock = self._locks[key]
            except KeyError:
                lock = self._locks[key] = Lock()

        async with lock:
            response = await self.cache.request(actions)

            if actions.revalidate and response:
                from_cache, new_response = await self._refresh_cached_response(
                    method, str_or_url, response, actions, **kwargs
                )
                if not from_cache:
                    return set_response_defaults(new_response)
                return cast(CachedResponse, new_response)

            # Restore any cached cookies to the session
            if response:
                self._restore_cookies(response)
                return response
            # If the response was missing or expired, send and cache a new request
            else:
                if actions.skip_read:
                    logger.debug(f'Reading from cache was skipped; making request to {str_or_url}')
                else:
                    logger.debug(f'Cached response not found; making request to {str_or_url}')
                new_response = await super()._request(method, str_or_url, **kwargs)
                actions.update_from_response(new_response)
                if await self.cache.is_cacheable(new_response, actions):
                    await self.cache.save_response(new_response, actions.key, actions.expires)
                return set_response_defaults(new_response)

    def _restore_cookies(self, response: AnyResponse):
        if not getattr(self.cache, 'restore_cookies', True):
            return
        for redirect in response.history:
            self.cookie_jar.update_cookies(redirect.cookies or {}, redirect.url)
        self.cookie_jar.update_cookies(response.cookies or {}, response.url)

    async def _refresh_cached_response(
        self,
        method: str,
        str_or_url: StrOrURL,
        cached_response: CachedResponse,
        actions: CacheActions,
        **kwargs,
    ) -> tuple[bool, AnyResponse]:
        """Checks if the cached response is still valid using conditional requests if supported"""

        # check whether we can do a conditional request,
        # i.e. if the necessary headers are present (ETag, Last-Modified)
        conditional_request_supported, refresh_headers = compose_refresh_headers(
            kwargs.get('headers'), cached_response.headers
        )

        if conditional_request_supported:
            logger.debug(f'Refreshing cached response; making request to {str_or_url}')
            kwargs['headers'] = refresh_headers
            refreshed_response = await super()._request(method, str_or_url, **kwargs)

            if refreshed_response.status == 304:
                # aiohttp has already updated the cookie jar from the HTTP response.
                logger.debug('Cached response not modified; returning cached response')
                return True, cached_response
            else:
                actions.update_from_response(refreshed_response)
                if await self.cache.is_cacheable(refreshed_response, actions):
                    logger.debug('Cached response refreshed; updating cache')
                    await self.cache.save_response(refreshed_response, actions.key, actions.expires)
                else:
                    logger.debug('Cached response refreshed; deleting from cache')
                    await self.cache.delete(actions.key)

                return False, refreshed_response
        else:
            logger.debug(
                'Conditional requests not supported, no ETag or Last-Modified headers present; '
                'returning cached response'
            )
            self._restore_cookies(cached_response)
            return True, cached_response

    async def delete_url(self, url: StrOrURL, method: str = 'GET', **kwargs: Any):
        """Like :py:meth:`.CacheBackend.delete_url`, with keys created like this session's requests"""
        resolved_url = self._resolve_url(url)
        await self.cache.delete_url(
            resolved_url, method, **self._cache_key_kwargs(resolved_url, **kwargs)
        )

    async def has_url(self, url: StrOrURL, method: str = 'GET', **kwargs: Any) -> bool:
        """Like :py:meth:`.CacheBackend.has_url`, with keys created like this session's requests"""
        resolved_url = self._resolve_url(url)
        return await self.cache.has_url(
            resolved_url, method, **self._cache_key_kwargs(resolved_url, **kwargs)
        )

    def _resolve_url(self, str_or_url: StrOrURL) -> URL:
        url = URL(str_or_url)
        if self._base_url and not url.is_absolute():
            return self._base_url.join(url)
        return url

    def _cache_key_kwargs(self, url: URL, **kwargs: Any) -> dict[str, Any]:
        key_kwargs = {
            **kwargs,
            'headers': self._prepare_headers(kwargs.get('headers')),
            'json_serialize': self._cache_json_serialize,
        }
        if getattr(self.cache, 'include_headers', False):
            # Mirror aiohttp: per-request auth/cookies override the
            # session-level defaults and cookie jar for this URL.
            if key_kwargs.get('auth') is None:
                key_kwargs['auth'] = getattr(self, '_default_auth', None)
            # An unsafe jar also sends cookies for IP/localhost hosts, so
            # they must be keyed too; filter_cookies() drops them otherwise.
            unsafe = getattr(self.cookie_jar, 'unsafe', False)
            jar_cookies = self._filter_cookies(self.cookie_jar, url, unsafe)
            if jar_cookies:
                key_kwargs['session_cookies'] = {
                    name: morsel.value for name, morsel in jar_cookies.items()
                }
            if kwargs.get('cookies'):
                request_jar = CookieJar(unsafe=unsafe)
                request_jar.update_cookies(kwargs['cookies'])
                request_cookies = self._filter_cookies(request_jar, url, unsafe)
                key_kwargs['cookies'] = {
                    name: morsel.value for name, morsel in request_cookies.items()
                }
        return key_kwargs

    @staticmethod
    def _filter_cookies(cookie_jar: Any, url: URL, unsafe: bool):
        # DummyCookieJar and aiohttp < 3.9 have no unsafe parameter
        try:
            return cookie_jar.filter_cookies(url, unsafe=unsafe)
        except TypeError:
            return cookie_jar.filter_cookies(url)

    async def close(self):
        """Close both aiohttp connector and any backend connection(s) on contextmanager exit"""
        await super().close()
        await self.cache._close_if_enabled()

    @asynccontextmanager
    async def disabled(self):
        """Temporarily disable the cache

        The previous cache state is restored even if the block raises or is cancelled.

        Example:

            >>> async with CachedSession() as session:
            >>>     await session.get('http://httpbin.org/ip')
            >>>     async with session.disabled():
            >>>         # Will return a new response, not a cached one
            >>>         await session.get('http://httpbin.org/ip')
        """
        token = self.cache._disabled.set(True)
        try:
            yield
        finally:
            self.cache._disabled.reset(token)

    async def delete_expired_responses(self):
        """Remove all expired responses from the cache"""
        await self.cache.delete_expired_responses()

    if TYPE_CHECKING:

        def get(
            self,
            url: StrOrURL,
            **kwargs: Unpack[_ExpandedRequestOptions],
        ) -> _RequestContextManager: ...

        def options(
            self,
            url: StrOrURL,
            **kwargs: Unpack[_ExpandedRequestOptions],
        ) -> _RequestContextManager: ...

        def head(
            self,
            url: StrOrURL,
            **kwargs: Unpack[_ExpandedRequestOptions],
        ) -> _RequestContextManager: ...

        def post(
            self,
            url: StrOrURL,
            **kwargs: Unpack[_ExpandedRequestOptions],
        ) -> _RequestContextManager: ...

        def put(
            self,
            url: StrOrURL,
            **kwargs: Unpack[_ExpandedRequestOptions],
        ) -> _RequestContextManager: ...

        def patch(
            self,
            url: StrOrURL,
            **kwargs: Unpack[_ExpandedRequestOptions],
        ) -> _RequestContextManager: ...

        def delete(
            self,
            url: StrOrURL,
            **kwargs: Unpack[_ExpandedRequestOptions],
        ) -> _RequestContextManager: ...


# Ignore aiohttp warning: "Inheritance from ClientSession is discouraged"
# Since only _request() is overridden, there is minimal chance of breakage, but still possible
with warnings.catch_warnings():
    warnings.simplefilter('ignore')

    class CachedSession(CacheMixin, ClientSession):
        """A drop-in replacement for :py:class:`aiohttp.ClientSession` that adds caching support

        Args:
            cache: A cache backend object. See :py:mod:`aiohttp_client_cache.backends` for
                options. If not provided, an in-memory cache will be used.
        """

        async def __aenter__(self) -> Self:
            return self
