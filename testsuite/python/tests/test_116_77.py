############################################################################
# Copyright (C) SchedMD LLC.
############################################################################
"""Test how pending jobs delay the start time that --test-only reports.

The estimate adds the CPU time of each pending job of the same partition with
an equal or higher priority. A job counts as whole nodes only if other jobs
cannot use the rest of its nodes.
"""

import re
from datetime import datetime

import pytest

import atf

node_count = 2
node_cpus = 8
pending_jobs = 4
time_limit = 60

shared_partition = "test_116_77_shared"
exclusive_partition = "test_116_77_exclusive"


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_auto_config("needs all the nodes and its own partitions")
    atf.require_version(
        (27, 5),
        "sbin/slurmctld",
        reason="--test-only counts all pending jobs as whole nodes before 27.05",
    )
    atf.require_config_parameter("SelectType", "select/cons_tres")
    atf.require_config_parameter("SelectTypeParameters", "CR_CPU")
    atf.require_config_parameter("PriorityType", "priority/basic")
    nodes = atf.require_nodes(node_count, [("CPUs", node_cpus)])[:node_count]
    atf.require_slurm_running()

    for partition in (
        f"{shared_partition} OverSubscribe=NO",
        f"{exclusive_partition} OverSubscribe=EXCLUSIVE",
    ):
        atf.run_command(
            f"scontrol create PartitionName={partition} Nodes={','.join(nodes)}",
            user=atf.properties["slurm-user"],
            fatal=True,
        )


@pytest.fixture(autouse=True)
def cancel_jobs():
    yield
    atf.cancel_all_jobs(fatal=True)


def estimated_start(partition):
    output = atf.run_command_error(
        f"sbatch --test-only -p {partition} -n1 -t1 --wrap true", fatal=True
    )
    match = re.search(r"to start at (\S+)", output)
    assert match, f"Expected --test-only to report a start time: {output}"
    return datetime.fromisoformat(match.group(1))


@pytest.mark.parametrize(
    "partition,job_args,cpus_per_job",
    [
        (shared_partition, "-n2", 2),
        (shared_partition, "-N2 --mincpus=3", 6),
        (shared_partition, "-n2 --exclusive", node_cpus),
        (exclusive_partition, "-n2", node_cpus),
        (exclusive_partition, "-n2 --oversubscribe", node_cpus),
    ],
)
def test_pending_jobs_delay(partition, job_args, cpus_per_job):
    """Verify the delay that pending jobs add to the estimated start time."""

    # Fill the nodes, so that the other jobs stay pending
    running_job = atf.submit_job_sbatch(
        f"-p {partition} -N{node_count} --exclusive -t1-0 -o /dev/null"
        " --wrap 'sleep infinity'",
        fatal=True,
    )
    atf.wait_for_job_state(running_job, "RUNNING", fatal=True)
    start_empty_queue = estimated_start(partition)

    for _ in range(pending_jobs):
        job_id = atf.submit_job_sbatch(
            f"-p {partition} {job_args} -t{time_limit} -o /dev/null --wrap true",
            fatal=True,
        )
        atf.wait_for_job_state(job_id, "PENDING", fatal=True)

    delay = (estimated_start(partition) - start_empty_queue).total_seconds()
    cpu_seconds = pending_jobs * cpus_per_job * time_limit * 60
    assert delay == pytest.approx(cpu_seconds / (node_count * node_cpus), abs=5)
