"""TokenManager: one API call per token lifetime."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.ezviz_cloud.api import (
    AccessToken,
    EzvizCloudAuthError,
    EzvizCloudError,
    EzvizCloudTokenError,
)
from custom_components.ezviz_cloud.token import TokenManager


def _manager(*tokens: AccessToken) -> tuple[TokenManager, MagicMock]:
    api = MagicMock()
    api.async_get_token = AsyncMock(side_effect=list(tokens))
    return TokenManager(api), api


async def test_reuses_token_while_far_from_expiry() -> None:
    fresh = AccessToken("at.1", dt_util.utcnow() + timedelta(days=6))
    manager, api = _manager(fresh)
    assert manager.expires_at is None
    assert (await manager.async_get_token()).token == "at.1"
    assert (await manager.async_get_token()).token == "at.1"
    assert api.async_get_token.await_count == 1
    assert manager.expires_at == fresh.expires_at.isoformat()


async def test_renews_when_less_than_a_day_is_left() -> None:
    now = dt_util.utcnow()
    manager, api = _manager(
        AccessToken("at.1", now + timedelta(days=1, hours=1)),
        AccessToken("at.2", now + timedelta(days=8)),
    )
    await manager.async_get_token()
    with patch(
        "custom_components.ezviz_cloud.token.dt_util.utcnow",
        return_value=now + timedelta(hours=2),
    ):
        assert (await manager.async_get_token()).token == "at.2"
    assert api.async_get_token.await_count == 2


async def test_a_refused_token_is_replaced_once() -> None:
    later = dt_util.utcnow() + timedelta(days=6)
    manager, api = _manager(AccessToken("at.1", later), AccessToken("at.2", later))
    call = AsyncMock(side_effect=[EzvizCloudTokenError("10002"), ["camera"]])
    assert await manager.async_call(call) == ["camera"]
    assert [c.args for c in call.await_args_list] == [("at.1",), ("at.2",)]
    # Another caller that still holds the old one does not ask for a third token.
    assert (await manager.async_get_token(rejected="at.1")).token == "at.2"
    assert api.async_get_token.await_count == 2


async def test_a_new_token_refused_too_is_an_error() -> None:
    later = dt_util.utcnow() + timedelta(days=6)
    manager, api = _manager(AccessToken("at.1", later), AccessToken("at.2", later))
    call = AsyncMock(side_effect=EzvizCloudTokenError("10002"))
    with pytest.raises(EzvizCloudTokenError):
        await manager.async_call(call)
    assert call.await_count == 2
    assert api.async_get_token.await_count == 2
    # The token refused last is not kept for the next caller.
    assert manager.expires_at is None


async def test_rejected_credentials_ask_the_user_again() -> None:
    api = MagicMock()
    api.async_get_token = AsyncMock(side_effect=EzvizCloudAuthError("10030"))
    on_rejected = MagicMock()
    with pytest.raises(EzvizCloudAuthError):
        await TokenManager(api, on_rejected).async_get_token()
    on_rejected.assert_called_once_with()


async def test_a_refused_token_is_forgotten_even_when_no_other_comes() -> None:
    later = dt_util.utcnow() + timedelta(days=6)
    manager, api = _manager(AccessToken("at.1", later))
    await manager.async_get_token()
    api.async_get_token.side_effect = [EzvizCloudError("down"), AccessToken("at.2", later)]
    with pytest.raises(EzvizCloudError):
        await manager.async_get_token(rejected="at.1")
    assert (await manager.async_get_token()).token == "at.2"
