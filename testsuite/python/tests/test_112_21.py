############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test slurmrestd slurm.conf and slurmdbd.conf requests."""

import json

import pytest
import requests
import yaml

import atf

pytestmark = pytest.mark.slow

req_node_count = 10

# The data_parser versions to test, all loaded by the same slurmrestd
data_parsers = atf.get_supported_data_parsers()


@pytest.fixture(scope="module", autouse=True)
def setup():
    openapi_plugins = "slurmctld,slurmdbd"
    if atf.get_version("sbin/slurmrestd") >= (25, 11):
        # openapi/util was added in 25.11
        openapi_plugins += ",util"
    atf.require_slurmrestd(openapi_plugins, data_parsers)

    atf.require_accounting(modify=True)
    atf.require_nodes(req_node_count)
    atf.require_config_parameter("AllowNoDefAcct", "Yes", source="slurmdbd")
    atf.require_config_parameter("TrackWCKey", "Yes", source="slurmdbd")
    atf.require_config_parameter("TrackWCKey", "Yes")
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt")
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt", source="slurmdbd")
    atf.require_slurm_running()

    # Setup OpenAPI client with OpenAPI-Generator once Slurm(restd) is running
    atf.require_openapi_generator("7.3.0")


@pytest.fixture(scope="function")
def slurm(data_parser):
    yield data_parser.slurm


@pytest.fixture(scope="function")
def slurmdb(data_parser):
    yield data_parser.slurmdb


# Fields that legitimately differ between two independent dumps of the same
# config: runtime counters and the build/boot/update timestamps. The CLI and
# REST calls each sample a separate RPC, so these can disagree without a bug.
conf_volatile_fields = {
    "BOOT_TIME",
    "NEXT_JOB_ID",
    "next_job_id",
    "LastUpdate",
    "controllers",
}


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmrestd_slurm_conf(data_parser, slurm):
    """GET /slurm/<data_parser>/conf returns a well-formed slurm.conf payload."""
    resp = slurm.get_conf()
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert not resp.warnings, f"unexpected warnings: {resp.warnings}"
    assert resp.slurm_conf, "empty slurm_conf payload"
    assert resp.slurm_conf.cluster_name == atf.get_config_parameter(
        "ClusterName"
    ), "slurm_conf ClusterName does not match the running config"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmrestd_slurm_conf_update_time_no_change(data_parser, slurm):
    """A future update_time yields a no-change response with an empty body."""
    resp = slurm.get_conf(update_time="4102444800")
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert resp.warnings, "expected a no-change warning"
    assert not resp.slurm_conf, "expected empty body on no-change"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmrestd_slurm_conf_update_time_past(data_parser, slurm):
    """A past update_time still returns the full slurm.conf payload."""
    resp = slurm.get_conf(update_time="1")
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert resp.slurm_conf, "expected a full payload for a past update_time"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmrestd_slurm_conf_rejects_non_get(data_parser):
    """Only GET is registered for /slurm/<data_parser>/conf."""
    r = requests.post(
        f"{atf.properties['slurmrestd_url']}/slurm/{data_parser.name}/conf",
        headers=atf.properties["slurmrestd-headers"],
        timeout=30,
    )
    # A non-GET on a GET-only path is not served: slurmrestd's router returns
    # 404 (ESLURM_REST_UNKNOWN_URL) today. Accept 405 too so a future change to
    # the more correct status doesn't break this.
    assert r.status_code in (
        404,
        405,
    ), f"expected 404/405, got {r.status_code}: {r.text[:200]}"


@pytest.mark.min_data_parser(
    45, reason="Dumping the configuration as data was added in v0.0.45"
)
def test_scontrol_show_config_json(data_parser):
    """`scontrol show config --json=<data_parser>` emits a well-formed slurm_conf."""
    blob = json.loads(
        atf.run_command_output(
            f"scontrol show config --json={data_parser.name}", fatal=True
        )
    )
    assert blob["errors"] == [], f"unexpected errors: {blob['errors']}"
    assert blob["slurm_conf"], "empty slurm_conf payload"


@pytest.mark.min_data_parser(
    45, reason="Dumping the configuration as data was added in v0.0.45"
)
def test_scontrol_show_config_yaml(data_parser):
    """`scontrol show config --yaml=<data_parser>` produces the same shape as --json."""
    blob = yaml.safe_load(
        atf.run_command_output(
            f"scontrol show config --yaml={data_parser.name}", fatal=True
        )
    )
    assert blob["errors"] == [], f"unexpected errors: {blob['errors']}"
    assert blob["slurm_conf"], "empty slurm_conf payload"


@pytest.mark.skipif(
    atf.get_version("bin/scontrol") < (26, 5),
    reason="Ticket 24164: scontrol show config --json was added in 26.05",
)
def test_scontrol_show_config_json_list(data_parser):
    """`scontrol show config --json=list` lists the data_parser plugins."""
    out = atf.run_command_output("scontrol show config --json=list", fatal=True)
    assert data_parser.name in out, f"{data_parser.name} not listed in: {out}"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurm_conf_cli_matches_slurmrestd(data_parser):
    """scontrol --json=<data_parser> and /slurm/<data_parser>/conf yield equivalent payloads."""
    cli = json.loads(
        atf.run_command_output(
            f"scontrol show config --json={data_parser.name}", fatal=True
        )
    )["slurm_conf"]
    rest = atf.request_slurmrestd(f"slurm/{data_parser.name}/conf").json()["slurm_conf"]
    assert cli.get("ClusterName"), "slurm_conf payload missing ClusterName"
    cli = {k: v for k, v in cli.items() if k not in conf_volatile_fields}
    rest = {k: v for k, v in rest.items() if k not in conf_volatile_fields}
    assert cli == rest, "scontrol and slurmrestd slurm_conf payloads differ"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmrestd_slurmdbd_conf(data_parser, slurmdb):
    """GET /slurmdb/<data_parser>/conf returns a well-formed slurmdbd.conf payload."""
    resp = slurmdb.get_conf()
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert not resp.warnings, f"unexpected warnings: {resp.warnings}"
    assert resp.slurmdbd_conf, "empty slurmdbd_conf payload"
    assert resp.slurmdbd_conf.dbd_host, "slurmdbd_conf missing DbdHost"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmrestd_slurmdbd_conf_rejects_non_get(data_parser):
    """Only GET is registered for /slurmdb/<data_parser>/conf."""
    r = requests.post(
        f"{atf.properties['slurmrestd_url']}/slurmdb/{data_parser.name}/conf",
        headers=atf.properties["slurmrestd-headers"],
        timeout=30,
    )
    # See test_slurmrestd_slurm_conf_rejects_non_get: a non-GET on a
    # GET-only path is not served (404 today, 405 acceptable).
    assert r.status_code in (
        404,
        405,
    ), f"expected 404/405, got {r.status_code}: {r.text[:200]}"


@pytest.mark.min_data_parser(
    45, reason="Dumping the configuration as data was added in v0.0.45"
)
def test_sacctmgr_show_config_json(data_parser):
    """`sacctmgr show config --json=<data_parser>` emits a well-formed slurmdbd_conf."""
    blob = json.loads(
        atf.run_command_output(
            f"sacctmgr show config --json={data_parser.name}", fatal=True
        )
    )
    assert blob["errors"] == [], f"unexpected errors: {blob['errors']}"
    assert blob["slurmdbd_conf"], "empty slurmdbd_conf payload"


@pytest.mark.min_data_parser(
    45, reason="Dumping the configuration as data was added in v0.0.45"
)
def test_sacctmgr_show_config_yaml(data_parser):
    """`sacctmgr show config --yaml=<data_parser>` produces the same shape as --json."""
    blob = yaml.safe_load(
        atf.run_command_output(
            f"sacctmgr show config --yaml={data_parser.name}", fatal=True
        )
    )
    assert blob["errors"] == [], f"unexpected errors: {blob['errors']}"
    assert blob["slurmdbd_conf"], "empty slurmdbd_conf payload"


@pytest.mark.skipif(
    atf.get_version("bin/sacctmgr") < (26, 5),
    reason="Ticket 24164: sacctmgr show config --json was added in 26.05",
)
def test_sacctmgr_show_config_json_list(data_parser):
    """`sacctmgr show config --json=list` lists the data_parser plugins."""
    out = atf.run_command_output("sacctmgr show config --json=list", fatal=True)
    assert data_parser.name in out, f"{data_parser.name} not listed in: {out}"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmdbd_conf_cli_matches_slurmrestd(data_parser):
    """sacctmgr --json=<data_parser> and /slurmdb/<data_parser>/conf yield equivalent payloads."""
    cli = json.loads(
        atf.run_command_output(
            f"sacctmgr show config --json={data_parser.name}", fatal=True
        )
    )["slurmdbd_conf"]
    rest = atf.request_slurmrestd(f"slurmdb/{data_parser.name}/conf").json()[
        "slurmdbd_conf"
    ]
    assert cli.get("DbdHost"), "slurmdbd_conf payload missing DbdHost"
    cli = {k: v for k, v in cli.items() if k not in conf_volatile_fields}
    rest = {k: v for k, v in rest.items() if k not in conf_volatile_fields}
    assert cli == rest, "sacctmgr and slurmrestd slurmdbd_conf payloads differ"
