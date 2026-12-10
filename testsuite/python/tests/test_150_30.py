############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test topology-exclusive jobs on topology/block.

Twelve nodes form four 3-node base blocks. A job with --exclusive=topo, or in a
partition with topology exclusivity, keeps its base blocks to itself: the nodes
it does not use there are BLOCKED until it ends.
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

BLOCKS = {
    "b1": {"node1", "node2", "node3"},
    "b2": {"node4", "node5", "node6"},
    "b3": {"node7", "node8", "node9"},
    "b4": {"node10", "node11", "node12"},
}


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_config_parameter("SelectType", "select/cons_tres")
    atf.require_config_parameter("SelectTypeParameters", "CR_CPU")
    atf.require_config_parameter("TopologyPlugin", "topology/block")
    atf.require_config_parameter("TRESBillingWeights", None)
    atf.require_nodes(12, [("CPUs", 1), ("RealMemory", 1000)])
    atf.require_config_file("topology.conf", topology_conf)

    # Exclusive=TOPO replaced ExclusiveTopo=YES in 26.05, and slurmd and the
    # clients may be older than slurmctld but must parse slurm.conf too
    oldest = min(atf.get_version("sbin/slurmd"), atf.get_version("bin/scontrol"))
    if oldest >= (26, 5):
        topo_part = {"Nodes": "ALL", "Exclusive": "TOPO"}
    else:
        topo_part = {"Nodes": "ALL", "ExclusiveTopo": "YES"}
    atf.require_config_parameter(
        "PartitionName",
        {"primary": {"Nodes": "ALL", "Default": "YES"}, "topo": topo_part},
    )
    atf.require_slurm_running()


@pytest.fixture(params=["--exclusive=topo", "-p topo"], ids=["job", "partition"])
def topo(request):
    return request.param


@pytest.fixture
def resume_nodes():
    yield
    atf.run_command(
        "scontrol update nodename=ALL state=resume",
        user=atf.properties["slurm-user"],
        quiet=True,
    )


def update_nodes(nodes, state):
    atf.run_command(
        f"scontrol update nodename={nodes} state={state} reason=test",
        user=atf.properties["slurm-user"],
        fatal=True,
    )


def block_of(node):
    return next(name for name, nodes in BLOCKS.items() if node in nodes)


def job_nodes(job_id):
    return set(
        atf.node_range_to_list(atf.get_job_parameter(job_id, "NodeList", fatal=True))
    )


def wait_for_blocked(expected):
    """Wait until exactly the expected nodes are BLOCKED."""
    for t in atf.timer(fatal=True):
        output = atf.run_command_output("sinfo -h -N -t blocked -o %N", fatal=True)
        blocked = set(output.split())
        if blocked == expected:
            break
    assert (
        blocked == expected
    ), f"Expected BLOCKED nodes {sorted(expected)}, got {sorted(blocked)}"


def wait_for_scheduling(job_id):
    """Return the job state once the scheduler has run or held the job."""
    for t in atf.timer(fatal=True):
        job = atf.get_job(job_id)
        if job["JobState"] != "PENDING" or job["Reason"] != "None":
            return job["JobState"]


def test_one_job_per_block(topo):
    """Topology-exclusive jobs never share a base block"""
    running_job_ids = [
        atf.submit_job_sbatch(f"-N1 {topo} --wrap 'sleep infinity'", fatal=True)
        for _ in BLOCKS
    ]
    for job_id in running_job_ids:
        atf.wait_for_job_state(job_id, "RUNNING", fatal=True)
    blocks = {
        block_of(node) for job_id in running_job_ids for node in job_nodes(job_id)
    }
    assert blocks == set(BLOCKS), f"Each job should get its own block, got {blocks}"

    # Try to submit another job when all blocks are being used exclusively
    extra_job_id = atf.submit_job_sbatch(
        f"-N1 {topo} --wrap 'sleep infinity'", fatal=True
    )
    assert (
        wait_for_scheduling(extra_job_id) == "PENDING"
    ), "A fifth job should wait while every block is taken"

    freed_nodes = job_nodes(running_job_ids[0])
    atf.cancel_jobs([running_job_ids[0]], fatal=True)
    atf.wait_for_job_state(extra_job_id, "RUNNING", fatal=True)
    freed_block = {block_of(node) for node in freed_nodes}
    extra_block = {block_of(node) for node in job_nodes(extra_job_id)}
    assert (
        extra_block == freed_block
    ), f"The fifth job should run in freed block {freed_block}, got {extra_block}"


def test_waits_for_empty_block(topo):
    """A topology-exclusive job waits for a block with no other job"""
    plain_job_ids = [
        atf.submit_job_sbatch(f"-N1 -w {node} --wrap 'sleep infinity'", fatal=True)
        for node in ["node1", "node4", "node7", "node10"]
    ]
    for job_id in plain_job_ids:
        atf.wait_for_job_state(job_id, "RUNNING", fatal=True)

    topo_job_id = atf.submit_job_sbatch(
        f"-N1 {topo} --wrap 'sleep infinity'", fatal=True
    )
    assert (
        wait_for_scheduling(topo_job_id) == "PENDING"
    ), "A topology-exclusive job should wait while every block has another job"

    atf.cancel_jobs([plain_job_ids[1]], fatal=True)
    atf.wait_for_job_state(topo_job_id, "RUNNING", fatal=True)
    nodes = job_nodes(topo_job_id)
    blocks = {block_of(node) for node in nodes}
    assert blocks == {"b2"}, f"The job should run in the emptied block b2, got {blocks}"
    wait_for_blocked(BLOCKS["b2"] - nodes)


def test_run_with_down_nodes(resume_nodes):
    """A job can use a block whose other nodes are down"""
    update_nodes("node[3-12]", "down")
    job_id = atf.submit_job_sbatch("-N1 --exclusive=topo --wrap 'true'", fatal=True)
    assert atf.wait_for_job_state(
        job_id, "COMPLETED"
    ), "Job should run although every block has a down node"


@pytest.mark.parametrize("command", ["salloc", "srun", "sbatch"])
def test_blocked_nodes(command, topo):
    """Unused nodes in the job's block are BLOCKED, unbilled, until it ends"""
    job_id = atf.submit_job(
        command, f"-N1 {topo}", "sleep infinity", fatal=True, background=True
    )
    atf.wait_for_job_state(job_id, "RUNNING", fatal=True)
    nodes = job_nodes(job_id)
    wait_for_blocked(BLOCKS[block_of(next(iter(nodes)))] - nodes)

    alloc_tres = atf.get_job_parameter(job_id, "AllocTRES", fatal=True)
    tres = dict(item.split("=", 1) for item in alloc_tres.split(","))
    assert (
        tres["node"] == "1" and tres["billing"] == tres["cpu"]
    ), f"Only the job's own node should be allocated and billed, got {alloc_tres}"

    atf.cancel_jobs([job_id], fatal=True)
    wait_for_blocked(set())


def test_blocked_nodes_go_down_and_resume(resume_nodes):
    """The job survives its BLOCKED nodes going down and coming back"""
    job_id = atf.submit_job_sbatch(
        "-N1 -w node1 --exclusive=topo --wrap 'sleep infinity'", fatal=True
    )
    atf.wait_for_job_state(job_id, "RUNNING", fatal=True)
    wait_for_blocked({"node2", "node3"})

    update_nodes("node[2-3]", "down")
    atf.wait_for_node_state(["node2", "node3"], "DOWN", fatal=True)
    assert (
        atf.get_job_parameter(job_id, "JobState", fatal=True) == "RUNNING"
    ), "Job should keep running when its BLOCKED nodes go down"

    update_nodes("node[2-3]", "resume")
    atf.wait_for_node_state(
        ["node2", "node3"], ["DOWN", "NOT_RESPONDING"], reverse=True, fatal=True
    )
    wait_for_blocked({"node2", "node3"})
    assert (
        atf.get_job_parameter(job_id, "JobState", fatal=True) == "RUNNING"
    ), "Job should keep running when its BLOCKED nodes come back"

    plain_id = atf.submit_job_sbatch("-N1 -w node2 --wrap 'true'", fatal=True)
    assert (
        wait_for_scheduling(plain_id) == "PENDING"
    ), "Another job should not run on a resumed BLOCKED node"

    atf.cancel_jobs([job_id], fatal=True)
    assert atf.wait_for_job_state(
        plain_id, "COMPLETED"
    ), "Another job should run on the resumed node once it is no longer BLOCKED"


def test_segments_share_block(resume_nodes):
    """Segments of one topology-exclusive job can share a block"""
    update_nodes("node[4-12]", "drain")
    job_id = atf.submit_job_sbatch(
        "-N3 --segment=1 --exclusive=topo --wrap 'true'", fatal=True
    )
    atf.wait_for_job_state(job_id, "COMPLETED", fatal=True)
    assert job_nodes(job_id) == BLOCKS["b1"], "All three segments should share b1"


def test_multiple_blocks():
    """A job spanning two blocks has the rest of both BLOCKED"""
    job_id = atf.submit_job_sbatch(
        "-N4 --exclusive=topo --wrap 'sleep infinity'", fatal=True
    )
    atf.wait_for_job_state(job_id, "RUNNING", fatal=True)
    nodes = job_nodes(job_id)
    blocks = {block_of(node) for node in nodes}
    assert len(blocks) == 2, f"A 4-node job should span two blocks, got {blocks}"
    wait_for_blocked(set().union(*(BLOCKS[block] for block in blocks)) - nodes)
