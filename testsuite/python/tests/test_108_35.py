############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test explicit updates to pending jobs with partition GPU defaults."""

import pytest

import atf

CPU_LOW = 2
CPU_HIGH = 4
MEM_LOW = 100
MEM_HIGH = 200
slurm_user = atf.properties["slurm-user"]


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_version(
        (27, 5),
        reason="MR 4641: Preserve explicit CPUsPerTask updates matching "
        "derived GPU defaults",
    )
    atf.require_config_parameter("SelectType", "select/cons_tres")
    atf.require_config_parameter("SelectTypeParameters", "CR_CPU_Memory")
    atf.require_config_parameter_includes("GresTypes", "gpu")
    atf.require_tty(0)
    atf.require_config_parameter("Name", {"gpu": {"File": "/dev/tty0"}}, source="gres")
    nodes = atf.require_nodes(
        1, [("Gres", "gpu:1"), ("CPUs", CPU_HIGH), ("RealMemory", 1000)]
    )
    atf.require_config_parameter(
        "PartitionName",
        {
            "gpu_low": {
                "Nodes": nodes[0],
                "Default": "YES",
                "State": "UP",
                "DefCpuPerGPU": CPU_LOW,
                "DefMemPerGPU": MEM_LOW,
            },
            "gpu_high": {
                "Nodes": nodes[0],
                "State": "UP",
                "DefCpuPerGPU": CPU_HIGH,
                "DefMemPerGPU": MEM_HIGH,
            },
        },
    )
    atf.require_slurm_running()


def wait_for_parameters(job_id, expected):
    """Wait until scheduling has applied the expected GPU defaults."""
    actual = {}
    for _ in atf.timer():
        job = atf.get_job(job_id)
        actual = {name: job.get(name) for name in expected}
        if actual == expected:
            break
    assert actual == expected, f"Job {job_id} should have {expected}, not {actual}"


@pytest.fixture
def job_id(setup):
    """Keep a GPU job pending while the scheduler derives its defaults."""
    blocker = atf.submit_job_sbatch(
        '--partition=gpu_low --nodes=1 --exclusive --wrap "sleep infinity"',
        fatal=True,
    )
    atf.wait_for_job_state(blocker, "RUNNING", fatal=True)
    job_id = atf.submit_job_sbatch(
        "--partition=gpu_low --nodes=1 --ntasks=1 --gpus-per-task=1 "
        '--wrap "sleep infinity"',
        fatal=True,
    )
    atf.wait_for_job_state(job_id, "PENDING", fatal=True)
    wait_for_parameters(
        job_id,
        {
            "CpusPerTres": f"gpu:{CPU_LOW}",
            "MemPerTres": f"gpu:{MEM_LOW}",
            "CPUs/Task": CPU_LOW,
        },
    )
    return job_id


def move_to_gpu_high(job_id):
    """Move the pending job to the partition with larger GPU defaults."""
    atf.run_command(
        f"scontrol update JobId={job_id} Partition=gpu_high",
        user=slurm_user,
        fatal=True,
    )


def test_gpu_defaults_follow_partition(job_id):
    """Implicit GPU CPU and memory requests follow the partition defaults."""
    move_to_gpu_high(job_id)
    wait_for_parameters(
        job_id,
        {
            "CpusPerTres": f"gpu:{CPU_HIGH}",
            "MemPerTres": f"gpu:{MEM_HIGH}",
            "CPUs/Task": CPU_HIGH,
        },
    )


@pytest.mark.parametrize(
    "cpus_per_task",
    [
        pytest.param(CPU_LOW, id="equal_to_default"),
        pytest.param(CPU_LOW + 1, id="differs_from_default"),
    ],
)
def test_update_cpus_per_task_matches_default(job_id, cpus_per_task):
    """An explicit task CPU count overrides the derived GPU default.

    The equal_to_default case requests the count that DefCpuPerGPU derives,
    so the update must still be kept as an explicit request. The
    differs_from_default case is its control: an explicit count that differs
    from the default.
    """
    atf.run_command(
        f"scontrol update JobId={job_id} CPUsPerTask={cpus_per_task}",
        user=slurm_user,
        fatal=True,
    )
    move_to_gpu_high(job_id)
    wait_for_parameters(
        job_id,
        {"CPUs/Task": cpus_per_task, "MemPerTres": f"gpu:{MEM_HIGH}"},
    )


def test_unrelated_gres_update_keeps_defaults_implicit(job_id):
    """Updating GPU count does not make CPU and memory defaults explicit."""
    atf.run_command(
        f"scontrol update JobId={job_id} TresPerTask=gres/gpu:1",
        user=slurm_user,
        fatal=True,
    )
    move_to_gpu_high(job_id)
    wait_for_parameters(
        job_id,
        {
            "CpusPerTres": f"gpu:{CPU_HIGH}",
            "MemPerTres": f"gpu:{MEM_HIGH}",
            "CPUs/Task": CPU_HIGH,
        },
    )
