############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test slurmrestd node requests of all supported data_parser versions."""

import getpass

import pytest
import requests

import atf

pytestmark = pytest.mark.slow

local_user_name = getpass.getuser()

req_node_count = 10

# The data_parser versions to test, all loaded by the same slurmrestd
data_parsers = atf.get_supported_data_parsers()


@pytest.fixture(scope="module", autouse=True)
def setup():
    global local_cluster_name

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

    # Conf reliant variables (put here to avert --auto-config errors)
    local_cluster_name = atf.get_config_parameter("ClusterName")


@pytest.fixture(scope="function")
def slurm(data_parser):
    yield data_parser.slurm


def _delete_user(delete_args):
    """Delete a user once slurmdbd no longer accounts active jobs for it.

    Cancelled jobs are done for slurmctld before slurmdbd receives their end
    records, and sacctmgr refuses to delete a user with active jobs.
    """
    for t in atf.timer(poll_interval=0.2, fatal=True):
        result = atf.run_command(
            f"sacctmgr -i delete user {delete_args}",
            user=atf.properties["slurm-user"],
        )
        if "Job(s) active" not in result["stderr"]:
            break


@pytest.fixture(scope="function")
def admin_level(setup):
    atf.run_command(
        f"sacctmgr -i add user {local_cluster_name} defaultaccount=root AdminLevel=Admin",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    _wait_for_assoc_mgr_user(local_cluster_name, "AdminLevel=Administrator")
    yield
    atf.cancel_all_jobs()
    _delete_user(local_cluster_name)
    _wait_for_assoc_mgr_user(local_cluster_name, None)


def _wait_for_assoc_mgr_user(user, field):
    """Wait until slurmctld's user cache has user with the given field, or
    doesn't have user if field is None.

    The tests run their requests right after the fixtures add or delete the
    user, and the next test adds it again right after it was deleted.
    """
    for t in atf.timer(fatal=True):
        output = atf.run_command_output(
            f"scontrol show assoc_mgr users={user} flags=users", fatal=True
        )
        records = [
            line for line in output.splitlines() if line.startswith(f"UserName={user}(")
        ]
        if field is None and not records:
            break
        if field is not None and any(field in r.split() for r in records):
            break


@pytest.fixture(scope="module")
def dynamic_node_conf(setup):
    """Sets the required MaxNodeCount + cons_tres for dynamic nodes

    Restarting Slurm for each test of each data_parser takes too long, so the
    configuration is kept until the end of the module. The tests using it are
    the last ones, so that no other test runs with it.
    """
    atf.stop_slurm()
    atf.require_config_parameter("SelectType", "select/cons_tres")
    atf.require_config_parameter("SelectTypeParameters", "CR_CPU")
    atf.require_config_parameter("MaxNodeCount", str(req_node_count + 1))
    atf.start_slurm()


@pytest.fixture(scope="function")
def dynamic_node(dynamic_node_conf):
    """Returns a non-existing node"""
    nonexistent_node_name = "nonexistent_node"

    atf.run_command(
        f"scontrol delete node {nonexistent_node_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
        xfail=True,
    )

    yield nonexistent_node_name

    atf.run_command(
        f"scontrol delete node {nonexistent_node_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
    )


def _slurmrestd_post(path, body, expect_status=200, expect_error=False):
    """POST raw JSON to slurmrestd and return the decoded response.

    Used to check the body of an error response, as the generated OpenAPI
    client raises an exception instead of returning it.
    """
    r = requests.post(
        f"{atf.properties['slurmrestd_url']}{path}",
        headers=atf.properties["slurmrestd-headers"],
        json=body,
    )
    if expect_error:
        assert r.status_code >= 400, f"POST {path} -> {r.status_code}: {r.text[:300]}"
    else:
        assert (
            r.status_code == expect_status
        ), f"POST {path} -> {r.status_code}: {r.text[:300]}"
    return r.json()


def test_nodes(data_parser, slurm, admin_level):

    node_name = None
    reasonuid = None
    resp = slurm.get_nodes()
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.nodes
    for node in resp.nodes:
        if "IDLE" in node.state:
            node_name = node.name
            # comment = node.comment
            extra = node.extra
            feat = node.features
            actfeat = node.active_features
            # state = node.state
            reason = node.reason
            reasonuid = node.reason_set_by_user
            break

    # Skip if no idle nodes are found
    if node_name is None:
        pytest.fail("No idle nodes are found")

    if reasonuid is None or len(reasonuid) <= 0:
        reasonuid = local_user_name

    node = data_parser.models.UpdateNodeMsg(
        comment="test node comment",
        extra="test node extra",
        features=[
            "feat1",
            "feat2",
            "feat3",
        ],
        features_act=[
            "feat1",
            "feat3",
        ],
        state=["DRAIN"],
        reason="testing",
        reason_uid=local_user_name,
    )

    resp = slurm.post_node(node_name, update_node_msg=node)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0

    resp = slurm.get_node(node_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.nodes
    for node in resp.nodes:
        assert node.name == node_name
        assert node.comment == "test node comment"
        assert node.extra == "test node extra"
        assert "DRAIN" in node.state
        assert node.reason == "testing"
        assert node.reason_set_by_user == local_user_name

    ncomment = "test comment comment 2"
    node = data_parser.models.UpdateNodeMsg(
        comment=ncomment,
        extra=extra,
        features=feat,
        features_act=actfeat,
        state=["RESUME"],
        reason=reason,
        reason_uid=reasonuid,
    )

    resp = slurm.post_node(node_name, node)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0

    resp = slurm.get_node(node_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.nodes
    for node in resp.nodes:
        assert node.name == node_name
        assert node.comment == ncomment
        assert node.extra == extra


@pytest.mark.min_data_parser(47, reason="Node parameters were added in v0.0.47")
def test_node_parameters(data_parser, slurm, admin_level):
    """GET /node/{name} reports the node's Parameters as a list"""
    node_name = "node1"
    node_parameters = ["allow_ecores", "contain_spank"]

    # Restores the original configuration after the test
    atf.set_node_parameter(node_name, "Parameters", ",".join(node_parameters))
    resp = slurm.get_node(node_name)
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert not resp.warnings, f"unexpected warnings: {resp.warnings}"
    assert len(resp.nodes) == 1
    assert resp.nodes[0].name == node_name
    assert resp.nodes[0].parameters == node_parameters, (
        f"GET /node/{node_name} should return the Parameters from the NodeName"
        f" line, got: {resp.nodes[0].parameters}"
    )


@pytest.mark.min_data_parser(
    46, reason="Rejecting suspend_time without power save was added in v0.0.46"
)
def test_slurmrestd_update_node_suspend_time_power_save_disabled(
    data_parser, slurm, admin_level
):
    """A finite suspend_time update is rejected while power save is disabled"""
    atf.require_config_parameter("SuspendProgram", None)

    resp = slurm.get_nodes()
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert resp.nodes, "expected at least one node"
    node_name = resp.nodes[0].name

    body = _slurmrestd_post(
        f"/slurm/{data_parser.name}/node/{node_name}",
        {"suspend_time": 300},
        expect_status=422,
    )
    assert body.get("errors"), (
        "Updating suspend_time over REST should be rejected when power save"
        f" is not configured, got: {body}"
    )
    # HTTP 422 covers many Slurm errors, so pin ESLURM_DISABLED (2037)
    assert 2037 in [
        e.get("error_number") for e in body["errors"]
    ], f"expected ESLURM_DISABLED (2037) from update_node(), got: {body['errors']}"


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 5, 3),
    reason="Ticket 25532: GET nodes with update_time returned HTTP 500 before 26.05.3",
)
def test_slurmrestd_slurm_nodes_update_time(data_parser, slurm, admin_level):
    """GET /nodes with update_time from a prior last_update succeeds."""
    resp = slurm.get_nodes()
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert resp.last_update is not None, "GET /nodes missing last_update"
    node_name = None
    for node in resp.nodes:
        if node.name:
            node_name = node.name
            break
    assert node_name, "expected at least one node from GET /nodes"
    expected_nodes = {node.name for node in resp.nodes if node.name}
    before_update = resp.last_update.number

    atf.run_command(
        f"scontrol update nodename={node_name} " "comment=slurmrestd-nodes-update-time",
        user=atf.properties["slurm-user"],
        fatal=True,
    )

    update_time = str(before_update)
    r = atf.request_slurmrestd(
        f"slurm/{data_parser.name}/nodes?update_time={update_time}"
    )
    assert r.status_code == 200, (
        f"GET /nodes with update_time={update_time} "
        f"returned HTTP {r.status_code}: {r.text[:500]}"
    )
    body = r.json()
    assert not body.get("errors"), (
        f"GET /nodes with update_time={update_time} "
        f"returned errors: {body.get('errors')}"
    )
    assert not body.get("warnings"), (
        f"GET /nodes with update_time={update_time} "
        f"returned warnings: {body.get('warnings')}"
    )
    nodes = body.get("nodes")
    assert nodes, "expected the changed node to be returned for a diverged update_time"
    changed = next((n for n in nodes if n.get("name") == node_name), None)
    assert changed, f"changed node {node_name} missing from response"
    assert (
        changed.get("comment") == "slurmrestd-nodes-update-time"
    ), f"changed node {node_name} did not reflect the updated comment"
    returned_nodes = {n.get("name") for n in nodes if n.get("name")}
    assert returned_nodes >= expected_nodes, (
        "expected the entire node collection to be returned for a diverged "
        f"update_time, missing: {expected_nodes - returned_nodes}"
    )
    after_update = body.get("last_update", {}).get("number")
    assert after_update, "response missing last_update"
    assert (
        after_update >= before_update
    ), f"last_update ({after_update}) went backwards past update_time ({before_update})"


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 5, 3),
    reason="Ticket 25532: GET nodes with update_time returned HTTP 500 before 26.05.3",
)
def test_slurmrestd_slurm_nodes_update_time_no_change(data_parser, slurm):
    """GET /nodes with a future update_time returns 304 Not Modified."""
    r = atf.request_slurmrestd(f"slurm/{data_parser.name}/nodes?update_time=4102444800")
    assert r.status_code == 304, (
        f"GET /nodes with a future update_time "
        f"returned HTTP {r.status_code}: {r.text[:500]}"
    )
    assert not r.text, f"expected an empty body on 304, got: {r.text[:500]}"


@pytest.mark.parametrize("legal_state", ["CLOUD", "FUTURE", "EXTERNAL"])
@pytest.mark.min_data_parser(44, reason="The new node endpoint was added in v0.0.44")
def test_legal_node_creation(
    data_parser, slurm, admin_level, legal_state, dynamic_node
):

    request_body = data_parser.models.OpenapiCreateNodeReq(
        node_conf=f"nodename={dynamic_node} State={legal_state}"
    )

    response = slurm.post_new_node(openapi_create_node_req=request_body)

    # Validate there are no errors or warnings, and the meta data exits
    assert not response.errors
    assert not response.warnings
    assert response.meta

    # Validate the node exists and is in the correct state
    node_states = atf.get_node_parameter(dynamic_node, "state")
    assert (
        legal_state in node_states
    ), f"Dynamic node should have {legal_state} in its state only has {node_states}"
    assert (
        "DYNAMIC_NORM" in node_states
    ), "Dynamic node should have DYNAMIC_NORM in its state"


@pytest.mark.parametrize(
    "illegal_state", ["DOWN", "DRAIN", "FAIL", "FAILING", "UNKNOWN"]
)
@pytest.mark.min_data_parser(44, reason="The new node endpoint was added in v0.0.44")
def test_illegal_node_creation(
    data_parser, slurm, admin_level, illegal_state, dynamic_node
):
    from openapi_client.api_response import ApiResponse
    from openapi_client.exceptions import ApiException

    request_body = data_parser.models.OpenapiCreateNodeReq(
        node_conf=f"nodename={dynamic_node} State={illegal_state}"
    )

    try:
        # This should throw an exception
        slurm.post_new_node_with_http_info(openapi_create_node_req=request_body)
        assert False, "post_new_node_with_http_info should have raised an exception"
    except ApiException as e:
        response = slurm.api_client.deserialize(
            response=ApiResponse(data=e.body),
            response_type=data_parser.model_name("OpenapiResp"),
        )
        # Validate there is an error and no warnings
        assert e.status != 200
        assert len(response.errors) == 1  # error about wrong state
        assert not response.warnings
        assert response.meta

    # Validate the node doesn't exist
    atf.run_command(
        f"scontrol show NodeName={dynamic_node}",
        user="slurm",
        xfail=True,
        fatal=True,
    )
