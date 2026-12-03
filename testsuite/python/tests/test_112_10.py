############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test signaling jobs through the slurmrestd DELETE endpoints.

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


def _wait_for_step_start(marker):
    """Waits for a step task that runs touch <marker> before it starts its
    workload. slurmctld reports a step RUNNING before its tasks have started,
    and a signal for the steps sent in between is lost."""

    atf.wait_for_file(marker, fatal=True)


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


def _running_steps(job_id):
    """Returns the job's running steps other than its batch and extern steps.

    A het component other than the leader has no batch step, so once its step
    ends it has no steps at all and scontrol show steps fails for it. That is
    why a failed query counts as no running steps here.
    """

    return [
        step_id
        for step_id, step in atf.get_steps(job_id, quiet=True).items()
        if step["State"] == "RUNNING" and not step_id.endswith((".batch", ".extern"))
    ]


def _submit_het_job_with_steps():
    """Submit a het job in which every component runs a step of its own, and
    wait for all of the steps to run. Returns the component ids."""

    script = (
        "#!/bin/bash\n"
        "for group in 0 1 2; do\n"
        '    srun --het-group=$group bash -c "touch step_$group; exec sleep infinity" &\n'
        "done\n"
        "while true; do sleep 1; done\n"
    )
    het_job_id, component_ids = _submit_het_job_via_rest(script)

    for group in range(len(component_ids)):
        _wait_for_step_start(f"step_{group}")

    return component_ids


@pytest.mark.parametrize("endpoint", ["batch", "single"])
def test_signal_het_leader_reaches_all_components(endpoint):
    """Test that signaling the het job leader is applied to every component.

    heterogeneous_jobs.shtml: "A request to cancel or otherwise signal a
    heterogeneous job leader will be applied to all components."

    Every component runs a step of its own and only steps are signaled, so the
    leader's batch script keeps all the components running, and a component's
    step can only end if the signal was applied to that component.

    Ticket 20622: Test signaling through slurmrestd DELETE endpoints.
    """

    component_ids = _submit_het_job_with_steps()

    response = _send_signal_via_rest(
        component_ids[0], "SIGTERM", endpoint, ["FULL_STEPS_ONLY"]
    )
    _assert_signal_accepted(response)

    for component_id in component_ids:
        for t in atf.timer():
            steps = _running_steps(component_id)
            if not steps:
                break
        assert (
            not steps
        ), f"Component {component_id} steps {steps} should end after the leader was sent SIGTERM"

    for component_id in component_ids:
        assert (
            atf.get_job_parameter(component_id, "JobState") == "RUNNING"
        ), f"Component {component_id} should keep running, as only steps were signaled"


@pytest.mark.parametrize("endpoint", ["batch", "single"])
def test_cancel_het_component_alone(endpoint):
    """Test that cancelling a het component other than the leader cancels
    only that component.

    heterogeneous_jobs.shtml: "By default a request to cancel, hold or release
    a job ID that is not the het_job_id, but that of a job component will only
    operate that one component of the heterogeneous job."

    Ticket 20622: Test signaling through slurmrestd DELETE endpoints.
    """

    component_ids = _submit_het_job_with_steps()

    response = _send_signal_via_rest(component_ids[1], "SIGKILL", endpoint)
    _assert_signal_accepted(response)

    assert atf.wait_for_job_state(
        component_ids[1], "CANCELLED"
    ), f"Component {component_ids[1]} should be cancelled when addressed alone"

    # Bounded negative wait: give a cancel that reached every component time
    # to land before concluding that the others were left alone
    for component_id in (component_ids[0], component_ids[2]):
        assert not atf.wait_for_job_state(
            component_id, "DONE", timeout=5, xfail=True
        ), f"Component {component_id} should keep running, only {component_ids[1]} was cancelled"


@pytest.mark.parametrize("job_type", ["regular", "array_task"])
@pytest.mark.parametrize("endpoint", ["batch", "single"])
def test_signal_matrix(job_type, endpoint):
    """Test SIGSTOP, SIGCONT and SIGTERM to a regular job or one array task.

    The STOPPED and RUNNING checks read the job state slurmctld reports, which
    it sets even when no process was stopped, so they show that the request
    reached the target job, not that its processes were stopped. SIGTERM
    ending the target shows delivery. An array task's siblings must keep
    running throughout; a regular job has none. Which processes each flag
    reaches is covered by test_signal_reaches_documented_processes.

    Ticket 20622: Test signaling through slurmrestd DELETE endpoints.
    """

    flags = ["FULL_JOB"]

    script = "#!/bin/bash\ntouch started_$SLURM_JOB_ID\nsrun sleep infinity"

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
