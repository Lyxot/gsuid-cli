from __future__ import annotations

import hashlib
import json

import httpx
import pytest
from helpers import run_json

from gsuid_cli.core.errors import CliError
from gsuid_cli.core.http import HttpClient
from gsuid_cli.core.models import CommandResult
from gsuid_cli.core.secrets import SecretStore
from gsuid_cli.core.state import state_db
from gsuid_cli.providers.mys import MysProvider, auth as mys_auth
from gsuid_cli.providers.mys.constants import (
    BBS_DETAIL_PATH,
    BBS_LIKE_PATH,
    BBS_LIST_PATH,
    BBS_SHARE_PATH,
    BBS_SIGN_PATH,
    BBS_SIGN_SALT,
    BBS_TASKS_LIST_PATH,
    CREATE_AUTH_TICKET_PATH,
    LOGIN_BY_AUTH_TICKET_PATH,
)


def _bbs_provider(monkeypatch, tmp_path, handler):
    monkeypatch.setenv("GSUID_HOME", str(tmp_path))
    with state_db(None) as conn:
        conn.execute(
            "INSERT INTO accounts "
            "(uid, region, device_id, device_fp, device_info, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "100000001",
                "cn",
                "real-device",
                "real-fp",
                "Google/Pixel 8/shiba:15/BUILD",
                "now",
                "now",
            ),
        )
    return MysProvider(
        HttpClient(timeout=1, cache_policy="off", transport=httpx.MockTransport(handler))
    )


def _bbs_daily(provider):
    return provider.daily_bbs_coin(
        uid="100000001",
        stoken="stuid=123;stoken=hyp-token;mid=hyp-mid",
        region="cn",
        credential_source="keyring",
        storage_backend="test",
    )


def _task_data(*incomplete):
    return {
        "can_get_points": 10 if incomplete else 0,
        "states": [
            {
                "mission_id": mission_id,
                "is_get_award": mission_id not in incomplete,
                "happened_times": 0,
            }
            for mission_id in (58, 59, 60, 61)
        ],
    }


def test_bbs_signing_accepts_already_signed_and_preserves_bound_identity(monkeypatch, tmp_path):
    requests = []
    monkeypatch.setattr(mys_auth.time, "time", lambda: 1000)
    monkeypatch.setattr(mys_auth.random, "randint", lambda _a, _b: 123456)

    def handler(request):
        requests.append(request)
        if request.url.path == BBS_TASKS_LIST_PATH:
            data = _task_data(58)
        elif request.url.path == BBS_LIST_PATH:
            data = {"list": [{"post": {"post_id": "1"}}]}
        elif request.url.path == BBS_SIGN_PATH:
            return httpx.Response(200, json={"retcode": 1008, "message": "already signed"})
        else:
            raise AssertionError(request.url)
        return httpx.Response(200, json={"retcode": 0, "data": data})

    result = _bbs_daily(_bbs_provider(monkeypatch, tmp_path, handler))
    assert result.warnings == []
    assert result.data["actions"][0]["count"] == 9
    signs = [r for r in requests if r.url.path == BBS_SIGN_PATH]
    assert [json.loads(r.content)["gids"] for r in signs] == [1, 2, 3, 4, 5, 6, 8, 9, 10]
    for request in requests:
        assert request.url.host == "bbs-api.miyoushe.com"
        assert request.headers["x-rpc-device_id"] == "real-device"
        assert request.headers["x-rpc-device_fp"] == "real-fp"
        assert request.headers["x-rpc-device_name"] == "Google Pixel 8"
        assert request.headers["x-rpc-sys_version"] == "15"
        assert request.headers["x-rpc-channel"] == "miyousheluodi"
        assert request.headers["x-rpc-csm_source"] == "discussion"
        assert request.headers["x-rpc-verify_key"] == "bll8iq97cem8"
    for request in signs:
        digest = hashlib.md5(
            f"salt={BBS_SIGN_SALT}&t=1000&r=123456&b={request.content.decode()}&q=".encode()
        ).hexdigest()
        assert request.headers["DS"] == f"1000,123456,{digest}"


@pytest.mark.parametrize(
    "path", [BBS_LIST_PATH, BBS_DETAIL_PATH, BBS_SHARE_PATH, BBS_LIKE_PATH, BBS_SIGN_PATH]
)
def test_bbs_actions_stop_on_expired_stoken(monkeypatch, tmp_path, path):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == path:
            return httpx.Response(200, json={"retcode": -100, "message": "expired"})
        if request.url.path == BBS_TASKS_LIST_PATH:
            data = _task_data(58, 59, 60, 61)
        else:
            data = {"list": [{"post": {"post_id": "1"}}, {"post": {"post_id": "2"}}]}
        return httpx.Response(200, json={"retcode": 0, "data": data})

    with pytest.raises(CliError) as exc:
        _bbs_daily(_bbs_provider(monkeypatch, tmp_path, handler))
    assert exc.value.code == "AUTH_EXPIRED"
    assert requests[-1].url.path == path
    assert sum(r.url.path == path for r in requests) == 1


@pytest.mark.parametrize("repair_succeeds", [True, False])
def test_bbs_retries_task_state_with_upgraded_stoken(monkeypatch, tmp_path, repair_succeeds):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == CREATE_AUTH_TICKET_PATH:
            data = {"ticket": "ticket"}
        elif request.url.path == LOGIN_BY_AUTH_TICKET_PATH:
            data = {"token": {"token": "bbs-token"}}
        elif request.url.path == BBS_TASKS_LIST_PATH:
            if not repair_succeeds or "hyp-token" in request.headers["Cookie"]:
                return httpx.Response(200, json={"retcode": -100})
            data = _task_data()
        else:
            raise AssertionError(request.url)
        return httpx.Response(200, json={"retcode": 0, "data": data})

    provider = _bbs_provider(monkeypatch, tmp_path, handler)
    if repair_succeeds:
        result = _bbs_daily(provider)
        assert result.data["refreshed_stoken"] == "stuid=123;stoken=bbs-token;mid=hyp-mid"
        assert result.data["actions"] == []
        assert result.data["available"] is True
        assert all(task["completed"] and task["remaining"] == 0 for task in result.data["tasks"])
        assert requests[-1].headers["Cookie"] == "stuid=123;stoken=bbs-token;mid=hyp-mid"
    else:
        with pytest.raises(CliError) as exc:
            _bbs_daily(provider)
        assert exc.value.code == "AUTH_EXPIRED"
    assert sum(r.url.path == CREATE_AUTH_TICKET_PATH for r in requests) == 1
    assert sum(r.url.path == LOGIN_BY_AUTH_TICKET_PATH for r in requests) == 1


def test_bbs_rejects_missing_task_data(monkeypatch, tmp_path):
    def handler(request):
        return httpx.Response(200, json={"retcode": 0, "data": None})

    with pytest.raises(CliError) as exc:
        _bbs_daily(_bbs_provider(monkeypatch, tmp_path, handler))
    assert exc.value.code == "UPSTREAM_INVALID_RESPONSE"


@pytest.mark.parametrize("source", ["keyring", "environment"])
def test_bbs_command_stores_upgrade_without_printing_secret(monkeypatch, tmp_path, source):
    monkeypatch.setenv("GSUID_HOME", str(tmp_path))
    original = "stuid=123;stoken=old;mid=mid"
    upgraded = "stuid=123;stoken=upgraded-secret;mid=mid"
    store = SecretStore()
    store.set_secret("stoken", "100000001", original)
    if source == "environment":
        monkeypatch.setenv("GSUID_STOKEN", original)

    class Provider:
        def daily_bbs_coin(self, **kwargs):
            assert kwargs["credential_source"] == source
            return CommandResult(data={"uid": "100000001", "refreshed_stoken": upgraded})

    monkeypatch.setattr("gsuid_cli.commands._shared.provider_for_region", lambda *_args: Provider())
    code, payload = run_json(["daily", "bbs-coin", "--uid", "100000001"])
    assert code == 0
    assert "refreshed_stoken" not in payload["data"]
    assert "upgraded-secret" not in json.dumps(payload)
    assert store.get_secret("stoken", "100000001") == (
        upgraded if source == "keyring" else original
    )


@pytest.mark.parametrize("share_fails", [False, True])
def test_bbs_partial_results_report_counts_and_failures(monkeypatch, tmp_path, share_fails):
    requests = []
    task_calls = 0

    def handler(request):
        nonlocal task_calls
        requests.append(request)
        path = request.url.path
        retcode, message = 0, "OK"
        data = {}
        if path == BBS_TASKS_LIST_PATH:
            task_calls += 1
            data = {
                "can_get_points": 1,
                "already_received_points": 23,
                "total_points": 400,
                "states": [
                    {"mission_id": 58, "is_get_award": task_calls == 2, "happened_times": 1},
                    {"mission_id": 59, "is_get_award": False, "happened_times": 5},
                    {"mission_id": 60, "is_get_award": False, "happened_times": 7},
                ],
            }
            if share_fails:
                data["states"].append(
                    {"mission_id": 61, "is_get_award": False, "happened_times": 0}
                )
        elif path == BBS_LIST_PATH:
            assert dict(request.url.params) == {
                "forum_id": "26",
                "is_good": "false",
                "is_hot": "false",
                "page_size": "20",
                "sort_type": "1",
            }
            data = {
                "list": [{"post": {"post_id": str(i), "subject": "subject"}} for i in (1, 2, 3)]
            }
        elif path == BBS_DETAIL_PATH:
            if request.url.params["post_id"] == "2":
                retcode, message = 1034, "verification"
        elif path == BBS_SHARE_PATH:
            assert dict(request.url.params) == {"entity_id": "1", "entity_type": "1"}
            retcode, message = (1034, "") if share_fails else (0, "")
        elif path == BBS_LIKE_PATH:
            body = json.loads(request.content)
            if body["post_id"] == "2" or (body["post_id"] == "3" and body["is_cancel"]):
                retcode, message = 1034, "verification"
        elif path == BBS_SIGN_PATH:
            if json.loads(request.content)["gids"] != 1:
                retcode, message = 1034, "verification"
        else:
            raise AssertionError(request.url)
        return httpx.Response(200, json={"retcode": retcode, "message": message, "data": data})

    result = _bbs_daily(_bbs_provider(monkeypatch, tmp_path, handler))
    actions = {action["task"]: action for action in result.data["actions"]}
    assert actions["read_posts"]["count"] == 1
    assert actions["like_posts"]["count"] == 2
    assert actions["like_posts"]["cancel_count"] == 1
    assert actions["bbs_sign"]["count"] == 1
    assert ("share_post" in actions) is not share_fails
    assert sum(r.url.path == BBS_DETAIL_PATH for r in requests) == 2
    assert sum(r.url.path == BBS_LIKE_PATH for r in requests) == 5
    assert result.data["points_received"] == 23
    assert result.data["points_available"] == 1
    assert result.data["total_points"] == 400
    assert result.data["available"] is True
    assert len(result.warnings) == 10 + share_fails
    assert result.warnings == result.data["failures"]
    assert "message=verification" in result.warnings[0]
    if share_fails:
        assert "message=UNKNOWN" in result.warnings[1]
    tasks = {task["key"]: task for task in result.data["tasks"]}
    assert tasks["bbs_sign"]["completed"] is True
    assert tasks["bbs_sign"]["remaining"] == 0
    assert tasks["read_posts"]["remaining"] == 2
    assert tasks["like_posts"]["remaining"] == 3
    assert tasks["share_post"]["remaining"] == 1
    assert tasks["share_post"]["happened_times"] == 0
    assert tasks["share_post"]["completed"] is False


def test_bbs_exhausted_read_and_like_tasks_do_not_repeat_actions(monkeypatch, tmp_path):
    def handler(request):
        if request.url.path == BBS_TASKS_LIST_PATH:
            data = _task_data(59, 60)
            for state in data["states"]:
                if state["mission_id"] in (59, 60):
                    state["happened_times"] = 12
        elif request.url.path == BBS_LIST_PATH:
            data = {"list": [{"post": {"post_id": str(i)}} for i in (1, 2)]}
        else:
            raise AssertionError(request.url)
        return httpx.Response(200, json={"retcode": 0, "data": data})

    result = _bbs_daily(_bbs_provider(monkeypatch, tmp_path, handler))
    assert [action["count"] for action in result.data["actions"]] == [0, 0]
    assert result.data["actions"][1]["cancel_count"] == 0
    for task in result.data["tasks"]:
        assert task["remaining"] == 0
