############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test which processes the slurmrestd DELETE endpoints signal.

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


@pytest.fixture(scope="module", autouse=True)
def setup():
    global data_parser

    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt")
    atf.require_slurmrestd("slurmctld", None)
    atf.require_slurm_running()

    # The DELETE endpoints and their flags are the same in every supported
    # data_parser, so use the newest one this slurmrestd serves
    paths = atf.request_slurmrestd("openapi/v3").json()["paths"]
    data_parser = max(
        {path.split("/")[2] for path in paths if path.startswith("/slurm/v")},
        key=lambda version: [int(n) for n in version[1:].split(".")],
    )


def _rest_url(path):
    return f"{atf.properties['slurmrestd_url']}/slurm/{data_parser}/{path}"


def _post_job_submit(script, components):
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
        _rest_url("job/submit"),
        headers=atf.properties["slurmrestd-headers"],
        json=request,
        timeout=30,
    )
    assert response.status_code == 200, f"Job submission failed: {response.text}"
    job_id = int(response.json().get("job_id") or 0)
    assert job_id, "Job submission should return a valid JobID"
    atf.properties["submitted-jobs"].append(job_id)
    return job_id


def _submit_job_via_rest(script, **job_fields):
    """Submit a batch job via REST API. Returns job_id (int)."""

    return _post_job_submit(script, [job_fields])


def _send_signal_via_rest(job_ids, signal, endpoint="batch", flags=None):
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
            _rest_url(f"job/{job_ids[0]}"),
            headers=atf.properties["slurmrestd-headers"],
            params=params,
            timeout=30,
        )

    body = {"jobs": [str(job_id) for job_id in job_ids], "signal": signal}
    if flags is not None:
        body["flags"] = flags
    return requests.delete(
        _rest_url("jobs"),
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
        pytest.param("batch", None, False, True, id="batch-no_flags"),
        pytest.param("batch", ["FULL_JOB"], True, True, id="batch-FULL_JOB"),
        pytest.param("batch", ["BATCH_JOB"], True, False, id="batch-BATCH_JOB"),
        pytest.param("single", ["FULL_JOB"], True, True, id="single-FULL_JOB"),
        pytest.param("single", ["BATCH_JOB"], True, False, id="single-BATCH_JOB"),
        pytest.param(
            "batch", ["FULL_STEPS_ONLY"], False, True, id="batch-FULL_STEPS_ONLY"
        ),
        pytest.param(
            "single", ["FULL_STEPS_ONLY"], False, True, id="single-FULL_STEPS_ONLY"
        ),
    ],
)
def test_signal_reaches_documented_processes(
    endpoint, flags, expect_script_signaled, expect_step_signaled
):
    """Test that each flag signals the set of processes scancel.1 documents.

    FULL_JOB signals the batch script and its children, so the step is
    signaled too. BATCH_JOB signals only the batch step, so the step is left
    running. Job state cannot tell the two apart, since a signal that ends the
    step ends the job either way.

    Ticket 20622: Test signaling through slurmrestd DELETE endpoints.
    """

    job_id = _submit_job_via_rest(_signal_receipt_script(), name="receipts")

    _wait_for_step_start(f"step_{job_id}")

    response = _send_signal_via_rest(job_id, "SIGTERM", endpoint, flags)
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
def test_sigkill_reaches_batch_step_by_default(endpoint):
    """Test that SIGKILL reaches the batch step even with no flags set.

    scancel.1 states that "by default, signals other than SIGKILL are not sent
    to the batch step", making SIGKILL the documented exception. This job has
    no step, so only a signal that reaches the batch step can end it.

    The single-job endpoint sends FULL_JOB when flags is omitted (Issue
    51352), so until that is fixed only the batch endpoint sends no flags.

    Ticket 20622: Test signaling through slurmrestd DELETE endpoints.
    """

    script = "#!/bin/bash\nsleep infinity"
    job_id = _submit_job_via_rest(script, name="sigkill_default")

    atf.wait_for_job_state(job_id, "RUNNING", fatal=True)

    response = _send_signal_via_rest(job_id, "SIGKILL", endpoint)
    _assert_signal_accepted(response)

    assert atf.wait_for_job_state(
        job_id, "CANCELLED"
    ), "SIGKILL should reach the batch step and cancel the job with no flags set"
