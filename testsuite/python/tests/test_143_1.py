############################################################################
# Copyright (C) SchedMD LLC.
############################################################################
import pytest

import atf


# Setup
@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_auto_config("wants to create custom topology.conf")
    atf.require_nodes(3)
    atf.require_config_parameter("SelectType", "select/cons_tres")
    atf.require_config_parameter("SelectTypeParameters", "CR_CPU")
    atf.require_config_parameter("TopologyPlugin", "topology/tree")

    # Create switches in topology.conf
    atf.require_config_parameter(
        "SwitchName",
        {
            "s01": {"Nodes": "node1"},
            "s02": {"Nodes": "node2"},
            "root": {"Switches": "s01,s02"},
        },
        source="topology",
    )

    atf.require_slurm_running()


@pytest.mark.parametrize("command", ["salloc", "srun"])
def test_switches(command):
    """Verify topology/tree + select/cons_tres works with --switches"""
    # Positive tests
    job_id_1 = atf.submit_job(
        command, "--switches=2 -N2", "true", fatal=True, background=True
    )
    job_id_2 = atf.submit_job(
        command, "--switches=1 --exclusive -N1", "true", fatal=True, background=True
    )
    atf.wait_for_job_state(job_id_1, "COMPLETED", fatal=True)
    atf.wait_for_job_state(job_id_2, "COMPLETED", fatal=True)

    # Negative test
    job_id_3 = atf.submit_job(
        command, "--switches=1 -N2", "true", fatal=True, background=True
    )
    assert atf.wait_for_job_state(
        job_id_3, "PENDING", "Resources"
    ), "Expected job to wait when asking for 2 nodes 1 switch apart"
