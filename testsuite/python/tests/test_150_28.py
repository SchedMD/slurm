############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""A QOS node limit should pack one user's jobs into one topology/block.

_build_node_list() adds 1 to the scheduling weight of every node set that
contains none of the nodes already counted against MaxTRESPerUser=node, so
the next job prefers the block the user is already on. A zero-overlap set
that kept its configured weight made topology/block, which picks the lowest
weight before it compares free-node counts, send each new job out of the
block the user was on.

The three blocks are separate NodeName lines with the same Weight and a
distinct feature. That is what puts them in separate node sets of equal
weight; one NodeName line hides the bug, because the whole cluster is a
single set and the partial-overlap arm raises every free node together.
The node limit is larger than the cluster, so it never rejects a job. It
only turns the preference on. Each 1-node job is waited on until RUNNING
before the next submit: the preference reads nodes the user already holds,
and those are recorded when the job is allocated. Scheduling intervals are
pinned so that wait is the scheduler, not a long default interval.

With the +1 on the right set, the first four 1-node jobs fill one block,
the next two take a second block, and -N4 --segment=4 starts on the block
left empty. Ticket 26091.
"""

import os

import pytest

import atf

_TEST = os.path.splitext(os.path.basename(__file__))[0]
_BLOCK_SIZE = 4
_ONE_NODE_JOBS = 6
_PACK_COUNT = 4
_PARTITION = _TEST
_ACCT = _TEST
_QOS = f"{_TEST}_qos"
_FEATURES = ("blk_a", "blk_b", "blk_c")


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_version(
        (26, 11, 1),
        "sbin/slurmctld",
        reason="Ticket 26091: the node-limit weight fix is in 26.11.1",
    )
    atf.require_accounting(modify=True)
    atf.require_config_parameter_includes("AccountingStorageEnforce", "limits")
    atf.require_config_parameter_includes("AccountingStorageEnforce", "qos")
    atf.require_config_parameter("SelectType", "select/cons_tres")
    # CR_* bases are mutually exclusive; includes would join a variant's
    # CR_Core_Memory and the controller would reject the parameter.
    atf.require_config_parameter("SelectTypeParameters", "CR_CPU")
    atf.require_config_parameter("TopologyPlugin", "topology/block")
    atf.require_config_parameter_includes("SchedulerParameters", ("bf_interval", 1))
    atf.require_config_parameter_includes("SchedulerParameters", ("sched_interval", 1))

    # Weight is not a require_nodes() qualifier. Passing it still stamps
    # Weight=1 on the created NodeName line, and the distinct feature keeps
    # each block its own config record.
    blocks = []
    for feature in _FEATURES:
        nodes = atf.require_nodes(
            _BLOCK_SIZE,
            [
                ("CPUs", 1),
                ("RealMemory", 64),
                ("Features", feature),
                ("Weight", 1),
            ],
        )
        assert (
            len(nodes) == _BLOCK_SIZE
        ), f"Feature {feature} should select {_BLOCK_SIZE} new nodes, got {nodes}"
        blocks.append((feature, nodes))

    block_lines = [
        f"BlockName={name} Nodes={atf.node_list_to_range(nodes)}"
        for name, nodes in blocks
    ]
    block_lines.append(f"BlockSizes={_BLOCK_SIZE},{_BLOCK_SIZE * 2}")
    atf.require_config_file("topology.conf", "\n".join(block_lines) + "\n")

    all_nodes = [node for _, nodes in blocks for node in nodes]
    atf.require_config_parameter(
        "PartitionName",
        {
            _PARTITION: {
                "Nodes": atf.node_list_to_range(all_nodes),
                "OverSubscribe": "EXCLUSIVE",
                "Default": "NO",
                "State": "UP",
            }
        },
    )
    atf.require_slurm_running()

    user = atf.properties["test-user"]
    atf.run_command(
        f"sacctmgr -i add qos {_QOS} MaxTRESPerUser=node=32",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    atf.run_command(
        f"sacctmgr -i add account {_ACCT}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    atf.run_command(
        f"sacctmgr -i add user {user} account={_ACCT} qos={_QOS} DefaultQOS={_QOS}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    return blocks


def _block_of(node_list, blocks):
    """Return the block whose nodes contain every name in node_list."""

    names = set(atf.node_range_to_list(node_list))
    hits = [name for name, nodes in blocks if names <= set(nodes)]
    assert len(hits) == 1, f"{node_list} should lie in one test block, hits {hits}"
    return hits[0]


def _submit(extra):
    job_id = atf.submit_job_sbatch(
        f"-p {_PARTITION} -A {_ACCT} --qos={_QOS} --exclusive --mem=1 "
        f"-o /dev/null --time=5 {extra} --wrap 'sleep infinity'",
        fatal=True,
    )
    assert job_id, "sbatch should return a job id"
    return job_id


def test_node_limit_packs_one_block(setup):
    """1-node jobs fill one block, then a 4-node segment takes the empty one."""

    blocks = setup
    placed = []
    for _ in range(_ONE_NODE_JOBS):
        job_id = _submit("-N1")
        atf.wait_for_job_state(job_id, "RUNNING", fatal=True)
        node_list = atf.get_job_parameter(job_id, "NodeList", fatal=True)
        assert node_list, f"Job {job_id} should have a NodeList once it is RUNNING"
        placed.append(_block_of(node_list, blocks))

    first = placed[0]
    assert placed[:_PACK_COUNT] == [first] * _PACK_COUNT, (
        "The first "
        f"{_PACK_COUNT} 1-node jobs should fill one block before any other "
        f"block is used, got {placed}"
    )
    assert placed[_PACK_COUNT:] == [placed[_PACK_COUNT]] * (
        _ONE_NODE_JOBS - _PACK_COUNT
    ), (
        "Jobs after the first block is full should pack into the next block, "
        f"got {placed}"
    )
    assert (
        placed[_PACK_COUNT] != first
    ), f"The second block of jobs should not reuse {first}, got {placed}"

    used = set(placed)
    empty = [name for name, _ in blocks if name not in used]
    assert len(empty) == 1, f"One block should be untouched after {placed}, used {used}"
    empty_name = empty[0]
    empty_nodes = set(dict(blocks)[empty_name])

    segment_id = _submit(f"-N{_BLOCK_SIZE} --segment={_BLOCK_SIZE}")
    atf.wait_for_job_state(segment_id, "RUNNING", fatal=True)
    segment_list = atf.get_job_parameter(segment_id, "NodeList", fatal=True)
    assert segment_list, f"Job {segment_id} should have a NodeList once it is RUNNING"
    segment_nodes = set(atf.node_range_to_list(segment_list))
    assert segment_nodes == empty_nodes, (
        f"The 4-node job should take the empty block {empty_name} "
        f"({sorted(empty_nodes)}), got {sorted(segment_nodes)}"
    )
