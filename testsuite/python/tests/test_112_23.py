############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test slurmrestd signal flag routing, array tasks and job lists.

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
    atf.require_nodes(5)

    # Only backfill starts hetjobs
    atf.require_config_parameter("SchedulerType", "sched/backfill")
    atf.require_config_parameter_includes("SchedulerParameters", ("bf_interval", 1))

    # Either one makes a request on one het component apply to all of them
    atf.require_config_parameter_excludes("SchedulerParameters", "whole_hetjob")
    atf.require_config_parameter_excludes("SchedulerParameters", "whole_pack")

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


def _submit_array_job_via_rest(script, array_spec="1-3"):
    """Submit an array job via REST API. Returns (array_job_id, [task_job_ids]).

    Waits for the array job to start running before resolving task IDs,
    since PENDING array tasks share a single job ID.
    """
    array_job_id = _submit_job_via_rest(script, name="array_test", array=array_spec)

    atf.wait_for_job_state(array_job_id, "RUNNING", fatal=True)

    parts = array_spec.split("-")
    start, end = int(parts[0]), int(parts[1])

    task_job_ids = []
    for task_id in range(start, end + 1):
        task_job_id = atf.get_job_id_from_array_task(array_job_id, task_id, fatal=True)
        task_job_ids.append(task_job_id)

    return array_job_id, task_job_ids


def _submit_het_job_via_rest(script, num_components=3):
    """Submit a het job via REST API. Returns (het_job_id, [component_ids])."""

    het_job_id = _post_job_submit(
        script, [{"name": f"het_comp_{i}"} for i in range(num_components)]
    )
    component_ids = atf.range_to_list(atf.get_job_parameter(het_job_id, "HetJobIdSet"))
    assert (
        len(component_ids) == num_components
    ), f"Expected {num_components} het components, got {component_ids}"
    return het_job_id, component_ids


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


def _wait_for_script_start(job_id):
    """Waits for a batch script that begins with touch started_$SLURM_JOB_ID
    to start. A job is RUNNING before its batch script has started, and a
    signal sent in between is lost."""

    atf.wait_for_file(f"started_{job_id}", fatal=True)


@pytest.mark.parametrize(
    "endpoint,flags,expect_terminated",
    [
        pytest.param("batch", None, False, id="batch_endpoint-no_flags"),
        pytest.param("batch", ["BATCH_JOB"], True, id="batch_endpoint-BATCH_JOB"),
        pytest.param("batch", ["FULL_JOB"], True, id="batch_endpoint-FULL_JOB"),
        pytest.param("single", ["BATCH_JOB"], True, id="single_endpoint-BATCH_JOB"),
        pytest.param("single", ["FULL_JOB"], True, id="single_endpoint-FULL_JOB"),
    ],
)
def test_signal_flag_defaults(endpoint, flags, expect_terminated):
    """Test that signal flags route to the correct target via REST endpoints.

    Uses a batch-only job (no srun steps) with SIGTERM, so only a flag that
    reaches the batch script can end the job. Per scancel.1, BATCH_JOB and
    FULL_JOB both reach it, and with no flags set only steps are signaled, of
    which this job has none.

    SIGSTOP is not usable here: slurmctld reports the job STOPPED even when no
    step was signaled.

    Ticket 20622: Test signaling through slurmrestd DELETE endpoints.
    """

    # Batch-only job: no srun, just sleep. No steps exist to signal.
    script = "#!/bin/bash\ntouch started_$SLURM_JOB_ID\nsleep infinity"
    job_id = _submit_job_via_rest(script, name="flag_routing")
    _wait_for_script_start(job_id)

    # Send SIGTERM with the test's endpoint and flags
    response = _send_signal_via_rest(job_id, "SIGTERM", endpoint, flags)
    _assert_signal_accepted(response)

    if expect_terminated:
        assert atf.wait_for_job_state(job_id, "DONE"), (
            f"Job should end with endpoint={endpoint}, flags={flags} "
            f"because the flag targets the batch script"
        )
    else:
        # Bounded negative wait: give a delivered signal time to land before
        # concluding that the job was left alone.
        assert not atf.wait_for_job_state(job_id, "DONE", timeout=10, xfail=True), (
            f"Job should still be RUNNING with endpoint={endpoint}, "
            f"flags={flags} because there is no step to signal"
        )


@pytest.mark.parametrize("job_type", ["regular", "array_task"])
@pytest.mark.parametrize("endpoint", ["batch", "single"])
def test_signal_matrix(job_type, endpoint):
    """Test SIGSTOP, SIGCONT and SIGTERM to a regular job or one array task.

    The STOPPED and RUNNING checks read the job state slurmctld reports, which
    it sets even when no process was stopped, so they show that the request
    reached the target job, not that its processes were stopped. SIGTERM
    ending the target shows delivery. An array task's siblings must keep
    running throughout; a regular job has none. Which processes each flag
    reaches is covered by test_signal_reaches_documented_processes in
    test_112_10.

    Ticket 20622: Test signaling through slurmrestd DELETE endpoints.
    """

    flags = ["FULL_JOB"]

    # No srun: FULL_JOB also stops an srun that is still launching its step, and
    # then SIGCONT can wait up to 2 minutes for that step before it resumes srun.
    # test_107_8 covers stopping and resuming the steps.
    script = "#!/bin/bash\ntouch started_$SLURM_JOB_ID\nsleep infinity"

    if job_type == "regular":
        job_id = _submit_job_via_rest(script, name="signal_matrix")
        target_id = job_id
        sibling_ids = []
    else:  # array_task
        array_job_id, task_ids = _submit_array_job_via_rest(script)
        target_id = task_ids[1]  # task 2
        sibling_ids = [task_ids[0], task_ids[2]]  # tasks 1 and 3

    # Wait for all jobs to be running (preconditions)
    all_ids = [target_id] + sibling_ids
    for jid in all_ids:
        atf.wait_for_job_state(jid, "RUNNING", fatal=True)
    _wait_for_script_start(target_id)

    # SIGSTOP the target
    response = _send_signal_via_rest(target_id, "SIGSTOP", endpoint, flags)
    _assert_signal_accepted(response)

    assert atf.wait_for_job_state(
        target_id, "STOPPED"
    ), f"Target {target_id} should be STOPPED"

    for sid in sibling_ids:
        state = atf.get_job_parameter(sid, "JobState")
        assert state == "RUNNING", (
            f"Sibling {sid} should still be RUNNING after SIGSTOP on "
            f"{target_id}, but is {state}"
        )

    # SIGCONT the target
    response = _send_signal_via_rest(target_id, "SIGCONT", endpoint, flags)
    _assert_signal_accepted(response)

    assert atf.wait_for_job_state(
        target_id, "RUNNING"
    ), f"Target {target_id} should resume to RUNNING after SIGCONT"

    response = _send_signal_via_rest(target_id, "SIGTERM", endpoint, flags)
    _assert_signal_accepted(response)

    # Neither scancel.1 nor the REST reference documents which terminal state a
    # signaled job ends in, so only assert that it ended
    assert atf.wait_for_job_state(
        target_id, "DONE"
    ), f"Target {target_id} should be terminated after SIGTERM"

    for sid in sibling_ids:
        state = atf.get_job_parameter(sid, "JobState")
        assert state == "RUNNING", (
            f"Sibling {sid} should still be RUNNING after SIGTERM on "
            f"{target_id}, but is {state}"
        )


@pytest.mark.parametrize("endpoint", ["batch", "single"])
def test_signal_array_task_by_array_syntax(endpoint):
    """Test that the jobid_taskid form signals only that array task.

    scancel.1: "If the job ID of a job array is specified with an array ID
    value then only that job array element will be signaled."

    Ticket 20622: Test signaling through slurmrestd DELETE endpoints.
    """

    script = "#!/bin/bash\ntouch started_$SLURM_JOB_ID\nsrun sleep infinity"
    array_job_id, task_job_ids = _submit_array_job_via_rest(script)
    _wait_for_script_start(task_job_ids[1])

    response = _send_signal_via_rest(
        f"{array_job_id}_2", "SIGTERM", endpoint, ["FULL_JOB"]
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


def test_multiple_job_signals():
    """Test signaling several jobs in one request to the batch endpoint.

    One SIGTERM request lists a regular job and one array task, and must end
    both while the other array task and a het job keep running.

    Ticket 20622: Test signaling through slurmrestd DELETE endpoints.
    """

    script = "#!/bin/bash\ntouch started_$SLURM_JOB_ID\nsrun sleep infinity"
    job_ids = []

    regular_job_id = _submit_job_via_rest(script, name="regular_job")
    job_ids.append(regular_job_id)

    array_job_id, array_task_ids = _submit_array_job_via_rest(script, array_spec="1-2")
    array_task1_id, array_task2_id = array_task_ids
    job_ids.extend(array_task_ids)

    het_job_id, het_comp_ids = _submit_het_job_via_rest(script, num_components=2)
    job_ids.extend(het_comp_ids)

    for jid in job_ids:
        atf.wait_for_job_state(jid, "RUNNING", fatal=True)
    for jid in (regular_job_id, array_task1_id):
        _wait_for_script_start(jid)

    # Terminate a subset in a single request: regular job and array task 1
    response = _send_signal_via_rest(
        [regular_job_id, array_task1_id], "SIGTERM", "batch", ["FULL_JOB"]
    )
    _assert_signal_accepted(response)

    assert atf.wait_for_job_state(
        regular_job_id, "DONE"
    ), f"Regular job {regular_job_id} should have ended"
    assert atf.wait_for_job_state(
        array_task1_id, "DONE"
    ), f"Array task 1 {array_task1_id} should have ended"

    # Verify untouched jobs are still running
    assert atf.wait_for_job_state(
        array_task2_id, "RUNNING"
    ), f"Array task 2 {array_task2_id} should still be RUNNING"
    assert atf.wait_for_job_state(
        het_comp_ids[0], "RUNNING"
    ), f"Het comp 0 {het_comp_ids[0]} should still be RUNNING"
    assert atf.wait_for_job_state(
        het_comp_ids[1], "RUNNING"
    ), f"Het comp 1 {het_comp_ids[1]} should still be RUNNING"
