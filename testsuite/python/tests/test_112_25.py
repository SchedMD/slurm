############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test which processes the single-job DELETE endpoint signals, and array tasks.

DELETE /slurm/<data_parser>/job/{job_id} (the single-job endpoint) and
DELETE /slurm/<data_parser>/jobs (the batch endpoint) take the same flag enum,
and scancel.1 documents what the corresponding options do:
- FULL_JOB "also signals the batch script and its children processes", and
  "srun steps are also children of the batch step, so steps are also
  signaled" (scancel --full).
- BATCH_JOB "signals only the batch step, but not any other steps", and
  "children of the batch step are not signaled" (scancel --batch).
- With neither flag set, "all job steps will be signaled, but the batch
  script itself will not be signaled" (scancel.1 ARGUMENTS). The enum spells
  this flag FULL_STEPS_ONLY.
- "By default, signals other than SIGKILL are not sent to the batch step."

The batch endpoint documents its flags field as "Filter jobs according to
flags", while the single-job endpoint calls the same enum "Signalling flags".
The tests use it for signalling on both endpoints, which is what it does.
"""

import os

import pytest
import requests

import atf

pytestmark = pytest.mark.slow

# The DELETE endpoints and their flags are the same in every supported
# data_parser, so test them all, all loaded by the same slurmrestd
data_parsers = atf.get_supported_data_parsers()


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt")
    atf.require_slurmrestd("slurmctld", data_parsers)
    # The array tasks have to run at the same time
    atf.require_nodes(3)
    atf.require_slurm_running()


def _rest_url(data_parser, path):
    return f"{atf.properties['slurmrestd_url']}/slurm/{data_parser.name}/{path}"


def _post_job_submit(data_parser, script, components):
    """Submit a job via slurmrestd. components holds the extra fields of each
    job description, and a het job has more than one. Returns the job id."""

    job_descs = [
        {
            "environment": [f"PATH=/bin:/usr/bin:{atf.properties['slurm-bin-dir']}"],
            "current_working_directory": os.getcwd(),
            "time_limit": {"number": 5, "set": True},
            **job_fields,
        }
        for job_fields in components
    ]
    request = {"script": script}
    if len(job_descs) == 1:
        request["job"] = job_descs[0]
    else:
        request["jobs"] = job_descs

    response = requests.post(
        _rest_url(data_parser, "job/submit"),
        headers=atf.properties["slurmrestd-headers"],
        json=request,
        timeout=30,
    )
    assert response.status_code == 200, f"Job submission failed: {response.text}"
    job_id = int(response.json().get("job_id") or 0)
    assert job_id, "Job submission should return a valid JobID"
    atf.properties["submitted-jobs"].append(job_id)
    return job_id


def _submit_job_via_rest(data_parser, script, **job_fields):
    """Submit a batch job via REST API. Returns job_id (int)."""

    return _post_job_submit(data_parser, script, [job_fields])


def _submit_array_job_via_rest(data_parser, script, array_spec="1-3"):
    """Submit an array job via REST API. Returns (array_job_id, [task_job_ids]).

    Waits for the array job to start running before resolving task IDs,
    since PENDING array tasks share a single job ID.
    """
    array_job_id = _submit_job_via_rest(
        data_parser, script, name="array_test", array=array_spec
    )

    atf.wait_for_job_state(array_job_id, "RUNNING", fatal=True)

    parts = array_spec.split("-")
    start, end = int(parts[0]), int(parts[1])

    task_job_ids = []
    for task_id in range(start, end + 1):
        task_job_id = atf.get_job_id_from_array_task(array_job_id, task_id, fatal=True)
        task_job_ids.append(task_job_id)

    return array_job_id, task_job_ids


def _send_signal_via_rest(data_parser, job_ids, signal, endpoint="batch", flags=None):
    """Send a signal through a REST DELETE endpoint.

    job_ids is one job identifier or a list of them; only the batch endpoint
    accepts more than one. flags is a list of flag names for either endpoint,
    but the single-job endpoint takes them as a query parameter and the batch
    endpoint as a field of the request body, so they are serialized
    differently here.
    """

    if not isinstance(job_ids, list):
        job_ids = [job_ids]

    if endpoint == "single":
        assert len(job_ids) == 1, "The single-job endpoint takes one job"
        params = {"signal": signal}
        if flags is not None:
            params["flags"] = ",".join(flags)
        return requests.delete(
            _rest_url(data_parser, f"job/{job_ids[0]}"),
            headers=atf.properties["slurmrestd-headers"],
            params=params,
            timeout=30,
        )

    body = {"jobs": [str(job_id) for job_id in job_ids], "signal": signal}
    if flags is not None:
        body["flags"] = flags
    return requests.delete(
        _rest_url(data_parser, "jobs"),
        headers=atf.properties["slurmrestd-headers"],
        json=body,
        timeout=30,
    )


def _assert_signal_accepted(response):
    """Assert that a DELETE signal request was accepted for every job.

    Neither endpoint reports a per-job failure in errors. A rejected job is
    reported in status with a non-zero error code, so asserting on errors
    alone also passes when the signal was never delivered.
    """

    assert response.status_code == 200, f"Signal request failed: {response.text}"
    resp = response.json()
    assert not resp.get("errors"), f"Signal request failed: {resp['errors']}"

    rejected = [s["error"] for s in resp.get("status", []) if s["error"]["code"] != 0]
    assert not rejected, f"Signal was rejected for a job: {rejected}"


def _wait_for_step_start(marker):
    """Waits for a step task that runs touch <marker> before it starts its
    workload. slurmctld reports a step RUNNING before its tasks have started,
    and a signal for the steps sent in between is lost."""

    atf.wait_for_file(marker, fatal=True)


def _wait_for_script_start(job_id):
    """Waits for a batch script that begins with touch started_$SLURM_JOB_ID
    to start. A job is RUNNING before its batch script has started, and a
    signal sent in between is lost."""

    atf.wait_for_file(f"started_{job_id}", fatal=True)


def _signal_receipt_script():
    """Returns a batch script whose batch step records that it received
    SIGTERM, and which keeps a job step running so the two can be told apart."""

    return (
        "#!/bin/bash\n"
        "trap 'echo signaled >> receipt_$SLURM_JOB_ID' TERM\n"
        "srun bash -c 'touch step_$SLURM_JOB_ID; exec sleep infinity' &\n"
        "while true; do sleep 1; done\n"
    )


def _batch_script_was_signaled(receipt_file, timeout=atf.default_polling_timeout):
    """Returns whether the batch script recorded receipt of the signal."""

    for t in atf.timer(timeout=timeout):
        if os.path.isfile(receipt_file):
            return True

    return False


def _step_was_signaled(job_id, timeout=atf.default_polling_timeout):
    """Returns whether the job step ended, which is what happens to a step
    that is signaled and does not happen to one that is left alone."""

    for t in atf.timer(timeout=timeout):
        if f"{job_id}.0" not in atf.get_steps(job_id, quiet=True, fatal=True):
            return True

    return False


@pytest.mark.parametrize(
    "endpoint,flags,expect_script_signaled,expect_step_signaled",
    [
        pytest.param("single", ["FULL_JOB"], True, True, id="single-FULL_JOB"),
        pytest.param("single", ["BATCH_JOB"], True, False, id="single-BATCH_JOB"),
        pytest.param(
            "single", ["FULL_STEPS_ONLY"], False, True, id="single-FULL_STEPS_ONLY"
        ),
    ],
)
def test_signal_reaches_documented_processes(
    data_parser, endpoint, flags, expect_script_signaled, expect_step_signaled
):
    """Test that each flag signals the set of processes scancel.1 documents.

    FULL_JOB signals the batch script and its children, so the step is
    signaled too. BATCH_JOB signals only the batch step, so the step is left
    running. Job state cannot tell the two apart, since a signal that ends the
    step ends the job either way.

    Ticket 20622: Test signaling through slurmrestd DELETE endpoints.
    """

    job_id = _submit_job_via_rest(
        data_parser, _signal_receipt_script(), name="receipts"
    )

    _wait_for_step_start(f"step_{job_id}")

    response = _send_signal_via_rest(data_parser, job_id, "SIGTERM", endpoint, flags)
    _assert_signal_accepted(response)

    # Wait out the process that is documented to be signaled, then check the
    # other one, which by that point has either been signaled or not
    receipt_file = f"receipt_{job_id}"
    if expect_script_signaled:
        script_signaled = _batch_script_was_signaled(receipt_file)
        step_signaled = _step_was_signaled(job_id, timeout=5)
    else:
        step_signaled = _step_was_signaled(job_id)
        script_signaled = _batch_script_was_signaled(receipt_file, timeout=5)

    # This job ignores SIGTERM so that both can be observed, so it has to be
    # killed before anything can fail, without waiting out KillWait
    atf.run_command(f"scancel --signal=KILL --batch {job_id}", fatal=True)
    atf.wait_for_job_state(job_id, "DONE", fatal=True)

    assert script_signaled == expect_script_signaled, (
        f"With endpoint={endpoint} flags={flags}, scancel.1 documents that the "
        f"batch script signaled is {expect_script_signaled}"
    )
    assert step_signaled == expect_step_signaled, (
        f"With endpoint={endpoint} flags={flags}, scancel.1 documents that the "
        f"step signaled is {expect_step_signaled}"
    )


@pytest.mark.parametrize("endpoint", ["batch", "single"])
def test_signal_array_task_by_array_syntax(data_parser, endpoint):
    """Test that the jobid_taskid form signals only that array task.

    scancel.1: "If the job ID of a job array is specified with an array ID
    value then only that job array element will be signaled."

    Ticket 20622: Test signaling through slurmrestd DELETE endpoints.
    """

    script = "#!/bin/bash\ntouch started_$SLURM_JOB_ID\nsrun sleep infinity"
    array_job_id, task_job_ids = _submit_array_job_via_rest(data_parser, script)
    _wait_for_script_start(task_job_ids[1])

    response = _send_signal_via_rest(
        data_parser, f"{array_job_id}_2", "SIGTERM", endpoint, ["FULL_JOB"]
    )
    _assert_signal_accepted(response)

    assert atf.wait_for_job_state(
        task_job_ids[1], "DONE"
    ), f"Task 2 ({task_job_ids[1]}) should end when addressed as {array_job_id}_2"

    for task_job_id in (task_job_ids[0], task_job_ids[2]):
        state = atf.get_job_parameter(task_job_id, "JobState")
        assert (
            state == "RUNNING"
        ), f"Task {task_job_id} should be untouched by {array_job_id}_2, is {state}"
