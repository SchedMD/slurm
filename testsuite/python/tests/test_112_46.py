############################################################################
# Copyright (C) SchedMD LLC.
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
import json
import logging
import random
import time

import pytest
import requests
import yaml

import atf

pytestmark = pytest.mark.slow

random.seed()

resv_name = f"test-reservation-{random.randrange(0, 99999999999)}"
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
    global local_cluster_name, partition_name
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

    # Conf reliant variables (put here to avert --auto-config errors)
    local_cluster_name = atf.get_config_parameter("ClusterName")

    partition_name = atf.default_partition()
    if not partition_name:
        partition_name = "debug"


@pytest.fixture(scope="function")
def slurm(data_parser):
    yield data_parser.slurm


@pytest.fixture(scope="function")
def slurmdb(data_parser):
    yield data_parser.slurmdb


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


@pytest.fixture(scope="function")
def resv_crash(setup):
    """Ensure that slurmrestd is running and reservation is deleted"""

    resv_name = "crash_resv_name"
    yield resv_name

    if not atf.is_slurmrestd_running():
        atf.start_slurmrestd()
        # We have a new port
        atf.properties["openapi_config"].host = atf.properties["slurmrestd_url"]

    atf.run_command(f"scontrol delete reservationname={resv_name}", user="root")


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


@pytest.fixture(scope="function")
def reservation(setup):
    # Ensure that ALL nodes are idle before reserving them (or scontrol may return an error)
    nodes = atf.get_nodes()
    for node in nodes:
        atf.wait_for_node_state(node, "IDLE", fatal=True)

    atf.run_command(
        f"scontrol create reservation starttime=now duration=120 user=root nodes=ALL ReservationName={resv_name}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )

    yield

    atf.run_command(
        f"scontrol delete ReservationName={resv_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
    )


def test_resv(slurm, reservation, admin_level):
    resp = slurm.get_reservation(resv_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.reservations
    for resv in resp.reservations:
        assert resv.name == resv_name

    resp = slurm.get_reservations()
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.reservations

    # Delete reservation
    if atf.get_version("sbin/slurmrestd") >= (25, 5):
        resp = slurm.delete_reservation(resv_name)
        assert not resp.warnings and not resp.errors
        assert resv_name not in [
            r.name for r in slurm.get_reservations().reservations
        ], f"Reservation {resv_name} should be deleted"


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


@pytest.mark.min_data_parser(43, reason="Creating reservations was added in v0.0.43")
@pytest.mark.parametrize(
    "flags",
    [[], ["IGNORE_JOBS"], ["IGNORE_JOBS", "MAGNETIC"]],
)
def test_reservations(data_parser, slurm, flags, admin_level):

    resv_name = "test_resv"
    users = ["root", "atf"]
    duration = data_parser.models.Uint32NoValStruct(number=300, set=True)
    start_time = data_parser.models.Uint64NoValStruct(
        number=int(time.time()) + 60, set=True
    )
    end_time = data_parser.models.Uint64NoValStruct(
        number=start_time.number + duration.number * 60, set=True
    )
    partition = "primary"
    node_list = ["node1", "node7"]

    # Create a reservation
    logging.debug(f"Creating reservation '{resv_name}'...")
    reservation_info = data_parser.models.ReservationDescMsg(
        name=resv_name,
        users=users,
        duration=duration,
        start_time=start_time,
        node_list=node_list,
        partition=partition,
        flags=flags,
    )
    resp = slurm.post_reservations(
        data_parser.models.ReservationModReq(reservations=[reservation_info])
    )
    assert resp.reservations, f"Reservation {resv_name} should be created"
    assert not resp.warnings and not resp.errors

    # Verify the fields of the response
    retrieved_reservation = resp.reservations[0]
    assert (
        retrieved_reservation.name == resv_name
    ), f"Field 'name' should be {resv_name}"
    assert (
        retrieved_reservation.partition == partition
    ), f"Field 'partition' should be {partition}"
    assert (
        retrieved_reservation.node_list == node_list
    ), f"Field 'node_list' should be {node_list}"
    assert retrieved_reservation.users == users, f"Field 'users' should be {users}"
    assert (
        retrieved_reservation.start_time.number == start_time.number
    ), f"Field 'start_time' should be {start_time}"
    assert (
        retrieved_reservation.duration.number == duration.number
    ), f"Field 'duration' should be {duration}"
    assert (
        # SPEC_NODES is automatically added
        set([flag for flag in retrieved_reservation.flags if flag != "SPEC_NODES"])
        == set(flags)
    ), f"Field 'flags' should be {flags}"

    # Verify fields of reservation created
    resp = slurm.get_reservation(resv_name)
    assert len(resp.reservations) == 1, f"Reservation '{resv_name}' should be returned"

    retrieved_reservation = resp.reservations[0]
    assert (
        retrieved_reservation.name == resv_name
    ), f"Field 'name' should be {resv_name}"
    assert (
        retrieved_reservation.partition == partition
    ), f"Field 'partition' should be {partition}"
    assert (
        atf.node_range_to_list(retrieved_reservation.node_list) == node_list
    ), f"Field 'node_list' should be {node_list}"
    assert (
        retrieved_reservation.users.split(",") == users
    ), f"Field 'users' should be {users}"
    assert (
        retrieved_reservation.start_time.number == start_time.number
    ), f"Field 'start_time' should be {start_time}"
    assert (
        retrieved_reservation.end_time.number == end_time.number
    ), f"Field 'end_time' should be {end_time}"
    assert (
        # SPEC_NODES is automatically added
        set([flag for flag in retrieved_reservation.flags if flag != "SPEC_NODES"])
        == set(flags)
    ), f"Field 'flags' should be {flags}"

    # Update reservation
    new_end_time = retrieved_reservation.end_time.number + 300
    new_users = ["root"]
    new_node_list = ["node2"]
    new_start_time = data_parser.models.Uint64NoValStruct(
        number=int(time.time()) + 90, set=True
    )
    new_flags = ["IGNORE_JOBS", "MAGNETIC", "USER_DELETE"]

    update_info = data_parser.models.ReservationDescMsg(
        name=resv_name,
        end_time=data_parser.models.Uint64NoValStruct(set=True, number=new_end_time),
        users=new_users,
        node_list=new_node_list,
        start_time=new_start_time,
        flags=new_flags,
    )
    resp = slurm.post_reservation(update_info)
    assert resp.reservations, "Reservation should be updated"
    assert not resp.warnings and not resp.errors

    # Validate update
    resp = slurm.get_reservation(resv_name)
    assert len(resp.reservations) == 1, f"Reservation '{resv_name}' should be returned"

    updated = resp.reservations[0]

    assert updated.end_time.number == new_end_time
    assert updated.users.split(",") == new_users, f"Field 'users' should be {new_users}"
    assert (
        atf.node_range_to_list(updated.node_list) == new_node_list
    ), f"Field 'node_list' should be {new_node_list}"
    assert (
        updated.start_time.number == new_start_time.number
    ), f"Field 'start_time' should be {new_start_time}"
    assert (
        # SPEC_NODES is automatically added
        set([flag for flag in updated.flags if flag != "SPEC_NODES"])
        == set(new_flags)
    ), f"Field 'flags' should be {flags}"

    # Delete reservation
    resp = slurm.delete_reservation(reservation_name=resv_name)
    assert not resp.warnings and not resp.errors
    assert resv_name not in [
        r.name for r in slurm.get_reservations().reservations
    ], f"Reservation {resv_name} should be deleted"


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


@pytest.mark.min_data_parser(43, reason="Creating reservations was added in v0.0.43")
@pytest.mark.xfail(
    atf.get_version("sbin/slurmrestd") < (25, 5, 1),
    reason="Ticket 23038 (!1574): slurmrestd - Fix crash for /reservations endpoint when a valid reservation_desc_msg body without node_list string array is submitted.",
)
def test_resv_crash(data_parser, slurm, admin_level, resv_crash):
    """Check for xfree crash (bug 23038)"""

    # Don't overlap with other resv in case of restd crash/restart
    resv_name = resv_crash
    users = ["root", "atf"]
    duration = data_parser.models.Uint32NoValStruct(number=1, set=True)
    start_time = data_parser.models.Uint64NoValStruct(
        number=int(time.time()) + 10000000,
        set=True,
    )
    partition = "primary"

    # Create a reservation with empty node_list
    reservation_info = data_parser.models.ReservationDescMsg(
        name=resv_name,
        users=users,
        duration=duration,
        start_time=start_time,
        partition=partition,
        node_list=[],
    )
    # Exception means restd crashed
    resp = slurm.post_reservations(
        data_parser.models.ReservationModReq(reservations=[reservation_info])
    )
    assert (
        not resp.warnings and not resp.errors
    ), "We should be able to get the server response from this message"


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
