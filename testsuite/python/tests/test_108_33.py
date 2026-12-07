############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test that a no-op node update leaves the node update time unchanged.

A client with cached node data sends REQUEST_NODE_INFO with the update time of
its last reply, and slurmctld answers SLURM_NO_CHANGE_IN_DATA when no node has
changed since then. A node update that changes nothing, such as draining an
already drained node with the same reason, must not count as a change.
Otherwise it also makes backfill end its cycle early when bf_continue is not
set.

The node information is requested with a small libslurm client, since
scontrol does not send the update time of a previous reply.

No slurmd is started, so no ping or registration reply changes node info in
the background. With SlurmdTimeout=0, slurmctld doesn't set the node DOWN, and
once the node is marked not responding, failing to reach its slurmd changes
nothing else. State=FAIL starts the node in a known state instead of UNKNOWN.
"""

import os
import time

import pytest

import atf

REASON = "test_108_33"


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_version(
        (26, 11, 1),
        component="sbin/slurmctld",
        reason="A no-op node update no longer changes the node update time in 26.11.1",
    )
    atf.require_config_parameter("SlurmdTimeout", 0)

    # Keep the first node's address and port so that slurmctld can resolve it
    node, params = next(
        (name, params)
        for name, params in atf.get_nodes(live=False, quiet=True).items()
        if name != "DEFAULT"
    )
    params = {key: value for key, value in params.items() if key != "NodeName"}
    atf.require_config_parameter("NodeName", {node: {**params, "State": "FAIL"}})

    # Only slurmctld: no slurmd to change node info in the background.
    atf.start_slurmctld(clean=True)

    # The first ping cycle after the start marks the node not responding.
    # After that, nothing changes node info until the test does.
    for _ in atf.timer(fatal=True):
        if "NOT_RESPONDING" in atf.get_nodes(quiet=True, fatal=True)[node]["state"]:
            break

    yield node

    atf.stop_slurmctld()


@pytest.fixture(scope="module")
def node_info():
    """Build the client that sends REQUEST_NODE_INFO with a last_update."""

    # Build in the module's directory; absolute for the later commands.
    source = os.path.splitext(__file__)[0] + ".c"
    atf.compile_against_libslurm(source, "test_108_33", fatal=True)
    client = os.path.abspath("test_108_33")

    def request(last_update):
        output = atf.run_command_output(f"{client} {last_update}", fatal=True).split()
        if output[0] == "CHANGED":
            return int(output[1])
        assert output == ["NO_CHANGE"], f"Unexpected client output: {output}"
        return None

    return request


@pytest.fixture(scope="module")
def drained_node(setup):
    """Drain the node so that draining it again is a no-op."""

    atf.run_command(
        f"scontrol update nodename={setup} state=drain reason={REASON}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    return setup


def _node_info_changed_by(node_info, update):
    """Return whether update changes the node update time.

    The update time of a reply is slurmctld's clock when it sent it. Waiting a
    second first puts any earlier node change before that time, so asking again
    with it gets SLURM_NO_CHANGE_IN_DATA until a node changes.
    """

    # The last_node_update and reply times have one second resolution.
    # Make sure to query and update after the current last_node_update time.
    time.sleep(1)
    last_update = node_info(0)
    assert last_update, "Asking with last_update=0 must return the nodes"
    assert (
        node_info(last_update) is None
    ), "Node info changed before the update, with no slurmd to change it"

    atf.run_command(
        update,
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    return node_info(last_update) is not None


def test_noop_update(node_info, drained_node):
    """Verify a no-op node update returns SLURM_NO_CHANGE_IN_DATA"""

    assert not _node_info_changed_by(
        node_info,
        f"scontrol update nodename={drained_node} state=drain reason={REASON}",
    ), "Draining an already drained node with the same reason changed node info"


def test_real_update(node_info, drained_node):
    """Verify a node update that changes the node returns new node info"""

    assert _node_info_changed_by(
        node_info,
        f"scontrol update nodename={drained_node} comment=test_108_33",
    ), "Setting a node comment did not change node info"
