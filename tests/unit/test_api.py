"""EzvizCloudApi: token parsing and error classification."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.ezviz_cloud.api import (
    Camera,
    EzvizCloudApi,
    EzvizCloudAuthError,
    EzvizCloudError,
    EzvizCloudTokenError,
)


def _api(
    body: dict | None = None, exc: Exception | None = None, bodies: list[dict] | None = None
) -> tuple[EzvizCloudApi, MagicMock]:
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json = AsyncMock(side_effect=bodies) if bodies else AsyncMock(return_value=body)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=resp)
    ctx.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.post = MagicMock(side_effect=exc) if exc else MagicMock(return_value=ctx)
    return EzvizCloudApi(session, "https://ieuopen.ezvizlife.com", "key", "secret"), session


async def test_returns_token_and_expiry() -> None:
    api, session = _api(
        {"code": "200", "data": {"accessToken": "at.abc", "expireTime": 1791673050635}}
    )
    token = await api.async_get_token()
    assert token.token == "at.abc"
    assert token.expires_at == datetime.fromtimestamp(1791673050.635, tz=UTC)
    session.post.assert_called_once()
    assert session.post.call_args.args[0] == "https://ieuopen.ezvizlife.com/api/lapp/token/get"
    assert session.post.call_args.kwargs["data"] == {"appKey": "key", "appSecret": "secret"}


@pytest.mark.parametrize("code", ["10005", "10017", "10030"])
async def test_credential_codes_raise_auth_error(code: str) -> None:
    api, _ = _api({"code": code, "msg": "AppKey doesn't exist"})
    with pytest.raises(EzvizCloudAuthError):
        await api.async_get_token()


async def test_other_codes_raise_generic_error() -> None:
    api, _ = _api({"code": "49999", "msg": "Data exception"})
    with pytest.raises(EzvizCloudError) as err:
        await api.async_get_token()
    assert not isinstance(err.value, EzvizCloudAuthError)


async def test_success_without_token_is_an_error() -> None:
    api, _ = _api({"code": "200", "data": None})
    with pytest.raises(EzvizCloudError):
        await api.async_get_token()


@pytest.mark.parametrize("exc", [aiohttp.ClientError("boom"), TimeoutError()])
async def test_network_failures_raise_generic_error(exc: Exception) -> None:
    api, _ = _api(exc=exc)
    with pytest.raises(EzvizCloudError) as err:
        await api.async_get_token()
    assert not isinstance(err.value, EzvizCloudAuthError)


def _cam(i: int) -> dict:
    return {"deviceSerial": f"BK{i}", "channelNo": 1, "channelName": f"Cam {i}", "isEncrypt": 1}


async def test_lists_cameras_across_pages() -> None:
    api, session = _api(
        bodies=[
            {"code": "200", "data": [_cam(i) for i in range(50)], "page": {"total": 51}},
            {
                "code": "200",
                "data": [{"deviceSerial": "BKX", "isEncrypt": 0}],
                "page": {"total": 51},
            },
        ]
    )
    cameras = await api.async_get_cameras("at.x")
    assert len(cameras) == 51
    assert cameras[0] == Camera("BK0", 1, "Cam 0", True)
    assert cameras[-1] == Camera("BKX", 1, "BKX", False)
    assert [c.kwargs["data"]["pageStart"] for c in session.post.call_args_list] == [0, 1]
    assert session.post.call_args.args[0] == "https://ieuopen.ezvizlife.com/api/lapp/camera/list"


async def test_camera_list_error_code_raises() -> None:
    api, _ = _api({"code": "10002", "msg": "accessToken expired"})
    with pytest.raises(EzvizCloudError):
        await api.async_get_cameras("at.x")


async def test_live_url_appends_the_session_token() -> None:
    api, session = _api({"code": "200", "data": {"url": "wss://vtm/live?dev=BK1", "token": "t"}})
    url = await api.async_live_url("at.x", "BK1", 1, "CODE")
    assert url == "wss://vtm/live?dev=BK1&ssn=t&auth=1&biz=4&cln=100"
    assert session.post.call_args.args[0].endswith("/api/lapp/live/url/ezopen")
    assert (
        session.post.call_args.kwargs["data"]["ezopen"] == "ezopen://CODE@open.ezviz.com/BK1/1.live"
    )


async def test_live_url_without_code() -> None:
    api, session = _api({"code": "200", "data": {"url": "wss://vtm/live?x", "token": "t"}})
    await api.async_live_url("at.x", "BK1", 1, None)
    assert session.post.call_args.kwargs["data"]["ezopen"] == "ezopen://open.ezviz.com/BK1/1.live"


async def test_live_url_uses_the_china_host_on_cn() -> None:
    api, session = _api({"code": "200", "data": {"url": "wss://vtm/live?x", "token": "t"}})
    api = EzvizCloudApi(session, "https://open.ys7.com", "k", "s")
    await api.async_live_url("at.x", "BK1", 1, None)
    assert session.post.call_args.kwargs["data"]["ezopen"] == "ezopen://open.ys7.com/BK1/1.live"


async def test_live_url_reports_platform_error() -> None:
    api, _ = _api({"code": "60019", "msg": "nope"})
    with pytest.raises(EzvizCloudError, match="60019"):
        await api.async_live_url("at.x", "BK1", 1, "CODE")


async def test_a_body_that_is_not_json_is_a_generic_error() -> None:
    # A captive portal or a vendor error page answers HTML with a 200.
    api, _ = _api()
    api._session.post.return_value.__aenter__.return_value.json = AsyncMock(
        side_effect=ValueError("Expecting value")
    )
    with pytest.raises(EzvizCloudError, match="Unexpected answer"):
        await api.async_get_token()


@pytest.mark.parametrize(
    "body",
    [
        ["not", "an", "object"],
        {"code": "200", "data": {"accessToken": "at.abc"}},
        {"code": "200", "data": {"accessToken": "at.abc", "expireTime": "soon"}},
    ],
)
async def test_malformed_token_answer_is_a_generic_error(body: object) -> None:
    api, _ = _api(body)  # type: ignore[arg-type]
    with pytest.raises(EzvizCloudError, match="Unexpected answer"):
        await api.async_get_token()


@pytest.mark.parametrize("data", [[{"channelNo": 1}], ["text"], {"not": "a list"}])
async def test_malformed_camera_list_is_a_generic_error(data: object) -> None:
    api, _ = _api({"code": "200", "data": data, "page": {"total": 1}})
    with pytest.raises(EzvizCloudError, match="Unexpected answer"):
        await api.async_get_cameras("at.abc")


@pytest.mark.parametrize(
    "data", [{"url": "wss://host/live?dev=BK1"}, {"url": "wss://host/live", "token": "ssn"}]
)
async def test_malformed_live_url_is_a_generic_error(data: dict) -> None:
    api, _ = _api({"code": "200", "data": data})
    with pytest.raises(EzvizCloudError, match="Unexpected answer"):
        await api.async_live_url("at.abc", "BK1", 1, None)


async def test_token_error_code_wins_over_a_token_in_the_body() -> None:
    api, _ = _api(
        {"code": "49999", "msg": "nope", "data": {"accessToken": "at.abc", "expireTime": 1}}
    )
    with pytest.raises(EzvizCloudError, match="Token request failed: 49999 nope"):
        await api.async_get_token()


async def test_auth_error_carries_the_platform_message() -> None:
    api, _ = _api({"code": "10017", "msg": "AppKey doesn't exist"})
    with pytest.raises(EzvizCloudAuthError, match="AppKey doesn't exist"):
        await api.async_get_token()


async def test_camera_pages_are_asked_fifty_at_a_time() -> None:
    api, session = _api(
        bodies=[
            {"code": "200", "data": [_cam(i) for i in range(50)], "page": {"total": 60}},
            {"code": "200", "data": [_cam(i) for i in range(50, 60)], "page": {"total": 60}},
        ]
    )
    assert len(await api.async_get_cameras("at.x")) == 60
    sent = [c.kwargs["data"] for c in session.post.call_args_list]
    assert [(d["pageStart"], d["pageSize"]) for d in sent] == [(0, 50), (1, 50)]
    assert all(type(d["pageStart"]) is int for d in sent)


async def test_camera_list_stops_when_a_full_page_is_the_last_one() -> None:
    api, session = _api(
        bodies=[{"code": "200", "data": [_cam(i) for i in range(50)], "page": {"total": 50}}]
    )
    assert len(await api.async_get_cameras("at.x")) == 50
    session.post.assert_called_once()


async def test_camera_list_stops_on_a_short_page_whatever_the_total_says() -> None:
    api, session = _api(
        bodies=[{"code": "200", "data": [_cam(i) for i in range(3)], "page": {"total": 100}}]
    )
    assert len(await api.async_get_cameras("at.x")) == 3
    session.post.assert_called_once()


async def test_camera_keeps_its_channel_number() -> None:
    api, _ = _api({"code": "200", "data": [{"deviceSerial": "NVR", "channelNo": 3}]})
    assert await api.async_get_cameras("at.x") == [Camera("NVR", 3, "NVR", False)]


async def test_live_url_error_code_wins_over_a_url_in_the_body() -> None:
    api, _ = _api({"code": "60019", "msg": "nope", "data": {"url": "wss://h/live?x", "token": "t"}})
    with pytest.raises(EzvizCloudError, match="Live URL request failed: 60019 nope"):
        await api.async_live_url("at.x", "BK1", 1, None)


async def test_a_refused_token_has_its_own_error() -> None:
    api, _ = _api({"code": "10002", "msg": "accessToken expired"})
    with pytest.raises(EzvizCloudTokenError):
        await api.async_get_cameras("at.x")
    with pytest.raises(EzvizCloudTokenError):
        await api.async_live_url("at.x", "BK1", 1, None)


async def test_live_url_answer_that_is_not_json_is_a_generic_error() -> None:
    api, _ = _api(bodies=[ValueError("not json")])  # type: ignore[list-item]
    with pytest.raises(EzvizCloudError):
        await api.async_live_url("at.x", "BK1", 1, None)


async def test_live_url_answer_without_an_address_is_an_error() -> None:
    api, _ = _api({"code": "200", "data": {}})
    with pytest.raises(EzvizCloudError, match="no address"):
        await api.async_live_url("at.x", "BK1", 1, None)
