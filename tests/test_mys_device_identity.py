from __future__ import annotations

import hashlib
import json

import httpx
import pytest

from gsuid_cli.core.http import HttpClient
from gsuid_cli.core.state import state_db
from gsuid_cli.providers.mys import MysProvider
from gsuid_cli.providers.mys.constants import APP_VERSION
from gsuid_cli.providers.mys.device import LEGACY_SHARED_FAKE_FP, _device_fp_body


def test_generated_fingerprint_uses_independent_device_identity() -> None:
    fields = [
        json.loads(_device_fp_body(device_id, "seed", "1000")["ext_fields"])
        for device_id in ("device-a", "device-b", "device-a")
    ]
    assert fields[0]["oaid"] == fields[2]["oaid"]
    assert fields[0]["oaid"] != fields[1]["oaid"]
    assert fields[0]["oaid"] == hashlib.md5(b"oaid:device-a").hexdigest()[:16]
    for field in fields:
        assert field["isRoot"] == 0
        assert field["debugStatus"] == 0
        assert field["deviceName"] == field["model"] == "PHK110"
        assert field["packageVersion"] == APP_VERSION
        assert field["osVersion"] == "14"
        assert field["sdkVersion"] == "34"
        assert ":14/" in field["deviceInfo"]


def test_supplied_fingerprint_identity_is_preserved() -> None:
    fields = json.loads(
        _device_fp_body(
            "device-a",
            "seed",
            "1000",
            oaid="real-oaid",
            model_name="Pixel 8",
            device_info="Google/Pixel 8/shiba:15/BUILD",
        )["ext_fields"]
    )
    assert fields["oaid"] == "real-oaid"
    assert fields["deviceName"] == "Pixel 8"
    assert fields["osVersion"] == "15"
    assert fields["sdkVersion"] == "35"


@pytest.mark.parametrize("device_info", [None, "Google/Pixel 8/shiba:15/BUILD"])
def test_legacy_fingerprint_refresh_preserves_device_id(monkeypatch, tmp_path, device_info) -> None:
    monkeypatch.setenv("GSUID_HOME", str(tmp_path))
    with state_db(None) as conn:
        conn.execute(
            "INSERT INTO accounts "
            "(uid, region, device_id, device_fp, device_info, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "100000001",
                "cn",
                "existing-device",
                LEGACY_SHARED_FAKE_FP,
                device_info,
                "now",
                "now",
            ),
        )
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"retcode": 0, "data": {"device_fp": "unique-fp"}})

    provider = MysProvider(
        HttpClient(timeout=1, cache_policy="off", transport=httpx.MockTransport(handler))
    )
    headers = provider._device_headers("100000001")
    assert headers["x-rpc-device_id"] == "existing-device"
    assert provider._device_headers("100000001") == headers
    if device_info:
        assert headers["x-rpc-device_fp"] == LEGACY_SHARED_FAKE_FP
        assert requests == []
    else:
        assert headers["x-rpc-device_fp"] == "unique-fp"
        assert len(requests) == 1
        assert json.loads(requests[0].content)["bbs_device_id"] == "existing-device"
