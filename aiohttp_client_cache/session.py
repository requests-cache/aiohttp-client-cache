"""Core functions for cache configuration"""

from __future__ import annotations

import warnings
from asyncio import Lock
from collections.abc import Callable
from contextlib import asynccontextmanager, nullcontext
from logging import getLogger
from typing import TYPE_CHECKING, Any, Self, cast
from weakref import WeakValueDictionary

from aiohttp import ClientSession
from aiohttp.typedefs import StrOrURL
from yarl import URL

from aiohttp_client_cache._revalidation import classify_validators, update_cached_response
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
        key = self.cache.create_key(
            method, url, json_serialize=self._cache_json_serialize, **kwargs
        )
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

        if not conditional_request_supported:
            self._restore_cookies(cached_response)
            return True, cached_response

        original_headers = kwargs.get('headers')
        kwargs['headers'] = refresh_headers
        refreshed_response = await super()._request(method, str_or_url, **kwargs)
        if refreshed_response.status == 304:
            # Use the backend's normalized identity, including its ignored query parameters.
            cached_key = self.cache.create_key(cached_response.method, cached_response.url)
            refreshed_key = self.cache.create_key(refreshed_response.method, refreshed_response.url)
            match = (
                classify_validators(cached_response.headers, refreshed_response.headers)
                if cached_key == refreshed_key
                else 'incompatible'
            )
            if match == 'absent':
                refreshed_response.release()
                return True, cached_response
            if match == 'compatible':
                refreshed_response.release()
                updated = update_cached_response(cached_response, refreshed_response)
                # Re-evaluate alias safety against this request's redirects, not old history.
                updated.history = tuple(
                    [
                        await CachedResponse.from_client_response(r)
                        for r in refreshed_response.history
                    ]
                )
                actions.update_from_response(updated)
                updated.expires = actions.expires
                if await self.cache.is_cacheable(updated, actions):
                    await self.cache.save_response(updated, actions.key, updated.expires)
                else:
                    await self.cache.delete(actions.key)
                return True, updated
            if method.upper() not in {'GET', 'HEAD'}:
                return False, refreshed_response

            # Never associate the old body with a different representation's validator.
            # Retry once, removing only preconditions generated by this cache.
            refreshed_response.release()
            kwargs['headers'] = original_headers
            refreshed_response = await super()._request(method, str_or_url, **kwargs)
            if refreshed_response.status == 304:
                await self.cache.delete(actions.key)
                return False, refreshed_response

        actions.update_from_response(refreshed_response)
        if await self.cache.is_cacheable(refreshed_response, actions):
            await self.cache.save_response(refreshed_response, actions.key, actions.expires)
        else:
            await self.cache.delete(actions.key)
        return False, refreshed_response

    async def delete_url(self, url: StrOrURL, method: str = 'GET', **kwargs: Any):
        """Like :py:meth:`.CacheBackend.delete_url`, with keys created like this session's requests"""
        await self.cache.delete_url(
            self._resolve_url(url), method, **self._cache_key_kwargs(**kwargs)
        )

    async def has_url(self, url: StrOrURL, method: str = 'GET', **kwargs: Any) -> bool:
        """Like :py:meth:`.CacheBackend.has_url`, with keys created like this session's requests"""
        return await self.cache.has_url(
            self._resolve_url(url), method, **self._cache_key_kwargs(**kwargs)
        )

    def _resolve_url(self, str_or_url: StrOrURL) -> URL:
        url = URL(str_or_url)
        if self._base_url and not url.is_absolute():
            return self._base_url.join(url)
        return url

    def _cache_key_kwargs(self, **kwargs: Any) -> dict[str, Any]:
        return {
            **kwargs,
            'headers': self._prepare_headers(kwargs.get('headers')),
            'json_serialize': self._cache_json_serialize,
        }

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
