"""Minimal client for the EZVIZ Open Platform: access tokens, the camera list, live URLs."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import aiohttp

from .const import REGIONS

# Open Platform result codes that mean the appKey/appSecret pair is wrong,
# as opposed to a transient failure worth retrying.
_AUTH_ERROR_CODES = {"10005", "10017", "10030"}
# The access token expired or was withdrawn: a new one is needed.
_TOKEN_ERROR_CODE = "10002"
_TIMEOUT = aiohttp.ClientTimeout(total=15)


class EzvizCloudError(Exception):
    """The Open Platform could not be reached or answered with an error."""


class EzvizCloudAuthError(EzvizCloudError):
    """The appKey/appSecret pair was rejected."""


class EzvizCloudTokenError(EzvizCloudError):
    """The access token no longer works, although its expiry has not come."""


def _raise_for_code(body: dict[str, Any], what: str) -> None:
    """Raise unless the platform answered 200."""
    if (code := str(body.get("code"))) != "200":
        error = EzvizCloudTokenError if code == _TOKEN_ERROR_CODE else EzvizCloudError
        raise error(f"{what} failed: {code} {body.get('msg')}")


@contextlib.contextmanager
def _parsing() -> Iterator[None]:
    """An answer that isn't shaped as documented (a captive portal's page, a vendor
    error page) is a failure to retry, not a crash."""
    try:
        yield
    except (AttributeError, KeyError, TypeError, ValueError) as err:
        raise EzvizCloudError(f"Unexpected answer from EZVIZ: {err!r}") from err


@dataclass(frozen=True)
class AccessToken:
    """An Open Platform access token and the moment it stops working."""

    token: str
    expires_at: datetime


@dataclass(frozen=True)
class Camera:
    """One camera channel of the account."""

    serial: str
    channel: int
    name: str
    encrypted: bool


class EzvizCloudApi:
    """Talks to the Open Platform for one appKey in one region."""

    def __init__(
        self, session: aiohttp.ClientSession, domain: str, app_key: str, app_secret: str
    ) -> None:
        self._session = session
        self.domain = domain
        # Host inside ezopen:// addresses: the China platform rejects the global one.
        self.ezopen_host = "open.ys7.com" if domain == REGIONS["cn"] else "open.ezviz.com"
        self._app_key = app_key
        self._app_secret = app_secret

    async def _post(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        """POST a form to the platform and return the body, raising on network errors."""
        try:
            async with self._session.post(
                f"{self.domain}{path}", data=data, timeout=_TIMEOUT
            ) as resp:
                resp.raise_for_status()
                body: dict[str, Any] = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise EzvizCloudError(f"Cannot reach {self.domain}: {err}") from err
        return body

    async def async_get_token(self) -> AccessToken:
        """Request an access token. The platform returns the current one until it expires."""
        with _parsing():
            body = await self._post(
                "/api/lapp/token/get", {"appKey": self._app_key, "appSecret": self._app_secret}
            )
            code = str(body.get("code"))
            if code in _AUTH_ERROR_CODES:
                raise EzvizCloudAuthError(body.get("msg") or code)
            data = body.get("data") or {}
            if code != "200" or not data.get("accessToken"):
                raise EzvizCloudError(f"Token request failed: {code} {body.get('msg')}")
            return AccessToken(
                token=data["accessToken"],
                expires_at=datetime.fromtimestamp(data["expireTime"] / 1000, tz=UTC),
            )

    async def async_get_cameras(self, access_token: str) -> list[Camera]:
        """List every camera channel of the account, following the pages."""
        cameras: list[Camera] = []
        with _parsing():
            while True:
                body = await self._post(
                    "/api/lapp/camera/list",
                    {"accessToken": access_token, "pageStart": len(cameras) // 50, "pageSize": 50},
                )
                _raise_for_code(body, "Camera list")
                page = body.get("data") or []
                cameras += [
                    Camera(
                        serial=c["deviceSerial"],
                        channel=int(c.get("channelNo") or 1),
                        name=c.get("channelName") or c["deviceSerial"],
                        encrypted=bool(c.get("isEncrypt")),
                    )
                    for c in page
                ]
                if len(page) < 50 or len(cameras) >= int(
                    (body.get("page") or {}).get("total") or 0
                ):
                    return cameras

    async def async_live_url(
        self, access_token: str, serial: str, channel: int, code: str | None
    ) -> str:
        """Return a camera's live WebSocket URL, with its session token appended."""
        ezopen = f"ezopen://{code + '@' if code else ''}{self.ezopen_host}/{serial}/{channel}.live"
        with _parsing():
            body = await self._post(
                "/api/lapp/live/url/ezopen",
                {
                    "accessToken": access_token,
                    "ezopen": ezopen,
                    "isFlv": "false",
                    "isHttp": "false",
                    "userAgent": "HomeAssistant",
                },
            )
            _raise_for_code(body, "Live URL request")
            data = body.get("data") or {}
            if not data.get("url"):
                raise EzvizCloudError("Live URL request failed: no address in the answer")
            if "?" not in data["url"]:
                raise ValueError("live address without parameters")
            return f"{data['url']}&ssn={data['token']}&auth=1&biz=4&cln=100"
