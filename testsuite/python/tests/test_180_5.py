############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test slurmdbd /{data_parser}/conf and /{data_parser}/diag replies."""

import json
import socket
from http.client import HTTPResponse

import pytest
import requests

import atf

TIMEOUT = 30
PRIVILEGED_TEST_USER = (
    atf.properties["test-user-uid"] == 0
    or atf.properties["test-user"] == atf.properties["slurm-user"]
)


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_version(
        (26, 11),
        "sbin/slurmdbd",
        reason="Ticket 25218: slurmdbd HTTP endpoints require 26.11+",
    )
    atf.require_accounting()
    atf.require_config_parameter_excludes(
        "CommunicationParameters", "disable_http", source="slurmdbd"
    )
    for source in ("slurm", "slurmdbd"):
        atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt", source=source)
    atf.require_config_parameter(
        "HttpAuthParameters",
        f"jwt_key={atf.properties['slurm-config-dir']}/jwt_hs256.key",
        source="slurmdbd",
    )
    atf.require_slurm_running()
    atf.run_command(
        "sacctmgr -nP show cluster", user=atf.properties["slurm-user"], fatal=True
    )


@pytest.fixture(scope="module")
def config():
    return {key.lower(): value for key, value in atf.get_config(source="dbd").items()}


@pytest.fixture(scope="module")
def target(config):
    return (
        config.get("dbdaddr") or config.get("dbdhost", "localhost"),
        int(config.get("dbdport", 6819)),
    )


@pytest.fixture(scope="module")
def url(target):
    host, port = target
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}"


@pytest.fixture(scope="module")
def headers():
    result = {}
    for user in {atf.properties["slurm-user"], atf.properties["test-user"]}:
        token = atf.get_jwt_token(
            token_user=user,
            user=atf.properties["slurm-user"],
            fatal=True,
            quiet=True,
        )
        result[user] = {
            "X-SLURM-USER-NAME": user,
            "X-SLURM-USER-TOKEN": token,
            "Accept": "application/json",
        }
    return result


@pytest.fixture(scope="module")
def mixed_releases():
    """Returns whether slurmdbd and slurmrestd are of different releases."""
    return (
        atf.get_version("sbin/slurmdbd")[:2] != atf.get_version("sbin/slurmrestd")[:2]
    )


@pytest.fixture
def dbd_data_parser(data_parser, url, headers, mixed_releases):
    """Returns the data_parser fixture, if slurmdbd serves it.

    The data_parsers to test are the ones of slurmrestd. A slurmdbd of
    another release, as in a mixed version setup, supports other ones, so
    skip the ones it doesn't serve.
    """
    if mixed_releases:
        response = requests.get(
            f"{url}/{data_parser.name}/diag",
            headers=headers[atf.properties["slurm-user"]],
            timeout=TIMEOUT,
        )
        if response.status_code == 404:
            pytest.skip(f"slurmdbd doesn't serve {data_parser.name}")
    return data_parser


def assert_rejects_credentials(url, path, bad_token):
    credentials = {}
    if bad_token:
        credentials = {"Authorization": "Bearer invalid-token"}
    response = requests.get(f"{url}{path}", headers=credentials, timeout=TIMEOUT)
    assert response.status_code == 401, response.text


def test_conf_rejects_old_data_parser(url, headers, data_parser):
    if data_parser.number >= 45:
        pytest.skip("Ticket 25218: /conf is served by v0.0.45 and later")
    response = requests.get(
        f"{url}/{data_parser.name}/conf",
        headers=headers[atf.properties["slurm-user"]],
        timeout=TIMEOUT,
    )
    assert response.status_code == 404, response.text


@pytest.mark.min_data_parser(45, reason="Ticket 25218: /conf was added in v0.0.45")
@pytest.mark.parametrize("bad_token", [False, True], ids=["anonymous", "invalid-token"])
def test_conf_rejects_credentials(url, dbd_data_parser, bad_token):
    assert_rejects_credentials(url, f"/{dbd_data_parser.name}/conf", bad_token)


@pytest.mark.parametrize("bad_token", [False, True], ids=["anonymous", "invalid-token"])
def test_diag_rejects_credentials(url, dbd_data_parser, bad_token):
    assert_rejects_credentials(url, f"/{dbd_data_parser.name}/diag", bad_token)


def get_twice_on_one_connection(target, headers, path):
    """Like slurmctld metrics tests, require two replies on the same socket.

    Returns the JSON body of each reply.
    """
    credentials = headers[atf.properties["slurm-user"]]
    replies = []
    with socket.create_connection(target, timeout=TIMEOUT) as sock:
        for close in (False, True):
            fields = [f"GET {path} HTTP/1.1", "Host: localhost"]
            fields.extend(f"{key}: {value}" for key, value in credentials.items())
            if close:
                fields.append("Connection: close")
            sock.sendall(("\r\n".join(fields) + "\r\n\r\n").encode())
            with HTTPResponse(sock) as response:
                response.begin()
                assert response.status == 200, f"{path}: HTTP {response.status}"
                assert (
                    response.will_close == close
                ), f"{path}: unexpected close={response.will_close}"
                data = json.loads(response.read())
            assert not data.get("errors"), data
            replies.append(data)
        assert sock.recv(1) == b"", "slurmdbd ignored Connection: close"
    return replies


@pytest.mark.min_data_parser(45, reason="Ticket 25218: /conf was added in v0.0.45")
def test_conf_reuses_connection(target, headers, dbd_data_parser):
    for data in get_twice_on_one_connection(
        target, headers, f"/{dbd_data_parser.name}/conf"
    ):
        assert (
            data["slurmdbd_conf"]["DbdPort"] == target[1]
        ), f"Wrong listening port in configuration: {data}"


def test_diag_reuses_connection(target, headers, dbd_data_parser):
    for data in get_twice_on_one_connection(
        target, headers, f"/{dbd_data_parser.name}/diag"
    ):
        assert (
            data["statistics"]["time_start"] > 0
        ), "Statistics collection start time missing"
        assert data["statistics"]["RPCs"], "No RPC counters returned"
        assert data["statistics"]["users"], "No user counters returned"


@pytest.mark.min_data_parser(
    46, reason="Ticket 25218: HttpAuthParameters was added to /conf in v0.0.46"
)
def test_conf_http_auth_parameters(url, headers, dbd_data_parser):
    response = requests.get(
        f"{url}/{dbd_data_parser.name}/conf",
        headers=headers[atf.properties["slurm-user"]],
        timeout=TIMEOUT,
    )
    assert response.status_code == 200, response.text
    assert response.json()["slurmdbd_conf"][
        "HttpAuthParameters"
    ], "Configured HTTP auth parameters missing from /conf"


def test_diag_averages(url, headers, dbd_data_parser):
    response = requests.get(
        f"{url}/{dbd_data_parser.name}/diag",
        headers=headers[atf.properties["slurm-user"]],
        timeout=TIMEOUT,
    )
    assert response.status_code == 200, response.text
    stats = response.json()["statistics"]
    records = stats["RPCs"] + stats["users"]
    assert records, "No RPC or user statistics to validate"
    expected = []
    for record in records:
        count = record["count"]
        average = record["time"]["total"] // count if count else 0
        assert record["time"]["average"] == average, record
        expected.append(average)
    assert any(expected), "No nonzero RPC average was exercised"


@pytest.mark.min_data_parser(45, reason="Ticket 25218: /conf was added in v0.0.45")
@pytest.mark.skipif(
    PRIVILEGED_TEST_USER,
    reason="Ticket 25218: requires a non-root, non-SlurmUser test user",
)
def test_conf_authenticated_user_access(url, headers, dbd_data_parser):
    user = atf.properties["test-user"]
    response = requests.get(
        f"{url}/{dbd_data_parser.name}/conf", headers=headers[user], timeout=TIMEOUT
    )
    assert response.status_code == 200, response.text


@pytest.mark.skipif(
    PRIVILEGED_TEST_USER,
    reason="Ticket 25218: requires a non-root, non-SlurmUser test user",
)
def test_diag_authenticated_user_access(url, headers, dbd_data_parser):
    user = atf.properties["test-user"]
    level = (
        atf.run_command_output(
            f"sacctmgr -nP show user {user} format=AdminLevel",
            user=atf.properties["slurm-user"],
            fatal=True,
        )
        .strip()
        .lower()
    )
    expected_status = 200 if "admin" in level else 403
    response = requests.get(
        f"{url}/{dbd_data_parser.name}/diag", headers=headers[user], timeout=TIMEOUT
    )
    assert response.status_code == expected_status, response.text
