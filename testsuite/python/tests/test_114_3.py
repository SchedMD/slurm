############################################################################
# Copyright (C) SchedMD LLC.
############################################################################
# import re
import json

import pytest
import yaml

import atf


# Setup
@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_slurm_running()


def test_json():
    """Verify squeue --json has the correct format and meta data command"""

    expected_command = ["squeue", "--json"]

    output = atf.run_command_output("squeue --json", fatal=True)
    json_data = json.loads(output)
    assert json_data is not None
    if atf.get_version("bin/squeue") >= (26, 5):
        assert json_data["meta"]["command"] == expected_command


@pytest.fixture
def state_filter_jobs():
    pending = atf.submit_job_sbatch("--hold --wrap=true", fatal=True)
    cancelled = atf.submit_job_sbatch("--hold --wrap=true", fatal=True)
    atf.cancel_jobs([cancelled])
    atf.wait_for_job_state(cancelled, "CANCELLED", fatal=True)
    return {"pending": pending, "cancelled": cancelled}


@pytest.mark.parametrize("output_format", ["json", "yaml"])
@pytest.mark.parametrize("only_state", [False, True])
@pytest.mark.parametrize(
    "states, expected_states",
    [
        (None, ["pending"]),
        ("all", ["pending", "cancelled"]),
        ("pending", ["pending"]),
        ("cancelled", ["cancelled"]),
        ("running", []),
        ("pending,cancelled", ["pending", "cancelled"]),
        ("completed", []),
    ],
)
def test_structured_state_filter(
    state_filter_jobs, output_format, only_state, states, expected_states
):
    """Apply the same state filters with full and state-only responses."""
    job_ids = ",".join(str(job_id) for job_id in state_filter_jobs.values())
    command = f"squeue --{output_format} --jobs={job_ids}"
    if only_state:
        command += " --only-job-state"
    if states:
        command += f" --states={states}"
    output = atf.run_command_output(command, fatal=True)
    load = json.loads if output_format == "json" else yaml.safe_load
    data = load(output)
    expected = sorted(state_filter_jobs[state] for state in expected_states)
    assert sorted(int(job["job_id"]) for job in data["jobs"]) == expected


@pytest.mark.parametrize("output_format", ["json", "yaml"])
@pytest.mark.parametrize("states", ["pending", "all"])
def test_structured_state_filter_array(output_format, states):
    """Preserve or discard array records while retaining a later scalar job."""
    array_id = atf.submit_job_sbatch("--array=1-3 --hold --wrap=true", fatal=True)
    pending = atf.submit_job_sbatch("--hold --wrap=true", fatal=True)
    atf.cancel_jobs([array_id])
    atf.wait_for_job_state(array_id, "CANCELLED", fatal=True)
    output = atf.run_command_output(
        f"squeue --only-job-state --{output_format} --states={states} "
        f"--jobs={array_id},{pending}",
        fatal=True,
    )
    load = json.loads if output_format == "json" else yaml.safe_load
    jobs = load(output)["jobs"]
    expected = [str(pending)]
    if states == "all":
        expected.extend(f"{array_id}_{task}" for task in range(1, 4))
    assert sorted(str(job["job_id"]) for job in jobs) == sorted(expected)
