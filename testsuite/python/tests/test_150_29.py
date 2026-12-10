############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test --segment placement on topology/block.

Twelve nodes form four 3-node base blocks, paired into two 6-node blocks. The
segments of a job need not share a 6-node block.
"""

import pytest

import atf

topology_conf = """
    BlockName=b1 Nodes=node[1-3]
    BlockName=b2 Nodes=node[4-6]
    BlockName=b3 Nodes=node[7-9]
    BlockName=b4 Nodes=node[10-12]
    BlockSizes=3,6
"""


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_config_parameter("SelectType", "select/cons_tres")
    atf.require_config_parameter("SelectTypeParameters", "CR_CPU")
    atf.require_config_parameter("TopologyPlugin", "topology/block")
    atf.require_nodes(12, [("CPUs", 1), ("RealMemory", 1000)])
    atf.require_config_file("topology.conf", topology_conf)
    atf.require_slurm_running()


def wait_for_scheduling(job_id):
    """Return the job state once the scheduler has run or held the job."""
    for t in atf.timer(fatal=True):
        job = atf.get_job(job_id)
        if job["JobState"] != "PENDING" or job["Reason"] != "None":
            return job["JobState"]


@pytest.fixture
def one_base_block_per_large_block():
    """Leave b1 and b3 free, one base block in each 6-node block."""
    atf.run_command(
        "scontrol update nodename=node[4-6,10-12] state=drain reason=test",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    yield
    atf.run_command(
        "scontrol update nodename=ALL state=resume",
        user=atf.properties["slurm-user"],
        quiet=True,
    )


@pytest.mark.parametrize("command", ["salloc", "srun", "sbatch"])
def test_segments_span_large_blocks(command, one_base_block_per_large_block):
    """A segmented job can take base blocks from different 6-node blocks"""
    job_id = atf.submit_job(command, "-N6 --segment=3", "true", fatal=True)
    atf.wait_for_job_state(job_id, "COMPLETED", fatal=True)
    node_list = atf.get_job_parameter(job_id, "NodeList", fatal=True)
    assert (
        node_list == "node[1-3,7-9]"
    ), f"Segments should fill the free base blocks b1 and b3, got {node_list}"


def test_unsegmented_job_needs_large_block(one_base_block_per_large_block):
    """Without --segment, the same job waits for a whole 6-node block"""
    job_id = atf.submit_job_sbatch("-N6 --wrap 'true'", fatal=True)
    assert (
        wait_for_scheduling(job_id) == "PENDING"
    ), "A 6-node job should not run on base blocks from different 6-node blocks"

    atf.run_command(
        "scontrol update nodename=node[10-12] state=resume",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    atf.wait_for_job_state(job_id, "COMPLETED", fatal=True)
    node_list = atf.get_job_parameter(job_id, "NodeList", fatal=True)
    assert (
        node_list == "node[7-12]"
    ), f"Job should run once b3 and b4 form a free 6-node block, got {node_list}"


def test_topology_addr():
    """SLURM_TOPOLOGY_ADDR names the node's base block"""
    output = atf.run_job_output(
        "-w node4 printenv SLURM_TOPOLOGY_ADDR SLURM_TOPOLOGY_ADDR_PATTERN",
        fatal=True,
    )
    assert output.split() == [
        "b2.node4",
        "block.node",
    ], f"Expected the b2.node4 address with a block.node pattern, got {output!r}"
