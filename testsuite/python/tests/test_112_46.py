############################################################################
# Copyright (C) SchedMD LLC.
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
import json
import random

import pytest
import requests
import yaml

import atf

pytestmark = pytest.mark.slow


req_node_count = 10

# The data_parser versions to test, all loaded by the same slurmrestd
data_parsers = atf.get_supported_data_parsers()

# The saved OpenAPI specs of these data_parsers were generated with flags
data_parser_flags = {"v0.0.41": "+prefer_refs", "v0.0.42": "+prefer_refs"}

topology_names = [
    "tree",
    "block",
    "flat1",
    "flat2",
    "flat_shorthand",
    "ring",
    "torus",
]
topology_yaml = """
---
- topology: tree
  cluster_default: false
  tree:
    switches:
      - switch: sw_root
        children: s[1-2]
      - switch: s1
        nodes: node[1-2]
      - switch: s2
        nodes: node[3-4]
- topology: block
  cluster_default: false
  block:
    block_sizes:
      - 2
      - 4
    blocks:
      - block: b1
        nodes: node[1-2]
      - block: b2
        nodes: node[3-4]
      - block: b3
        nodes: node[5-6]
      - block: b4
        nodes: node[7-8]
- topology: flat1
  cluster_default: false
  flat:
    alpha_step_rank: false
- topology: flat2
  cluster_default: true
  flat:
    alpha_step_rank: true
# The documented shorthand form, which carries no config object and so
# exercises the default-config branch of the flat topoinfo dump.
- topology: flat_shorthand
  cluster_default: false
  flat: true
- topology: ring
  cluster_default: false
  ring:
    rings:
      - ring: ring0
        nodes: node[1-4]
      - ring: ring1
        nodes: node[5-8]
- topology: torus
  cluster_default: false
  torus3d:
    toruses:
      - name: pod1
        dims:
          x: 2
          y: 2
          z: 2
        nodes: node[1-8]
        placements:
          - dims:
              x: 1
              y: 1
              z: 1
          - dims:
              x: 1
              y: 1
              z: 2
          - dims:
              x: 2
              y: 2
              z: 2
"""


@pytest.fixture(scope="module", autouse=True)
def setup():
    openapi_plugins = "slurmctld,slurmdbd"
    if atf.get_version("sbin/slurmrestd") >= (25, 11):
        # openapi/util was added in 25.11
        openapi_plugins += ",util"
    atf.require_slurmrestd(
        openapi_plugins,
        ",".join(p + data_parser_flags.get(p, "") for p in data_parsers),
    )

    atf.require_accounting(modify=True)
    atf.require_nodes(req_node_count)
    atf.require_config_parameter("AllowNoDefAcct", "Yes", source="slurmdbd")
    atf.require_config_parameter("TrackWCKey", "Yes", source="slurmdbd")
    atf.require_config_parameter("TrackWCKey", "Yes")
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt")
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt", source="slurmdbd")
    # The topology endpoints were added in v0.0.46 (26.11), and topology_yaml
    # needs the ring and torus3d plugins of 26.05+
    slurmrestd_version = atf.get_version("sbin/slurmrestd")
    if slurmrestd_version >= (26, 11) and atf.get_version("sbin/slurmd") >= (26, 5):
        atf.require_config_file("topology.yaml", topology_yaml)
    atf.require_slurm_running()

    # Setup OpenAPI client with OpenAPI-Generator once Slurm(restd) is running
    atf.require_openapi_generator("7.3.0")


@pytest.fixture(scope="function")
def slurm(data_parser):
    yield data_parser.slurm


@pytest.fixture(scope="function")
def slurmdb(data_parser):
    yield data_parser.slurmdb


def test_ping(slurm):
    resp = slurm.get_ping()
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0


def test_diag(slurm):
    resp = slurm.get_diag()
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.statistics


def test_licenses(slurm):
    resp = slurm.get_licenses()
    assert len(resp.errors) == 0


# Test until endpoints
@pytest.fixture
def util_api(data_parser):
    yield data_parser.util


@pytest.mark.min_data_parser(44, reason="The util endpoints were added in v0.0.44")
def test_util_hostnames(data_parser, util_api):

    hostnames = ["node01", "node02", "node03"]
    request_body = data_parser.models.OpenapiHostlistReqResp(hostlist="node[01-03]")

    response = util_api.post_hostnames(openapi_hostlist_req_resp=request_body)
    assert response.hostnames is not None
    assert isinstance(response.hostnames, list)
    assert all(isinstance(host, str) for host in response.hostnames)
    assert hostnames == response.hostnames


@pytest.mark.min_data_parser(44, reason="The util endpoints were added in v0.0.44")
def test_util_hostlist(data_parser, util_api):

    request_body = data_parser.models.OpenapiHostnamesReqResp(
        hostnames=["node01", "node02", "node03"]
    )
    response = util_api.post_hostlist(openapi_hostnames_req_resp=request_body)
    assert response.hostlist is not None
    assert isinstance(response.hostlist, str)
    assert "node[01-03]" == response.hostlist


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


@pytest.mark.min_data_parser(46, reason="The topology endpoints were added in v0.0.46")
def test_default_topology(data_parser, slurm):
    """GET /slurm/<data_parser>/default/topology/ returns the cluster's default topology."""

    expected = data_parser.models.TopoInfo(
        block=[],
        flat=data_parser.models.TopologyFlatConfig(alpha_step_rank=True),
        ring=[],
        torus3d=[],
        tree=[],
    )
    r = slurm.get_default_topology()
    assert len(r.errors) == 0, f"unexpected errors: {r.errors}"
    assert len(r.warnings) == 0, f"unexpected warnings: {r.warnings}"
    assert (
        r.topology == expected
    ), f"GET /slurm/{data_parser.name}/default/topology did not return the cluster default"


def _expected_topo_info(data_parser, name):
    """Return the TopoInfo model that the named topology should dump."""

    tree_expected = data_parser.models.TopoInfo(
        block=[],
        flat={},
        ring=[],
        torus3d=[],
        tree=[
            data_parser.models.TopoInfoTreeRecord(
                level=1,
                link_speed=0,
                name="sw_root",
                nodes="node[1-4]",
                switches="s[1-2]",
            ),
            data_parser.models.TopoInfoTreeRecord(
                level=0, link_speed=0, name="s1", nodes="node[1-2]", switches=""
            ),
            data_parser.models.TopoInfoTreeRecord(
                level=0, link_speed=0, name="s2", nodes="node[3-4]", switches=""
            ),
        ],
    )

    block_expected = data_parser.models.TopoInfo(
        block=[
            data_parser.models.TopoInfoBlockRecord(
                aggregated=False,
                block_index=0,
                name="b1",
                nodes="node[1-2]",
                block_size=2,
            ),
            data_parser.models.TopoInfoBlockRecord(
                aggregated=False,
                block_index=1,
                name="b2",
                nodes="node[3-4]",
                block_size=2,
            ),
            data_parser.models.TopoInfoBlockRecord(
                aggregated=False,
                block_index=2,
                name="b3",
                nodes="node[5-6]",
                block_size=2,
            ),
            data_parser.models.TopoInfoBlockRecord(
                aggregated=False,
                block_index=3,
                name="b4",
                nodes="node[7-8]",
                block_size=2,
            ),
            data_parser.models.TopoInfoBlockRecord(
                aggregated=True,
                block_index=4,
                name="b[1-2]",
                nodes="node[1-4]",
                block_size=4,
            ),
            data_parser.models.TopoInfoBlockRecord(
                aggregated=True,
                block_index=5,
                name="b[3-4]",
                nodes="node[5-8]",
                block_size=4,
            ),
        ],
        flat={},
        ring=[],
        torus3d=[],
        tree=[],
    )

    flat1_expected = data_parser.models.TopoInfo(
        block=[],
        flat=data_parser.models.TopologyFlatConfig(alpha_step_rank=False),
        ring=[],
        torus3d=[],
        tree=[],
    )

    flat2_expected = data_parser.models.TopoInfo(
        block=[],
        flat=data_parser.models.TopologyFlatConfig(alpha_step_rank=True),
        ring=[],
        torus3d=[],
        tree=[],
    )

    ring_expected = data_parser.models.TopoInfo(
        block=[],
        flat={},
        ring=[
            data_parser.models.TopoInfoRingRecord(
                name="ring0", nodes="node[1-4]", ring_index=0, size=4
            ),
            data_parser.models.TopoInfoRingRecord(
                name="ring1", nodes="node[5-8]", ring_index=1, size=4
            ),
        ],
        torus3d=[],
        tree=[],
    )

    torus_expected = data_parser.models.TopoInfo(
        block=[],
        flat={},
        ring=[],
        torus3d=[
            data_parser.models.TopoInfoTorus3dRecord(
                name="pod1",
                nodes="node[1-8]",
                dims=data_parser.models.Torus3dDims(x=2, y=2, z=2),
                placements=[
                    data_parser.models.TopoInfoTorus3dPlacement(
                        dims=data_parser.models.Torus3dDims(x=1, y=1, z=1),
                        placement_size=1,
                        anchors=8,
                    ),
                    data_parser.models.TopoInfoTorus3dPlacement(
                        dims=data_parser.models.Torus3dDims(x=1, y=1, z=2),
                        placement_size=2,
                        anchors=4,
                    ),
                    data_parser.models.TopoInfoTorus3dPlacement(
                        dims=data_parser.models.Torus3dDims(x=2, y=2, z=2),
                        placement_size=8,
                        anchors=1,
                    ),
                ],
            )
        ],
        tree=[],
    )

    return {
        "tree": tree_expected,
        "block": block_expected,
        "flat1": flat1_expected,
        "flat2": flat2_expected,
        "flat_shorthand": flat1_expected,
        "ring": ring_expected,
        "torus": torus_expected,
    }[name]


@pytest.mark.parametrize("name", topology_names)
@pytest.mark.min_data_parser(46, reason="The topology endpoints were added in v0.0.46")
def test_topology_by_name(data_parser, slurm, name):
    """GET /slurm/<data_parser>/topology/{topology_name} returns that topology."""
    r = slurm.get_topology(topology_name=name)
    assert len(r.errors) == 0, f"unexpected errors for {name}: {r.errors}"
    assert len(r.warnings) == 0, f"unexpected warnings for {name}: {r.warnings}"
    assert r.topology == _expected_topo_info(
        data_parser, name
    ), f"GET /slurm/{data_parser.name}/topology/{name} returned the wrong payload"


@pytest.mark.min_data_parser(46, reason="The topology endpoints were added in v0.0.46")
def test_topology_unknown_name(data_parser, slurm):
    """An unconfigured topology name is rejected rather than returning data."""
    from openapi_client.api_response import ApiResponse
    from openapi_client.exceptions import ApiException

    try:
        # This should throw an exception
        slurm.get_topology_with_http_info("non_existent_topology")
        assert (
            False
        ), "slurm_v0046_get_topology_with_http_info should have raised an exception"
    except ApiException as e:
        response = slurm.api_client.deserialize(
            response=ApiResponse(data=e.body),
            response_type=data_parser.model_name("OpenapiTopoInfoResp"),
        )
        # Validate there is an error and no warnings
        assert e.status == 404, f"expected HTTP 404, got {e.status}"
        assert (
            len(response.errors) == 1
        ), f"expected exactly one error, got {response.errors}"
        assert (
            response.errors[0].error == "Requested topology not found"
        ), f"unexpected error text: {response.errors[0].error}"
        assert not response.warnings, f"unexpected warnings: {response.warnings}"
        assert response.meta, "error response carried no meta"


@pytest.mark.parametrize("name", topology_names)
@pytest.mark.min_data_parser(
    46, reason="Dumping topologies as data was added in v0.0.46"
)
def test_topology_cli_matches_slurmrestd(data_parser, name):
    """scontrol --json=<data_parser> and /slurm/<data_parser>/topology/{name} agree."""
    cli = json.loads(
        atf.run_command_output(
            f"scontrol show topology {name} --json={data_parser.name}", fatal=True
        )
    )["topology"]
    rest = atf.request_slurmrestd(f"slurm/{data_parser.name}/topology/{name}").json()[
        "topology"
    ]
    assert cli == rest, f"scontrol and slurmrestd topology payloads differ for {name}"


@pytest.mark.min_data_parser(
    46, reason="Dumping topologies as data was added in v0.0.46"
)
def test_default_topology_cli_matches_slurmrestd(data_parser):
    """scontrol --json=<data_parser> and /slurm/<data_parser>/default/topology agree."""
    cli = json.loads(
        atf.run_command_output(
            f"scontrol show topology --json={data_parser.name}", fatal=True
        )
    )["topology"]
    rest = atf.request_slurmrestd(f"slurm/{data_parser.name}/default/topology").json()[
        "topology"
    ]
    assert cli == rest, "scontrol and slurmrestd default topology payloads differ"


@pytest.mark.parametrize("endpoint", ["default/topology", "topology/tree"])
@pytest.mark.min_data_parser(46, reason="The topology endpoints were added in v0.0.46")
def test_slurmrestd_topology_rejects_non_get(data_parser, endpoint):
    """Only GET is registered for the topology endpoints."""
    path = f"slurm/{data_parser.name}/{endpoint}"
    r = requests.post(
        f"{atf.properties['slurmrestd_url']}/{path}",
        headers=atf.properties["slurmrestd-headers"],
        timeout=30,
    )
    # A non-GET on a GET-only path is not served: slurmrestd's router returns
    # 404 (ESLURM_REST_UNKNOWN_URL) today. Accept 405 too so a future change to
    # the more correct status doesn't break this.
    assert r.status_code in (
        404,
        405,
    ), f"expected 404/405 for POST /{path}, got {r.status_code}: {r.text[:200]}"
