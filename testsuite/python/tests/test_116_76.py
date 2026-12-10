############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Tests for srun --test-only across a partition list (ticket 24784).

slurmctld could crash with SIGFPE/divide-by-zero while handling
REQUEST_JOB_WILL_RUN (e.g. srun --test-only) when a job targets multiple
partitions and the first candidate partition provides no resources. The
will-run path now skips candidate partitions with no nodes and reports the
job in a usable partition; if no listed partition can provide resources the
request is rejected with a partition configuration error.

Covers the new-job will-run path, the existing-job --test-only --jobid
path (restored in 26.05), and the all-empty partition list error path.
"""

import re

import pytest

import atf

# A skip, not an xfail: on an unfixed controller the request crashes slurmctld.
pytestmark = pytest.mark.skipif(
    atf.get_version("sbin/slurmctld") < (25, 11, 7)
    or (26, 5) <= atf.get_version("sbin/slurmctld") < (26, 5, 2),
    reason="Ticket 24784: will-run empty-partition crash fixed in 25.11.7 and 26.05.2",
)


empty_partition = "test_116_76_empty"
valid_partition = "test_116_76_valid"
all_empty_partitions = ("test_116_76_empty1", "test_116_76_empty2")


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_slurm_running()

    # State=DOWN keeps EnforcePartLimits from rejecting the empty partitions at
    # submission. Higher PriorityTier is evaluated first, so the empty
    # partition leads.
    partitions = [
        f"{empty_partition} PriorityTier=2 State=DOWN",
        f"{valid_partition} Nodes=ALL PriorityTier=1",
    ]
    partitions += [f"{partition} State=DOWN" for partition in all_empty_partitions]
    for partition in partitions:
        atf.run_command(
            f"scontrol create PartitionName={partition}",
            fatal=True,
            user=atf.properties["slurm-user"],
        )

    yield

    for partition in (empty_partition, valid_partition, *all_empty_partitions):
        atf.run_command(
            f"scontrol delete PartitionName={partition}",
            quiet=True,
            user=atf.properties["slurm-user"],
        )


def _assert_will_run_on_partition(results, job_id_re, partition):
    combined = results["stderr"] + results["stdout"]

    assert (
        re.search(
            rf"Job {job_id_re} to start at .* in partition {re.escape(partition)}\b",
            combined,
        )
        is not None
    ), f"Expected --test-only to report will-run in partition {partition}"


@pytest.mark.parametrize("empty_first", [True, False])
def test_test_only_skips_empty_partition(empty_first):
    partition_list = (
        f"{empty_partition},{valid_partition}"
        if empty_first
        else f"{valid_partition},{empty_partition}"
    )

    results = atf.run_command(
        f"srun --test-only -p {partition_list} -N1 true",
        fatal=True,
    )

    _assert_will_run_on_partition(results, r"\d+", valid_partition)
    assert atf.is_slurmctld_running(), "slurmctld crashed during --test-only will-run"


@pytest.mark.xfail(
    atf.get_version("bin/srun") < (26, 5),
    reason="MR 3126: srun --test-only --jobid restored in 26.05",
)
def test_test_only_with_jobid_skips_empty_first_partition():
    job_id = atf.submit_job_sbatch(
        f"-N1 -H -p {empty_partition},{valid_partition} --wrap '/bin/true'",
        fatal=True,
    )
    atf.wait_for_job_state(job_id, "PENDING", fatal=True)

    results = atf.run_command(
        f"srun --test-only --jobid={job_id}",
        fatal=True,
    )

    _assert_will_run_on_partition(results, job_id, valid_partition)
    assert atf.is_slurmctld_running(), "slurmctld crashed during --test-only will-run"


def test_test_only_all_empty_partitions_errors():
    # No listed partition can provide resources, so the request must be
    # rejected with a partition configuration error.
    results = atf.run_command(
        f"srun --test-only -p {','.join(all_empty_partitions)} -N1 true",
        xfail=True,
        fatal=True,
    )

    assert (
        atf.is_slurmctld_running()
    ), "slurmctld crashed handling a --test-only request with no usable partitions"
    assert (
        "Requested partition configuration not available now" in results["stderr"]
    ), "Expected --test-only to report that no listed partition can provide resources"
