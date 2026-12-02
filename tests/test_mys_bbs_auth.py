from __future__ import annotations

import json

import httpx
import pytest

from gsuid_cli.core.http import HttpClient
from gsuid_cli.providers.mys import MysProvider
from gsuid_cli.providers.mys.constants import (
    CHECK_QRCODE_HYP_PATH,
    CREATE_AUTH_TICKET_PATH,
    EXCHANGE_TOKEN_PATH,
    LOGIN_BY_AUTH_TICKET_PATH,
)


@pytest.mark.parametrize(
    "failure", ["ticket", "missing-ticket", "login", "missing-token", "network"]
)
def test_qrcode_scope_upgrade_failure_retains_original_credentials(failure) -> None:
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == CHECK_QRCODE_HYP_PATH:
            data = {
                "status": "Confirmed",
                "tokens": [{"name": "stoken", "token": "hyp-token"}],
                "user_info": {"aid": "123", "mid": "hyp-mid"},
            }
        elif request.url.path == CREATE_AUTH_TICKET_PATH:
            if failure == "network":
                raise httpx.ConnectError("offline", request=request)
            if failure == "ticket":
                return httpx.Response(200, json={"retcode": -100, "data": {"ticket": "rejected"}})
            data = {} if failure == "missing-ticket" else {"ticket": "ticket"}
        elif request.url.path == LOGIN_BY_AUTH_TICKET_PATH:
            if failure == "login":
                return httpx.Response(
                    200, json={"retcode": -100, "data": {"token": {"token": "rejected"}}}
                )
            data = {"token": {}}
        elif request.url.path == EXCHANGE_TOKEN_PATH:
            body = json.loads(request.content)
            assert body["src_token"]["token"] == "hyp-token"
            assert body["mid"] == "hyp-mid"
            data = {"token": {"token": "cookie" if body["dst_token_type"] == 4 else "ltoken"}}
        else:
            raise AssertionError(request.url)
        return httpx.Response(200, json={"retcode": 0, "data": data})

    provider = MysProvider(
        HttpClient(timeout=1, cache_policy="off", transport=httpx.MockTransport(handler))
    )
    result = provider.complete_qrcode_login(
        app_id="2", ticket="qr-ticket", device="qr-device", uid="100000001", region="cn"
    )
    assert result.data["stoken"] == "stuid=123;stoken=hyp-token;mid=hyp-mid"
    assert "cookie_token=cookie" in result.data["cookie"]
    login_requests = [r for r in requests if r.url.path == LOGIN_BY_AUTH_TICKET_PATH]
    assert len(login_requests) == (1 if failure in ("login", "missing-token") else 0)


def test_scope_upgrade_keeps_account_fields_when_response_omits_them() -> None:
    requests = []

    def handler(request):
        requests.append(request)
        data = {"ticket": "ticket"} if len(requests) == 1 else {"token": {"token": "bbs-token"}}
        return httpx.Response(200, json={"retcode": 0, "data": data})

    provider = MysProvider(
        HttpClient(timeout=1, cache_policy="off", transport=httpx.MockTransport(handler))
    )
    result = provider._upgrade_bbs_stoken(
        stoken_cookie="stuid=123;stoken=hyp-token;mid=hyp-mid",
        region="cn",
        device_id="bound-device",
        device_fp="bound-fp",
        device_info="Google/Pixel 8/shiba:15/BUILD",
    )
    assert result == "stuid=123;stoken=bbs-token;mid=hyp-mid"
    for request in requests:
        assert request.headers["x-rpc-device_id"] == "bound-device"
        assert request.headers["x-rpc-device_fp"] == "bound-fp"
    assert requests[1].headers["x-rpc-device_name"] == "Google%20Pixel 8"
    assert requests[1].headers["x-rpc-device_model"] == "Pixel 8"
    assert requests[1].headers["x-rpc-sys_version"] == "15"


def test_scope_upgrade_skips_legacy_token_without_mid() -> None:
    def handler(request):
        raise AssertionError(request.url)

    provider = MysProvider(
        HttpClient(timeout=1, cache_policy="off", transport=httpx.MockTransport(handler))
    )
    assert (
        provider._upgrade_bbs_stoken(
            stoken_cookie="stuid=123;stoken=legacy", region="cn", device_id="device"
        )
        is None
    )
