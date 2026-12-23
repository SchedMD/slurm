############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test signaling hetjobs through the slurmrestd DELETE endpoints.

DELETE /slurm/<data_parser>/job/{job_id} (the single-job endpoint) and
DELETE /slurm/<data_parser>/jobs (the batch endpoint) take the same flag enum.

heterogeneous_jobs.shtml documents that a request to signal the hetjob
leader applies to all of its components, and one to a component other than
the leader only to that component.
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
    atf.require_nodes(5)

    # Only backfill starts hetjobs
    atf.require_config_parameter("SchedulerType", "sched/backfill")
    atf.require_config_parameter_includes("SchedulerParameters", ("bf_interval", 1))

    # Either one makes a request on one het component apply to all of them
    atf.require_config_parameter_excludes("SchedulerParameters", "whole_hetjob")
    atf.require_config_parameter_excludes("SchedulerParameters", "whole_pack")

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


def _submit_het_job_via_rest(data_parser, script, num_components=3):
    """Submit a het job via REST API. Returns (het_job_id, [component_ids])."""

    het_job_id = _post_job_submit(
        data_parser, script, [{"name": f"het_comp_{i}"} for i in range(num_components)]
    )
    component_ids = atf.range_to_list(atf.get_job_parameter(het_job_id, "HetJobIdSet"))
    assert (
        len(component_ids) == num_components
    ), f"Expected {num_components} het components, got {component_ids}"
    return het_job_id, component_ids


def _submit_het_job_with_steps(data_parser):
    """Submit a het job in which every component runs a step of its own, and
    wait for all of the steps to run. Returns the component ids."""

    script = (
        "#!/bin/bash\n"
        "for group in 0 1 2; do\n"
        '    srun --het-group=$group bash -c "touch step_$group; exec sleep infinity" &\n'
        "done\n"
        "while true; do sleep 1; done\n"
    )
    het_job_id, component_ids = _submit_het_job_via_rest(data_parser, script)

    for group in range(len(component_ids)):
        _wait_for_step_start(f"step_{group}")

    return component_ids


@pytest.mark.parametrize("endpoint", ["batch", "single"])
def test_signal_het_leader_reaches_all_components(data_parser, endpoint):
    """Test that signaling the het job leader is applied to every component.

    heterogeneous_jobs.shtml: "A request to cancel or otherwise signal a
    heterogeneous job leader will be applied to all components."

    Every component runs a step of its own and only steps are signaled, so the
    leader's batch script keeps all the components running, and a component's
    step can only end if the signal was applied to that component.

    Ticket 20622: Test signaling through slurmrestd DELETE endpoints.
    """

    component_ids = _submit_het_job_with_steps(data_parser)

    response = _send_signal_via_rest(
        data_parser, component_ids[0], "SIGTERM", endpoint, ["FULL_STEPS_ONLY"]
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
def test_cancel_het_component_alone(data_parser, endpoint):
    """Test that cancelling a het component other than the leader cancels
    only that component.

    heterogeneous_jobs.shtml: "By default a request to cancel, hold or release
    a job ID that is not the het_job_id, but that of a job component will only
    operate that one component of the heterogeneous job."

    Ticket 20622: Test signaling through slurmrestd DELETE endpoints.
    """

    component_ids = _submit_het_job_with_steps(data_parser)

    response = _send_signal_via_rest(data_parser, component_ids[1], "SIGKILL", endpoint)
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
