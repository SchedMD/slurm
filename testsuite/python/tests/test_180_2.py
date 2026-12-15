############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test slurmdbd HTTP probes, endpoint index, and verbose readiness."""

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


@pytest.mark.parametrize(
    "path, expected",
    [("/readyz", "READY"), ("/livez", "LIVE"), ("/healthz", "HEALTHY")],
)
def test_probe_content(url, path, expected):
    response = requests.get(f"{url}{path}", timeout=TIMEOUT)
    assert response.status_code == 200, response.text
    assert (
        response.text == expected
    ), f"Expected {expected!r} from {path}, got {response.text!r}"


def test_root_lists_endpoints(url):
    response = requests.get(f"{url}/", timeout=TIMEOUT)
    assert response.status_code == 200, response.text
    for path in (
        "/readyz",
        "/livez",
        "/healthz",
        "/{data_parser}/conf",
        "/{data_parser}/diag",
    ):
        assert path in response.text, f"Missing {path} from endpoint index"


def test_verbose_readyz_requires_authentication(url):
    response = requests.get(f"{url}/readyz?verbose", timeout=TIMEOUT)
    assert response.status_code == 401, response.text


def test_verbose_readyz_for_slurm_user(url, headers):
    response = requests.get(
        f"{url}/readyz?verbose",
        headers=headers[atf.properties["slurm-user"]],
        timeout=TIMEOUT,
    )
    assert response.status_code == 200, response.text
    assert response.text, "Verbose readiness returned an empty body"
    assert response.text != "READY", "Verbose readiness returned the normal body"


@pytest.mark.skipif(
    PRIVILEGED_TEST_USER,
    reason="Ticket 25218: requires a non-root, non-SlurmUser test user",
)
def test_verbose_readyz_rejects_regular_user(url, headers):
    response = requests.get(
        f"{url}/readyz?verbose",
        headers=headers[atf.properties["test-user"]],
        timeout=TIMEOUT,
    )
    assert response.status_code == 403, response.text
