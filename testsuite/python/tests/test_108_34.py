############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test that scontrol reboot changes the node update time.

Interactive scontrol keeps the node table of its last show node and sends its
update time with the next one. slurmctld answers SLURM_NO_CHANGE_IN_DATA when
no node has changed since then, and scontrol shows its cached copy. A reboot
request marks the node REBOOT_REQUESTED and sets its reason, so the next show
node in the same scontrol must get the new node data.

The node runs a job, so the reboot stays requested instead of being issued,
which would change the node again on its own.
"""

import pytest

import atf


def setup_module():
    atf.require_version(
        (26, 11, 2),
        component="sbin/slurmctld",
        reason="Issue 51598: scontrol reboot changes the node update time since 26.11.2",
    )
    # Reboot requests are rejected without a RebootProgram
    atf.require_config_parameter("RebootProgram", "/bin/true")
    atf.require_slurm_running()


@pytest.fixture
def busy_node():
    """Run a job on a node so that a reboot request stays pending."""

    job_id = atf.submit_job_sbatch("-N1 --wrap 'sleep infinity'", fatal=True)
    atf.wait_for_job_state(job_id, "RUNNING", fatal=True)
    node = atf.get_job_parameter(job_id, "NodeList", fatal=True)

    yield node

    atf.run_command(
        f"scontrol cancel_reboot {node}",
        user=atf.properties["slurm-user"],
    )


def scontrol_session(*commands):
    """Run commands in one scontrol, which reuses its cached node table."""

    return atf.run_command_output(
        "scontrol -v",
        input="\n".join(commands) + "\n",
        user=atf.properties["slurm-user"],
        fatal=True,
    )


def test_reboot_changes_node_info(busy_node):
    """Issue 51598: scontrol reboot changes the node info scontrol has cached"""

    show_node = f"show node {busy_node}"

    # The node update time and the reply time have one second resolution.
    # Wait until a cached show node gets no change, so that the session below
    # starts after the last node change.
    for t in atf.timer(fatal=True):
        if "slurm_load_node no change in data" in scontrol_session(
            show_node, show_node
        ):
            break

    output = scontrol_session(show_node, f"reboot {busy_node}", show_node)

    assert "REBOOT_REQUESTED" in atf.run_command_output(
        f"scontrol show node {busy_node}", fatal=True
    ), f"Node {busy_node} is not REBOOT_REQUESTED after scontrol reboot"
    assert (
        "REBOOT_REQUESTED" in output
    ), "scontrol kept its cached node data after the reboot changed the node"
