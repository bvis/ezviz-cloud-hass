"""Keeps one valid access token per config entry, renewing it on demand."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from homeassistant.util import dt as dt_util

from .api import AccessToken, EzvizCloudApi, EzvizCloudAuthError, EzvizCloudTokenError
from .const import TOKEN_RENEW_MARGIN


class TokenManager:
    """Hands out a cached token and only calls the platform when it is close to expiry.

    Tokens are fetched lazily, when a card starts a stream, so an idle install
    makes no API calls at all after setup.
    """

    def __init__(self, api: EzvizCloudApi, on_rejected: Callable[[], None] | None = None) -> None:
        self.api = api
        # Called when EZVIZ rejects the AppKey/AppSecret, so the user is asked for them.
        self._on_rejected = on_rejected
        self._token: AccessToken | None = None
        self._lock = asyncio.Lock()

    @property
    def expires_at(self) -> str | None:
        """Expiry of the cached token, for diagnostics."""
        return self._token.expires_at.isoformat() if self._token else None

    async def async_get_token(self, *, rejected: str | None = None) -> AccessToken:
        """Return a token valid for at least TOKEN_RENEW_MARGIN.

        ``rejected`` is a token EZVIZ just refused: the cached copy is dropped and
        EZVIZ is asked again (it may answer with the same one).
        """
        async with self._lock:
            if self._token is not None and self._token.token == rejected:
                self._token = None
            if (
                self._token is None
                or self._token.expires_at - dt_util.utcnow() < TOKEN_RENEW_MARGIN
            ):
                try:
                    self._token = await self.api.async_get_token()
                except EzvizCloudAuthError:
                    if self._on_rejected is not None:
                        self._on_rejected()
                    raise
            return self._token

    async def async_call[T](self, call: Callable[[str], Awaitable[T]]) -> T:
        """Run ``call`` with the token; once more with a new one if EZVIZ refuses it."""
        token = (await self.async_get_token()).token
        try:
            return await call(token)
        except EzvizCloudTokenError:
            token = (await self.async_get_token(rejected=token)).token
        try:
            return await call(token)
        except EzvizCloudTokenError:
            # Refused too (EZVIZ may hand out the same one): don't keep it for the next caller.
            if self._token is not None and self._token.token == token:
                self._token = None
            raise
