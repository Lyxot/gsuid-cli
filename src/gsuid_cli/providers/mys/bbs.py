from __future__ import annotations

from gsuid_cli.core.errors import CliError
from gsuid_cli.core.http import ProviderResponse, raise_for_retcode
from gsuid_cli.core.models import CommandResult
from gsuid_cli.core.region import ensure_supported_region
from gsuid_cli.core.state import state_db
from gsuid_cli.providers.mys.auth import _bbs_sign_ds, _headers, _web_ds
from gsuid_cli.providers.mys.constants import (
    BBS_DETAIL_PATH,
    BBS_LIKE_PATH,
    BBS_LIST_PATH,
    BBS_SHARE_PATH,
    BBS_SIGN_PATH,
    BBS_TASKS_LIST_PATH,
    NEW_BBS_BASE_CN,
    PROVIDER,
)
from gsuid_cli.providers.mys.device import _device_info_parts
from gsuid_cli.providers.mys.normalizers import _payload_data
from gsuid_cli.text import t as _t

BBS_GAMES = [
    {"id": "1", "forum_id": "1", "name": _t("gsuid.providers.mys.bbs.19_41.27206b52")},
    {"id": "2", "forum_id": "26", "name": _t("gsuid.providers.mys.bbs.20_42.df8fb420")},
    {"id": "3", "forum_id": "30", "name": _t("gsuid.providers.mys.bbs.21_42.1a196e74")},
    {"id": "4", "forum_id": "37", "name": _t("gsuid.providers.mys.bbs.22_42.1708175c")},
    {"id": "5", "forum_id": "34", "name": _t("gsuid.providers.mys.bbs.23_42.e5380868")},
    {"id": "6", "forum_id": "52", "name": _t("gsuid.providers.mys.bbs.24_42.023e444c")},
    {"id": "8", "forum_id": "57", "name": _t("gsuid.providers.mys.bbs.25_42.c2ef8d3f")},
    {"id": "9", "forum_id": "948", "name": _t("gsuid.providers.mys.bbs.26_43.59ff6a92")},
    {"id": "10", "forum_id": "950", "name": _t("gsuid.providers.mys.bbs.27_44.51148762")},
]

MISSION_LABELS = {
    "bbs_sign": _t("gsuid.providers.mys.bbs.31_16.7cc3219a"),
    "read_posts": _t("gsuid.providers.mys.bbs.32_18.2fd33e01"),
    "like_posts": _t("gsuid.providers.mys.bbs.33_18.037fc53a"),
    "share_post": _t("gsuid.providers.mys.bbs.34_18.d849a608"),
}
MISSION_IDS = {
    58: "bbs_sign",
    59: "read_posts",
    60: "like_posts",
    61: "share_post",
}
MISSION_DEFAULT_REMAINING = {
    "read_posts": 7,
    "like_posts": 10,
}


class MysBbsMixin:
    def daily_bbs_coin(
        self,
        *,
        uid: str,
        stoken: str,
        region: str,
        credential_source: str,
        storage_backend: str | None,
    ) -> CommandResult:
        ensure_supported_region(region)
        with state_db(self.http.output_dir) as conn:
            row = conn.execute("SELECT device_info FROM accounts WHERE uid = ?", (uid,)).fetchone()
        device_info = str(row["device_info"] or "") if row else ""
        device_headers = self._device_headers(uid)
        headers = _bbs_headers(stoken, device_headers=device_headers, device_info=device_info)
        refreshed_stoken = None
        try:
            initial = self._bbs_task_state(headers=headers, region=region)
        except CliError as exc:
            if exc.code != "AUTH_EXPIRED":
                raise
            refreshed_stoken = self._upgrade_bbs_stoken(
                stoken_cookie=stoken,
                region=region,
                device_id=device_headers["x-rpc-device_id"],
                device_fp=device_headers["x-rpc-device_fp"],
                device_info=device_info,
            )
            if not refreshed_stoken:
                raise
            headers["Cookie"] = refreshed_stoken
            initial = self._bbs_task_state(headers=headers, region=region)
        task_state = _task_state(initial.payload)
        failures: list[str] = []
        actions: list[dict[str, object]] = []
        posts: list[dict[str, str]] = []

        if not _all_tasks_done(task_state):
            posts = self._bbs_posts(headers=headers, region=region, failures=failures)
        if not task_state["read_posts"]["completed"]:
            self._read_posts(
                headers=headers,
                region=region,
                posts=posts,
                count=int(task_state["read_posts"]["remaining"]),
                actions=actions,
                failures=failures,
            )
        if not task_state["share_post"]["completed"]:
            self._share_post(
                headers=headers,
                region=region,
                posts=posts,
                actions=actions,
                failures=failures,
            )
        if not task_state["like_posts"]["completed"]:
            self._like_posts(
                headers=headers,
                region=region,
                posts=posts,
                count=int(task_state["like_posts"]["remaining"]),
                actions=actions,
                failures=failures,
            )
        if not task_state["bbs_sign"]["completed"]:
            self._sign_games(
                headers=headers,
                region=region,
                actions=actions,
                failures=failures,
            )

        final = self._bbs_task_state(headers=headers, region=region)
        final_state = _task_state(final.payload)
        return CommandResult(
            data={
                "uid": uid,
                "refreshed_stoken": refreshed_stoken,
                "credential_source": credential_source,
                "storage_backend": storage_backend,
                "available": True,
                "tasks": _task_rows(final_state),
                "actions": actions,
                "points_received": _data_number(final.payload, "already_received_points"),
                "points_available": _data_number(final.payload, "can_get_points"),
                "total_points": _data_number(final.payload, "total_points"),
                "failures": failures,
                "source": "mihoyo-bbs",
            },
            source=final.source,
            warnings=failures,
        )

    def _bbs_request(
        self,
        method: str,
        path: str,
        *,
        region: str,
        headers: dict[str, str],
        params: dict[str, object] | None = None,
        body: dict[str, object] | None = None,
    ) -> ProviderResponse:
        response = self.http.request_json(
            method,
            f"{NEW_BBS_BASE_CN}{path}",
            provider=PROVIDER,
            region=region,
            category="daily.bbs-coin",
            params=params,
            json_body=body,
            headers={**headers, "DS": _bbs_sign_ds(body) if path == BBS_SIGN_PATH else _web_ds()},
        )
        if response.payload.get("retcode") in (-100, "-100"):
            raise_for_retcode(
                response.payload,
                provider=PROVIDER,
                region=region,
                category="daily.bbs-coin",
                source=response.source,
                debug=self.http.debug,
            )
        return response

    def _bbs_task_state(self, *, headers: dict[str, str], region: str) -> ProviderResponse:
        response = self._bbs_request(
            "GET",
            BBS_TASKS_LIST_PATH,
            region=region,
            headers=headers,
        )
        raise_for_retcode(
            response.payload,
            provider=PROVIDER,
            region=region,
            category="daily.bbs-coin",
            source=response.source,
            debug=self.http.debug,
        )
        _payload_data(response.payload, "daily.bbs-coin", response.source)
        return response

    def _bbs_posts(
        self,
        *,
        headers: dict[str, str],
        region: str,
        failures: list[str],
    ) -> list[dict[str, str]]:
        response = self._bbs_request(
            "GET",
            BBS_LIST_PATH,
            region=region,
            params={
                "forum_id": "26",
                "is_good": "false",
                "is_hot": "false",
                "page_size": 20,
                "sort_type": 1,
            },
            headers=headers,
        )
        if not _ok(response.payload):
            failures.append(
                _failure(_t("gsuid.providers.mys.bbs.163_37.3d8de5bd"), response.payload)
            )
            return []
        data = _data(response.payload)
        raw_posts = data.get("list")
        posts: list[dict[str, str]] = []
        if isinstance(raw_posts, list):
            for item in raw_posts:
                if not isinstance(item, dict):
                    continue
                post = item.get("post")
                if not isinstance(post, dict):
                    continue
                post_id = str(post.get("post_id") or "")
                if post_id:
                    posts.append({"id": post_id, "subject": str(post.get("subject") or "")})
        if not posts:
            failures.append(_t("gsuid.providers.mys.bbs.179_28.b4c1cd4f"))
        return posts[:10]

    def _read_posts(
        self,
        *,
        headers: dict[str, str],
        region: str,
        posts: list[dict[str, str]],
        count: int,
        actions: list[dict[str, object]],
        failures: list[str],
    ) -> None:
        ok = 0
        for post in posts[: max(count, 0)]:
            response = self._bbs_request(
                "GET",
                BBS_DETAIL_PATH,
                region=region,
                params={"post_id": post["id"]},
                headers=headers,
            )
            if _ok(response.payload):
                ok += 1
            else:
                failures.append(
                    _failure(
                        _t("gsuid.providers.mys.bbs.206_41.566c42fe"), response.payload, post["id"]
                    )
                )
        actions.append({"task": "read_posts", "label": MISSION_LABELS["read_posts"], "count": ok})

    def _share_post(
        self,
        *,
        headers: dict[str, str],
        region: str,
        posts: list[dict[str, str]],
        actions: list[dict[str, object]],
        failures: list[str],
    ) -> None:
        if not posts:
            failures.append(_t("gsuid.providers.mys.bbs.219_28.68036480"))
            return
        post = posts[0]
        response = self._bbs_request(
            "GET",
            BBS_SHARE_PATH,
            region=region,
            params={"entity_id": post["id"], "entity_type": 1},
            headers=headers,
        )
        if _ok(response.payload):
            actions.append({"task": "share_post", "label": MISSION_LABELS["share_post"]})
        else:
            failures.append(
                _failure(
                    _t("gsuid.providers.mys.bbs.234_37.d9c1d3bf"), response.payload, post["id"]
                )
            )

    def _like_posts(
        self,
        *,
        headers: dict[str, str],
        region: str,
        posts: list[dict[str, str]],
        count: int,
        actions: list[dict[str, object]],
        failures: list[str],
    ) -> None:
        ok = 0
        canceled = 0
        for post in posts[: max(count, 0)]:
            body = {"post_id": post["id"], "is_cancel": False}
            response = self._bbs_request(
                "POST",
                BBS_LIKE_PATH,
                region=region,
                headers=headers,
                body=body,
            )
            if _ok(response.payload):
                ok += 1
            else:
                failures.append(
                    _failure(
                        _t("gsuid.providers.mys.bbs.262_41.6b964fa5"), response.payload, post["id"]
                    )
                )
                continue
            cancel_body = {"post_id": post["id"], "is_cancel": True}
            cancel = self._bbs_request(
                "POST",
                BBS_LIKE_PATH,
                region=region,
                headers=headers,
                body=cancel_body,
            )
            if _ok(cancel.payload):
                canceled += 1
        actions.append(
            {
                "task": "like_posts",
                "label": MISSION_LABELS["like_posts"],
                "count": ok,
                "cancel_count": canceled,
            }
        )

    def _sign_games(
        self,
        *,
        headers: dict[str, str],
        region: str,
        actions: list[dict[str, object]],
        failures: list[str],
    ) -> None:
        signed: list[str] = []
        for game in BBS_GAMES:
            body = {"gids": int(game["id"])}
            response = self._bbs_request(
                "POST",
                BBS_SIGN_PATH,
                region=region,
                headers=headers,
                body=body,
            )
            if _ok(response.payload) or response.payload.get("retcode") in (1008, "1008"):
                signed.append(game["name"])
            else:
                failures.append(
                    _failure(
                        _t("gsuid.providers.mys.bbs.308_41.e76c1c22", game["name"]),
                        response.payload,
                    )
                )
        actions.append(
            {
                "task": "bbs_sign",
                "label": MISSION_LABELS["bbs_sign"],
                "games": signed,
                "count": len(signed),
            }
        )


def _bbs_headers(
    stoken: str, *, device_headers: dict[str, str], device_info: str
) -> dict[str, str]:
    brand, model, sys_version = _device_info_parts(device_info)
    return {
        **_headers(stoken),
        **device_headers,
        "User-Agent": "okhttp/4.9.3",
        "x-rpc-client_type": "2",
        "x-rpc-sys_version": sys_version,
        "x-rpc-channel": "miyousheluodi",
        "x-rpc-device_name": f"{brand} {model}",
        "x-rpc-device_model": model,
        "x-rpc-h265_supported": "1",
        "x-rpc-verify_key": "bll8iq97cem8",
        "x-rpc-csm_source": "discussion",
        "Content-Type": "application/json; charset=UTF-8",
        "Referer": "https://app.mihoyo.com",
    }


def _task_state(payload: dict[str, object]) -> dict[str, dict[str, object]]:
    data = _data(payload)
    tasks = {
        key: {
            "key": key,
            "label": label,
            "completed": False,
            "happened_times": 0,
            "remaining": MISSION_DEFAULT_REMAINING.get(key, 1),
        }
        for key, label in MISSION_LABELS.items()
    }
    if _number(data.get("can_get_points")) == 0:
        for task in tasks.values():
            task["completed"] = True
            task["remaining"] = 0
        return tasks
    states = data.get("states")
    if not isinstance(states, list):
        return tasks
    for state in states:
        if not isinstance(state, dict):
            continue
        key = MISSION_IDS.get(int(_number(state.get("mission_id"))))
        if key is None:
            continue
        task = tasks[key]
        happened = int(_number(state.get("happened_times")))
        completed = bool(state.get("is_get_award"))
        task["completed"] = completed
        task["happened_times"] = happened
        default_remaining = int(MISSION_DEFAULT_REMAINING.get(key, 1))
        task["remaining"] = 0 if completed else max(default_remaining - happened, 0)
    return tasks


def _task_rows(state: dict[str, dict[str, object]]) -> list[dict[str, object]]:
    return [state[key] for key in ("bbs_sign", "read_posts", "like_posts", "share_post")]


def _all_tasks_done(state: dict[str, dict[str, object]]) -> bool:
    return all(bool(task.get("completed")) for task in state.values())


def _data(payload: dict[str, object]) -> dict[str, object]:
    data = payload.get("data")
    return data if isinstance(data, dict) else {}


def _data_number(payload: dict[str, object], key: str) -> int:
    return int(_number(_data(payload).get(key)))


def _ok(payload: dict[str, object]) -> bool:
    return payload.get("retcode") in (0, "0") and str(payload.get("message") or "OK") != ""


def _failure(action: str, payload: dict[str, object], target: str | None = None) -> str:
    target_text = f": {target}" if target else ""
    retcode = payload.get("retcode")
    message = payload.get("message") or "UNKNOWN"
    return f"{action}{target_text} (retcode={retcode}, message={message})"


def _number(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
