############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test slurmrestd partition requests of all data_parser versions."""

import pytest

import atf

pytestmark = pytest.mark.slow

req_node_count = 10

# The data_parser versions to test, all loaded by the same slurmrestd
data_parsers = atf.get_supported_data_parsers()


@pytest.fixture(scope="module", autouse=True)
def setup():
    global local_cluster_name, partition_name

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

    partition_name = atf.default_partition()
    if not partition_name:
        partition_name = "debug"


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


def test_partitions(slurm):
    resp = slurm.get_partition(partition_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.partitions
    for part in resp.partitions:
        assert part.name == partition_name

    resp = slurm.get_partitions()
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.partitions


@pytest.mark.min_data_parser(
    45, reason="The partition update endpoints were added in v0.0.45"
)
def test_partition_get_post_roundtrip(data_parser, slurm, admin_level):
    """GET one partition, POST the same partition descriptions as an update.

    Echoing read-only fields (cluster, totals, tres, etc.) may produce warnings
    but must not produce errors.
    """

    get_resp = slurm.get_partition(partition_name)
    assert len(get_resp.errors) == 0, "GET partition should not return errors"
    assert len(get_resp.warnings) == 0, "GET partition should not return warnings"
    assert len(get_resp.partitions) == 1, "GET partition should return one partition"

    for part in get_resp.partitions:
        assert part.name == partition_name, "GET should return the requested partition"

    req = data_parser.models.OpenapiPartitionsModReq(partitions=get_resp.partitions)
    post_resp = slurm.post_partitions(req)
    assert len(post_resp.errors) == 0, "POST echoed partition must not return errors"


@pytest.mark.min_data_parser(
    45, reason="The partition update endpoints were added in v0.0.45"
)
def test_post_partitions(data_parser, slurm, admin_level):

    part_1_name = "part_1"
    part_2_name = "part_2"

    nodes = list(atf.get_nodes().keys())
    part_1_nodes = atf.run_command_output(
        f"scontrol show hostlist {','.join(nodes[0:5])}"
    ).strip()
    part_2_nodes = atf.run_command_output(
        f"scontrol show hostlist {','.join(nodes[5:10])}"
    ).strip()

    req = data_parser.models.OpenapiPartitionsModReq(
        partitions=[
            data_parser.models.PartitionInfo(
                name=part_1_name,
                nodes=dict(configured=part_1_nodes),
                flags=[
                    "HIDDEN",
                    "NO_ROOT",
                    "ROOT_ONLY",
                    "REQ_RESV",
                    "LLN",
                    "PDOI",
                ],
                preempt_mode=[
                    "REQUEUE",
                ],
                defaults=dict(
                    partition_memory_per_cpu=data_parser.models.Uint64NoValStruct(
                        set=True,
                        number=10,
                    ),
                ),
                partition=dict(oversubscribe="FORCE:5", exclusive="USER"),
            ),
            data_parser.models.PartitionInfo(
                name=part_2_name,
                nodes=dict(configured=part_2_nodes),
                flags=[
                    "LLN",
                ],
                preempt_mode=["DISABLED"],
                defaults=dict(
                    partition_memory_per_node=data_parser.models.Uint64NoValStruct(
                        set=True,
                        number=12,
                    )
                ),
                partition=dict(oversubscribe="YES:6", exclusive="NO"),
            ),
        ]
    )

    # Create partitions part_1 and part_2
    resp = slurm.post_partitions(req)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    # Check that they were created
    resp = slurm.get_partitions()
    assert len(resp.errors) == 0
    match_cnt = 0
    inx = 0
    for part in resp.partitions:
        if part.name == part_1_name:
            inx = 0
        elif part.name == part_2_name:
            inx = 1
        else:
            continue

        match_cnt += 1

        assert (
            req.partitions[inx].nodes.configured == part.nodes.configured
        ), "Partition was not created with the correct nodes"
        assert set(req.partitions[inx].flags) == set(
            part.flags
        ), "Partition was not create with the correct flags"
        assert set(req.partitions[inx].preempt_mode) == set(
            part.preempt_mode
        ), "Partition was not create with the correct PreemptMode"
        if req.partitions[inx].defaults.partition_memory_per_cpu:
            assert (
                req.partitions[inx].defaults.partition_memory_per_cpu.number
                == part.defaults.partition_memory_per_cpu.number
            ), "Partition was not create with the correct DefMemPerCpu"
        if req.partitions[inx].defaults.partition_memory_per_node:
            assert (
                req.partitions[inx].defaults.partition_memory_per_node.number
                == part.defaults.partition_memory_per_node.number
            ), "Partition was not create with the correct DefMemPerNode"
        assert req.partitions[inx].partition is not None
        assert part.partition is not None
        assert (
            req.partitions[inx].partition.oversubscribe == part.partition.oversubscribe
        ), "Partition oversubscribe string did not round-trip"

    assert match_cnt == 2

    # Test updating
    req.partitions[0].nodes.configured = part_2_nodes  # swap nodes
    req.partitions[1].nodes.configured = part_1_nodes
    req.partitions[0].flags = [  # clear all flags
        "HIDDEN_CLEAR",
        "NO_ROOT_CLEAR",
        "ROOT_ONLY_CLEAR",
        "REQ_RESV_CLEAR",
        "LLN_CLEAR",
        "PDOI_CLEAR",
    ]
    req.partitions[1].flags = [  # append HIDDEN to existing LLN
        "HIDDEN",
    ]
    req.partitions[0].partition.oversubscribe = "NO"
    req.partitions[0].partition.exclusive = "TOPO"
    req.partitions[1].partition.oversubscribe = "FORCE:1"
    req.partitions[1].partition.exclusive = "USER"

    resp = slurm.post_partitions(req)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0

    # Check that they were updated
    resp = slurm.get_partitions()
    assert len(resp.errors) == 0
    match_cnt = 0
    for part in resp.partitions:
        if part.name == part_1_name:
            inx = 0
        elif part.name == part_2_name:
            inx = 1
        else:
            continue

        match_cnt += 1

        assert (
            req.partitions[inx].nodes.configured == part.nodes.configured
        ), "Partition nodes failed to update"
        if inx == 0:
            assert (
                len(part.flags) == 0
            ), f"Partition flags were not all cleared during update: {part.flags}"
        else:
            assert set(part.flags) == {
                "HIDDEN",
                "LLN",
            }, "Partition flags did not update correctly"

        assert (
            req.partitions[inx].partition.oversubscribe == part.partition.oversubscribe
        ), "Partition oversubscribe failed to update"
        assert (
            req.partitions[inx].partition.exclusive == part.partition.exclusive
        ), "Partition exclusive failed to update"

    assert match_cnt == 2

    atf.run_command_output(f"scontrol delete partition {part_1_name}")
    atf.run_command_output(f"scontrol delete partition {part_2_name}")


@pytest.mark.min_data_parser(
    45, reason="The partition update endpoints were added in v0.0.45"
)
def test_delete_partition(data_parser, slurm, admin_level):
    partition_name = "new_partition"
    atf.run_command_output(f"scontrol create partitionname={partition_name}")
    assert partition_name in atf.get_partitions(), "Failed to create partition"
    resp = slurm.delete_partition(partition_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert partition_name not in atf.get_partitions(), "Failed to delete partition"
