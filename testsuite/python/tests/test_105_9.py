############################################################################
# Copyright (C) SchedMD LLC.
############################################################################
"""
Expedited requeue (--requeue=expedite) — expected behavior per SOW.

Requirements (SOW):
- Job success (exit 0): job completes; no requeue or epilog check.
- Job failure (non-zero exit): allocated resources remain reserved until
  Epilog has completed on all nodes (SOW 2a).
- Epilog indicates one or more nodes have a hardware failure (epilog
  non-zero or node down): job presumed failed due to hardware and gets
  expedited requeue scheduling (SOW 2b).
- All Epilogs indicate healthy nodes: job presumed failed due to
  job-specific problems; no expedited requeue; all resources released
  (SOW 2c).
- Expedited requeue jobs: effective infinite priority; time limit
  recalculated (original minus prior run plus slack); not blocked by
  accounting limits (SOW 3).
- No cred_expire delay before relaunch; SLUID tracks invocations (SOW 1).

Tested in this file:
- Job success (exit 0): job completes, no requeue.
- Job failure, all epilogs succeed: job requeued in REQUEUE_HOLD, resources released.
- Job failure, at least one epilog fails: expedited requeue, node drained.
- Job success, epilog fails: node drained; job completes (no requeue criteria set, so no requeue).
- Node failure during job: expedited requeue, allocation cleared.
- Job failure with expedited_requeue_node_fail_only: no requeue, job fails.
- Node failure with expedited_requeue_node_fail_only: expedited requeue.
- Job and epilog failure with expedited_requeue_node_fail_only: no requeue, job fails, node drained.
- Prolog failure with expedited_requeue_node_fail_only: job requeued, node drained.

Untested (not covered by this file):
- Resources kept idle until epilog completes (SOW 2a); no assertion.
- Expedited requeue disabled (enable_expedited_requeue off); submit rejected.
- SOW item 3: infinite priority, time limit recalculation, accounting bypass.
- Multi-node job with partial epilog failure (some nodes fail, some succeed).
- Node down or timeout while waiting for epilog complete.
- Requeue delay removed (no cred_expire wait before relaunch).
"""
import pytest

import atf

pytestmark = pytest.mark.slow


# Setup
@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_version(
        (25, 11),
        component="bin/sbatch",
        reason="The --requeue=expedite option was added in 25.11",
    )
    atf.require_auto_config("wants to set and unset Epilog")
    atf.require_config_parameter_includes(
        "SlurmctldParameters", "enable_expedited_requeue"
    )
    atf.require_slurm_running()


@pytest.fixture(scope="function")
def node(setup):
    yield next(iter(atf.nodes))


@pytest.fixture(scope="function", autouse=True)
def resume_node(setup, node):
    yield
    atf.run_command(
        f"scontrol update nodename={node} state=RESUME",
        user=atf.properties["slurm-user"],
        quiet=True,
    )
    atf.wait_for_node_state(node, "IDLE", fatal=True)


@pytest.mark.xfail(
    atf.get_version() < (25, 11, 3),
    reason="Ticket 24564: Expedite requeue was transitioning jobs to REQUEUE_HOLD on success",
)
def test_expedited_requeue_success():
    """Test that --requeue=expedite does NOT requeue on successful completion."""

    # Submit a job that will succeed
    job_id = atf.submit_job_sbatch(
        '--requeue=expedite --wrap "true"',
        fatal=True,
    )

    # Wait for job to complete
    atf.wait_for_job_state(job_id, "DONE", fatal=True)

    # Verify job completed (not requeued)
    job_state = atf.get_job_parameter(job_id, "JobState")
    assert job_state == "COMPLETED", f"Job should have COMPLETED state, got {job_state}"


def test_expedited_requeue_failure():
    """Test that --requeue=expedite requeues with hold when job fails and all epilogs succeed (job-specific failure)."""

    # Submit a job that will fail (epilogs succeed by default)
    job_id = atf.submit_job_sbatch(
        '--requeue=expedite --wrap "false"',
        fatal=True,
    )

    # Wait for the job to reach REQUEUE_HOLD (job failed, epilogs OK -> not expedited)
    atf.repeat_until(
        lambda: atf.get_job_parameter(job_id, "JobState"),
        lambda state: state == "REQUEUE_HOLD",
    )
    job_state = atf.get_job_parameter(job_id, "JobState")
    assert (
        job_state == "REQUEUE_HOLD"
    ), f"Job should be REQUEUE_HOLD when job fails and all epilogs succeed (no expedited requeue), got {job_state}"

    # Verify ExpeditedRequeue flag is properly set
    expedited_requeue = atf.get_job_parameter(job_id, "ExpeditedRequeue")
    assert (
        expedited_requeue == "Yes"
    ), f"ExpeditedRequeue flag should be set for job {job_id}, got {expedited_requeue}"

    # Verify job was requeued (Restarts > 0 and ExitCode shows failure)
    restart_cnt = atf.get_job_parameter(job_id, "Restarts")
    assert (
        int(restart_cnt) > 0
    ), f"Job should have Restarts > 0 after requeue, got {restart_cnt}"

    exit_code = atf.get_job_parameter(job_id, "ExitCode")
    assert exit_code.startswith(
        "1:"
    ), f"Job should have failed with exit code 1, got {exit_code}"

    # The job's own `false` is not a Slurm failure, so the Slurm return code
    # must stay 0. If SlurmRC ever picks up the exit status here, the two values
    # have been re-conflated (ticket 24195).
    if atf.get_version("bin/scontrol") >= (26, 11):
        rc = atf.get_job_parameter(job_id, "SlurmRC", fatal=True)
        assert (
            str(rc) == "0"
        ), f"A job that exited non-zero on its own must have SlurmRC=0, got {rc}"


@pytest.fixture(scope="function")
def epilog_failure(tmp_path):
    """
    Set Epilog to a failing script
    """
    prev_epilog = atf.get_config_parameter("Epilog")

    epilog = str(tmp_path / "epilog.sh")
    atf.make_bash_script(
        epilog,
        """#!/bin/bash
# Epilog that always fails to simulate failure detection
exit 1
        """,
    )
    atf.set_config_parameter("Epilog", epilog)

    yield

    atf.set_config_parameter("Epilog", prev_epilog)
    atf.run_command(f"rm -f {epilog}", fatal=True)


@pytest.mark.xfail(
    atf.get_version() < (25, 11, 3),
    reason="Ticket 24564: Expedite requeue was transitioning jobs to REQUEUE_HOLD on success",
)
def test_expedited_requeue_epilog_failure(epilog_failure, node):
    """When epilog fails with job exit 0, node is drained; job completes (no requeue criteria, so no requeue)."""

    # Submit a job that succeeds but epilog will fail (run long enough to see RUNNING)
    job_id = atf.submit_job_sbatch(
        f'--requeue=expedite -w {node} --wrap "true"',
        fatal=True,
    )

    # Wait for job to complete (epilog fails, node drains; job completes)
    assert atf.wait_for_job_state(
        job_id, "COMPLETED"
    ), "Job should be COMPLETED even if epilog failed"

    # Epilog failure must drain the node
    assert atf.wait_for_node_state(
        node, "DRAIN"
    ), f"Node {node} should be drained when epilog failed"


def test_expedited_requeue_job_and_epilog_failure(epilog_failure, node):
    """Test that --requeue=expedite does expedited requeue when both job and epilog fail."""

    # Submit a job that fails (non-zero exit) AND epilog will fail (run long enough to see RUNNING)
    job_id = atf.submit_job_sbatch(
        f'--requeue=expedite -w {node} --wrap "false"',
        fatal=True,
    )

    # Expedited requeue: job must NOT be in REQUEUE_HOLD (that would mean epilogs all succeeded)
    assert atf.wait_for_job_state(
        job_id, "EXPEDITING"
    ), "Job should not be REQUEUE_HOLD when epilog failed (expedited requeue expected)"

    # Verify the node is unavailable (epilog failure drains the node).
    # Assert on node state rather than job Reason: Reason only shows "DRAINED"
    # after the scheduler runs; with SchedulerParameters=defer_batch or
    # SlurmctldParameters=enable_rpc_queue the scheduler may not have run yet.
    assert atf.wait_for_node_state(
        node, "DRAIN"
    ), f"Node {node} should be drained when epilog failed"

    # Verify ExpeditedRequeue flag is set
    expedited_requeue = atf.get_job_parameter(job_id, "ExpeditedRequeue")
    assert (
        expedited_requeue == "Yes"
    ), f"ExpeditedRequeue flag should be set for job {job_id}, got {expedited_requeue}"


def test_expedited_requeue_node_failure(node):
    """Test that --requeue=expedite does expedited requeue when node fails during job."""

    # Submit a long-running job with expedited requeue on the specific node
    job_id = atf.submit_job_sbatch(
        f'--requeue=expedite -N1 -w {node} --wrap "sleep 60"',
        fatal=True,
    )

    # Wait for job to start running
    atf.wait_for_job_state(job_id, "RUNNING", fatal=True)

    # Simulate node failure by setting it DOWN (this test brings the node back up in finally)
    atf.run_command(
        f"scontrol update nodename={node} state=DOWN reason=test_node_failure",
        user=atf.properties["slurm-user"],
        fatal=True,
    )

    # Wait for job to be requeued (EXPEDITING) after node DOWN
    assert atf.wait_for_job_state(
        job_id, "EXPEDITING"
    ), "Job should be EXPEDITING when node goes down"

    # Requeued job should lose its node that now is down
    atf.repeat_until(
        lambda: atf.get_job_parameter(job_id, "NodeList"),
        lambda new_node: new_node != node,
    )
    new_node = atf.get_job_parameter(job_id, "NodeList")
    assert new_node != node, f"{node} should be removed from job's NodeList"

    # Verify ExpeditedRequeue flag is set
    expedited_requeue = atf.get_job_parameter(job_id, "ExpeditedRequeue")
    assert (
        expedited_requeue == "Yes"
    ), f"ExpeditedRequeue flag should be set for job {job_id}, got {expedited_requeue}"

    # Verify job was requeued (Restarts > 0)
    restart_cnt = atf.get_job_parameter(job_id, "Restarts")
    assert (
        int(restart_cnt) > 0
    ), f"Job should have Restarts > 0 after node failure, got {restart_cnt}"


@pytest.fixture(scope="function")
def node_fail_only():
    """
    Restrict expedited requeue to node failures
    """
    atf.require_version(
        (26, 11, 2),
        component="sbin/slurmctld",
        reason="Ticket 25840: node_fail_only option added in 26.11.2",
    )
    params = atf.get_config_parameter("SlurmctldParameters")
    atf.set_config_parameter(
        "SlurmctldParameters", f"{params},expedited_requeue_node_fail_only"
    )
    yield
    atf.set_config_parameter("SlurmctldParameters", params)


def test_node_fail_only_job_failure(node_fail_only):
    """Test that a failing job is not requeued with expedited_requeue_node_fail_only."""

    job_id = atf.submit_job_sbatch(
        '--requeue=expedite --wrap "exit 1"',
        fatal=True,
    )
    assert atf.wait_for_job_state(
        job_id, "FAILED"
    ), "Job exiting non-zero must not be requeued with expedited_requeue_node_fail_only"

    restart_cnt = atf.get_job_parameter(job_id, "Restarts", fatal=True)
    assert (
        int(restart_cnt) == 0
    ), f"Job should not have been requeued, got Restarts={restart_cnt}"


def test_node_fail_only_node_failure(node_fail_only, node):
    """Test that node failure is still expedited with expedited_requeue_node_fail_only."""

    job_id = atf.submit_job_sbatch(
        f'--requeue=expedite -N1 -w {node} --wrap "sleep infinity"',
        fatal=True,
    )
    atf.wait_for_job_state(job_id, "RUNNING", fatal=True)
    atf.run_command(
        f"scontrol update nodename={node} state=DOWN reason=test_node_failure",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    assert atf.wait_for_job_state(
        job_id, "EXPEDITING"
    ), "Job should be EXPEDITING when node goes down"
    restart_cnt = atf.get_job_parameter(job_id, "Restarts", fatal=True)
    assert (
        int(restart_cnt) > 0
    ), f"Job should have Restarts > 0 after node failure, got {restart_cnt}"


def test_node_fail_only_job_and_epilog_failure(node_fail_only, epilog_failure, node):
    """Test that a failing job is not requeued with expedited_requeue_node_fail_only
    even if its Epilog also fails; the job ends FAILED and the node is drained."""

    job_id = atf.submit_job_sbatch(
        f'--requeue=expedite -w {node} --wrap "false"',
        fatal=True,
    )
    assert atf.wait_for_job_state(
        job_id, "FAILED"
    ), "Job exiting non-zero must not be requeued with expedited_requeue_node_fail_only even if the Epilog fails"

    restart_cnt = atf.get_job_parameter(job_id, "Restarts", fatal=True)
    assert (
        int(restart_cnt) == 0
    ), f"Job should not have been requeued, got Restarts={restart_cnt}"

    assert atf.wait_for_node_state(
        node, "DRAIN"
    ), f"Node {node} should be drained when epilog failed"


@pytest.fixture(scope="function")
def prolog_failure(tmp_path):
    """
    Set Prolog to a failing script
    """
    prev_prolog = atf.get_config_parameter("Prolog")

    prolog = str(tmp_path / "prolog.sh")
    atf.make_bash_script(
        prolog,
        """#!/bin/bash
exit 1
        """,
    )
    atf.set_config_parameter("Prolog", prolog)
    yield
    atf.set_config_parameter("Prolog", prev_prolog)


def test_node_fail_only_prolog_failure(node_fail_only, prolog_failure, node):
    """Test that a job whose Prolog fails is still requeued with
    expedited_requeue_node_fail_only."""

    job_id = atf.submit_job_sbatch(
        f'--requeue=expedite -w {node} --wrap "true"',
        fatal=True,
    )
    assert atf.wait_for_node_state(
        node, "DRAIN"
    ), f"Node {node} should be drained when its Prolog failed"

    assert atf.repeat_until(
        lambda: int(atf.get_job_parameter(job_id, "Restarts", fatal=True)),
        lambda restart_cnt: restart_cnt > 0,
    ), "Job whose Prolog failed must still be requeued with expedited_requeue_node_fail_only"

    job_state = atf.get_job_parameter(job_id, "JobState")
    assert job_state == "PENDING", f"Requeued job should be PENDING, got {job_state}"
