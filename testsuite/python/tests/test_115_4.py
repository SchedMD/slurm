############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test that slurmdbd rewinds hourly_rollup for new or changed job records only."""

import logging
import re
import time

import pytest

import atf

# Enough tasks for a pending array record to survive two splits after the
# first task started: tasks 0 and 1 are cancelled, so tasks 1 and 2 start.
_TASKS = 5

# Remove this when 26.05 is no longer supported.
xfail_t26015 = pytest.mark.xfail(
    (25, 11) <= atf.get_version("sbin/slurmdbd") < (26, 11),
    reason="Ticket 26015: slurmdbd 25.11 to 26.05 rewinds the rollup for "
    "every job start older than the last rollup, re-sent or not",
    raises=AssertionError,
)


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_accounting(modify=True)
    # Each rewind for a new job logs "Need to reroll usage from" at debug.
    atf.require_config_parameter("DebugLevel", "debug", source="slurmdbd")
    # slurmctld re-sends the record of every finished job it still holds
    # when it starts, and each one older than the last rollup rewinds it.
    # A short MinJobAge lets a test wait for the last test's jobs to go.
    atf.require_config_parameter("MinJobAge", 2)
    atf.require_slurm_running()


@pytest.fixture(autouse=True)
def restore_cluster():
    yield

    # A failure while a daemon is stopped would otherwise fail the next test
    # too, and cost the module teardown failed commands and a
    # DAEMONS_NOT_STOPPED error.
    if not atf.cluster_pids("slurmdbd"):
        atf.start_slurmdbd(quiet=True)
    if not atf.is_slurmctld_running(quiet=True):
        atf.start_slurmctld(quiet=True)
    # Each test needs the node to itself, and records of these jobs re-sent
    # by a slurmctld restart would rewind hourly_rollup in the next test.
    atf.cancel_all_jobs(quiet=True)
    for _ in atf.timer(timeout=60):
        if not atf.get_jobs(quiet=True):
            break
    atf.wait_for_dbd_agent_drained()


@pytest.fixture
def hourly_rollup(sql_statement_repeat):
    cluster = atf.get_config_parameter("ClusterName")

    def get():
        output = atf.run_command_output(
            f"{sql_statement_repeat} -N -B -e "
            f'"select hourly_rollup from {cluster}_last_ran_table"',
            user=atf.properties["slurm-user"],
            fatal=True,
            quiet=True,
        )
        return int(output)

    return get


@pytest.fixture
def wait_for_hourly_rollup(hourly_rollup):
    def wait(condition, failure):
        for _ in atf.timer():
            last_rollup = hourly_rollup()
            if condition(last_rollup):
                return last_rollup
        pytest.fail(f"{failure}; hourly_rollup is {last_rollup}")

    return wait


def _tz_with_hours_starting_at(epoch):
    """A POSIX TZ string whose local hours begin at the given epoch time.

    "XXX-0:MM:SS" puts local time MM:SS ahead of UTC, so with MM:SS equal to
    3600 - (epoch % 3600) the local minute and second are both zero exactly
    at epoch and every hour after it.  slurmdbd rounds its rollup boundaries
    with localtime, so a rollup run under this zone within the next hour ends
    at epoch.
    """
    ahead = (-epoch) % 3600
    return f"XXX-0:{ahead // 60:02d}:{ahead % 60:02d}"


def _task_state(array_job_id, task_id):
    """One array task's state from scontrol, or None until it is split off."""
    for job in atf.get_jobs(quiet=True, fatal=True).values():
        if str(job.get("ArrayJobId")) == str(array_job_id) and str(
            job.get("ArrayTaskId")
        ) == str(task_id):
            return job["JobState"]
    return None


def _wait_for_task_running(array_job_id, task_id):
    for _ in atf.timer():
        state = _task_state(array_job_id, task_id)
        if state == "RUNNING":
            return
    pytest.fail(f"task {task_id} of array {array_job_id} should start, not {state}")


def _roll_up_to_new_hour(wait_for_hourly_rollup):
    """Run a slurmdbd startup rollup that sets hourly_rollup to just now.

    slurmctld is left stopped, holding back the records it has queued until
    the rollup has set hourly_rollup; otherwise the two would race.

    Returns the new hourly_rollup and the TZ slurmdbd was started with.
    """
    boundary = int(time.time()) + 2
    tz = _tz_with_hours_starting_at(boundary)
    logging.info(f"slurmdbd's hours will start at {boundary} under TZ={tz}")

    atf.stop_slurmctld()
    # The boundary is a point in time; the startup rollup must come after it.
    time.sleep(max(0, boundary + 1 - time.time()))
    atf.start_slurmdbd(env_vars=f"TZ={tz}")
    wait_for_hourly_rollup(
        lambda last_rollup: last_rollup == boundary,
        f"the startup rollup should set hourly_rollup to {boundary}, the hour "
        f"boundary under TZ={tz}",
    )
    return boundary, tz


@xfail_t26015
def test_resent_job_record_keeps_hourly_rollup(hourly_rollup, wait_for_hourly_rollup):
    """A job start slurmdbd already holds must leave hourly_rollup alone."""
    node = next(iter(atf.get_nodes(quiet=True, fatal=True)))

    # Phase 1: records older than the rollup, from jobs new to the database.
    atf.stop_slurmdbd()
    submitted = int(time.time())
    array_job_id = atf.submit_job_sbatch(
        f'--array=0-{_TASKS - 1} --exclusive -w {node} --wrap "sleep infinity"',
        fatal=True,
    )
    # The node takes one task at a time, so the first task's start splits
    # the array and leaves a pending record holding the other tasks.
    _wait_for_task_running(array_job_id, 0)
    # A plain job queued behind the array, eligible but waiting on the node.
    job_id = atf.submit_job_sbatch(
        f'--exclusive -w {node} --wrap "sleep infinity"', fatal=True
    )
    atf.wait_for_job_state(job_id, "PENDING", desired_reason="Resources", fatal=True)

    logging.info(f"Array {array_job_id} was submitted at {submitted}")
    boundary, tz = _roll_up_to_new_hour(wait_for_hourly_rollup)

    atf.start_slurmctld()
    rewound = wait_for_hourly_rollup(
        lambda last_rollup: last_rollup < boundary,
        "the start records of a job the database does not hold yet, older "
        "than the last rollup, should rewind hourly_rollup",
    )
    if not submitted <= rewound < boundary:
        pytest.fail(
            f"hourly_rollup should be rewound to the array's time, between "
            f"{submitted} and {boundary}, not {rewound}"
        )

    # Phase 2: the next rollup moves hourly_rollup forward again.
    atf.wait_for_dbd_agent_drained(fatal=True)
    atf.stop_slurmdbd()
    atf.start_slurmdbd(env_vars=f"TZ={tz}")
    wait_for_hourly_rollup(
        lambda last_rollup: last_rollup == boundary,
        f"the rollup after the rewind should set hourly_rollup back to {boundary}",
    )

    # Phase 3: an update re-sends the record of a pending job the database
    # already holds.
    atf.run_command(
        f"scontrol update JobId={job_id} TimeLimit=60",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    atf.wait_for_dbd_agent_drained(fatal=True)
    for _ in atf.timer():
        if (
            atf.run_command_output(
                f"sacct -n -X -P -o Timelimit -j {job_id}", quiet=True
            ).strip()
            == "01:00:00"
        ):
            break
    else:
        pytest.fail(f"sacct should show job {job_id}'s new time limit")
    last_rollup = hourly_rollup()
    assert last_rollup == boundary, (
        f"re-sending the stored record of pending job {job_id} rewound "
        f"hourly_rollup from {boundary} to {last_rollup}"
    )

    # Phase 4: task splits re-send a record the database already holds.
    for task_id in range(2):
        atf.run_command(f"scancel {array_job_id}_{task_id}", fatal=True)
        _wait_for_task_running(array_job_id, task_id + 1)
        # Showing the array rebuilds its task string, and slurmctld sends the
        # pending record again when it does; the periodic state save does
        # the same on its own.
        atf.run_command(f"scontrol show job {array_job_id}", fatal=True, quiet=True)
        atf.wait_for_dbd_agent_drained(fatal=True)
        pending = f"{array_job_id}_[{task_id + 2}-{_TASKS - 1}]"
        # A setup failure, not the bug: pytest.fail, so the xfail, which
        # only accepts an AssertionError, does not report it as an XFAIL.
        for _ in atf.timer():
            if pending in atf.run_command_output(
                f"sacct -n -X -P -o JobID -j {array_job_id}", quiet=True
            ):
                break
        else:
            pytest.fail(
                f"sacct should list {pending} once the re-sent array record "
                "is stored"
            )
        last_rollup = hourly_rollup()
        assert last_rollup == boundary, (
            f"re-sending the stored record of pending array {array_job_id} "
            f"rewound hourly_rollup from {boundary} to {last_rollup}"
        )


def test_changed_job_record_rewinds_hourly_rollup(wait_for_hourly_rollup):
    """A stored job whose times changed must rewind hourly_rollup to them."""
    node = next(iter(atf.get_nodes(quiet=True, fatal=True)))

    job_id = atf.submit_job_sbatch(
        f'--hold -w {node} --wrap "sleep infinity"', fatal=True
    )
    for _ in atf.timer():
        if atf.run_command_output(
            f"sacct -n -X -P -o JobID -j {job_id}", quiet=True
        ).strip() == str(job_id):
            break
    else:
        pytest.fail(f"sacct should list held job {job_id} once it is stored")

    # The record of the release and start reaches slurmdbd only after the
    # rollup, with times the stored record does not have.
    atf.stop_slurmdbd()
    atf.run_command(f"scontrol release {job_id}", fatal=True)
    atf.wait_for_job_state(job_id, "RUNNING", fatal=True)
    output = atf.run_command_output(
        f"scontrol show job {job_id}",
        env_vars="SLURM_TIME_FORMAT=%s",
        fatal=True,
        quiet=True,
    )
    eligible = int(re.search(r"EligibleTime=(\d+)", output).group(1))
    start = int(re.search(r"StartTime=(\d+)", output).group(1))
    logging.info(f"Job {job_id} became eligible at {eligible}, started at {start}")

    boundary, _ = _roll_up_to_new_hour(wait_for_hourly_rollup)

    atf.start_slurmctld()
    rewound = wait_for_hourly_rollup(
        lambda last_rollup: last_rollup < boundary,
        "the start record of a stored job whose times changed, older than "
        "the last rollup, should rewind hourly_rollup",
    )
    # The release queues a record with the new eligible time before the
    # start record, and the rewind goes to the earlier of the two.
    assert eligible <= rewound <= start, (
        f"hourly_rollup should be rewound to job {job_id}'s eligible "
        f"{eligible} or start {start}, not {rewound}"
    )
