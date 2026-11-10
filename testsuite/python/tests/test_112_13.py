############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test slurmrestd job requests of all supported data_parser versions."""

import json
import logging
import os
import random
import shlex
import time

import pytest
import requests

import atf

pytestmark = pytest.mark.slow

random.seed()

local_user_name = atf.get_user_name()
account_name = f"test-account-{random.randrange(0, 99999999999)}"
account2_name = f"{account_name}-2"
# Not the pytest uid. slurmrestd and the default JWT use that uid.
distinct_token_user_name = "test_112_12_token_user"

req_node_count = 10

# The data_parser versions to test, all loaded by the same slurmrestd
data_parsers = atf.get_supported_data_parsers()


NONEXISTENT_JOB_ID = "999999999"

# A job of 8 tasks has an implicit max_nodes of 8, rederived as
# ROUNDUP(8, 4)=2 once its ntasks_per_node is set to 4
MAX_NODES_TASKS = 8
IMPLICIT_MAX_NODES = 8
MAX_NODES_MIN_NODES = 2
MAX_NODES_TASKS_PER_NODE = 4
REDERIVED_MAX_NODES = 2

# The size of the job arrays that the HTTP 422 tests signal
array_size = 3

# "array" values the slurmctld refuses, as they violate the documented --array
# syntax: a range whose end precedes its start, a zero step, a non-numeric
# index and a separator carrying no index at all
INVALID_ARRAY_FIELDS = [
    pytest.param({"array": "3-2"}, id="array-range"),
    pytest.param({"array": "0-10:0"}, id="array-step"),
    pytest.param({"array": "abc"}, id="array-non-numeric"),
    pytest.param({"array": ","}, id="array-empty"),
]

# Array task id suffixes a signal request refuses: a range whose end precedes
# its start, a zero step, a negative index, a non-numeric index, an empty index
# list, an empty index, a range with no end, and an index above the maximum in
# both the plain and the bracketed form. "{max}" is replaced with MaxArraySize.
INVALID_ARRAY_IDS = [
    pytest.param("_[3-2]", id="range"),
    pytest.param("_[0-10:0]", id="step"),
    pytest.param("_-1", id="negative"),
    pytest.param("_abc", id="non-numeric"),
    pytest.param("_[]", id="empty-list"),
    pytest.param("_", id="empty"),
    pytest.param("_[0-]", id="open-range"),
    pytest.param("_{max}", id="too-large"),
    pytest.param("_[{max}]", id="bracketed-too-large"),
]

# Ticket 20333: jobs submitted through slurmrestd lost SLURM_JOB_NAME from
# their batch script environment. Print it and its per-component variants,
# one per line
PRINT_JOB_NAMES = (
    "printenv | grep -E '^SLURM_JOB_NAME(_HET_GROUP_[0-9]+)?=' | LC_ALL=C sort"
)
# The job name must override any SLURM_JOB_NAME given by the client
JOB_NAME_ENV = ["PATH=/bin:/usr/bin", "SLURM_JOB_NAME=client_name"]
runtime_hook_marker = "REST_RUNTIME_JOB_DESC_HOOK"
runtime_lua_script = """
function slurm_runtime_setup(id) return slurm.SUCCESS end
function slurm_runtime_cleanup(id) return slurm.SUCCESS end
function slurm_runtime_task_init(id, task_id) return slurm.SUCCESS end
function slurm_runtime_run(id, task_id) return slurm.SUCCESS end
"""


@pytest.fixture(scope="module", autouse=True)
def setup():
    global local_cluster_name, partition_name
    openapi_plugins = "slurmctld,slurmdbd"
    if atf.get_version("sbin/slurmrestd") >= (25, 11):
        # openapi/util was added in 25.11
        openapi_plugins += ",util"
    atf.require_slurmrestd(openapi_plugins, data_parsers)

    atf.require_accounting(modify=True)
    # 8 tasks on the minimum of 2 nodes need 4 CPUs on each, see
    # test_rejected_max_nodes_update_keeps_implicit_bound()
    atf.require_nodes(req_node_count, [("CPUs", 8), ("RealMemory", 1024)])
    atf.require_config_parameter("AllowNoDefAcct", "Yes", source="slurmdbd")
    atf.require_config_parameter("MaxArraySize", array_size, ">=")
    # Het jobs are only started by backfill; don't wait for its full cycle
    atf.require_config_parameter("SchedulerType", "sched/backfill")
    atf.require_config_parameter_includes("SchedulerParameters", ("bf_interval", 1))
    atf.require_config_parameter("TrackWCKey", "Yes", source="slurmdbd")
    atf.require_config_parameter("TrackWCKey", "Yes")
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt")
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt", source="slurmdbd")
    atf.require_slurm_running()

    # Setup OpenAPI client with OpenAPI-Generator once Slurm(restd) is running
    atf.require_openapi_generator("7.3.0")

    # Conf reliant variables (put here to avert --auto-config errors)
    local_cluster_name = atf.get_config_parameter("ClusterName")

    partition_name = atf.default_partition()
    if not partition_name:
        partition_name = "debug"


@pytest.fixture(scope="function")
def slurm(data_parser):
    yield data_parser.slurm


@pytest.fixture(scope="function")
def slurmdb(data_parser):
    yield data_parser.slurmdb


def _delete_user(delete_args):
    """Delete a user once slurmdbd no longer accounts active jobs for it.

    Cancelled jobs are done for slurmctld before slurmdbd receives their end
    records, and sacctmgr refuses to delete a user with active jobs.
    """
    for t in atf.timer(poll_interval=0.2, fatal=True):
        result = atf.run_command(
            f"sacctmgr -i delete user {delete_args}",
            user=atf.properties["slurm-user"],
        )
        if "Job(s) active" not in result["stderr"]:
            break


@pytest.fixture(scope="function")
def admin_level(setup):
    atf.run_command(
        f"sacctmgr -i add user {local_user_name} defaultaccount=root AdminLevel=Admin",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    _wait_for_assoc_mgr_user(local_user_name, "AdminLevel=Administrator")
    yield
    atf.cancel_all_jobs()
    _delete_user(local_user_name)
    _wait_for_assoc_mgr_user(local_user_name, None)


@pytest.fixture(scope="function")
def non_admin(setup):
    atf.run_command(
        f"sacctmgr -i add user {local_user_name} defaultaccount=root",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    _wait_for_assoc_mgr_account(local_user_name, "root")
    yield
    atf.cancel_all_jobs()
    _delete_user(local_user_name)
    _wait_for_assoc_mgr_user(local_user_name, None)


@pytest.fixture(scope="function")
def create_accounts():
    atf.run_command(
        f"sacctmgr -i create account {account_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
    )
    atf.run_command(
        f"sacctmgr -i create account {account2_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
    )

    yield

    atf.run_command(
        f"sacctmgr -i delete account {account_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
    )
    atf.run_command(
        f"sacctmgr -i delete account {account2_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
    )


@pytest.fixture(scope="function")
def association_enforcement():
    """Require AccountingStorageEnforce=associations.

    In local-config mode only the tests using this fixture are skipped.
    In auto-config mode enforcement is enabled and, like any configuration
    change, stays in effect until the module is torn down.
    """
    atf.require_config_parameter_includes("AccountingStorageEnforce", "associations")


def _wait_for_assoc_mgr_account(user, account):
    """Wait until slurmctld's association cache reflects a sacctmgr change.

    sacctmgr modifies slurmdbd directly; slurmctld's in-memory assoc_mgr
    cache is updated asynchronously, so job submissions right after a
    sacctmgr add/delete can otherwise race a stale cache.
    """
    for t in atf.timer(fatal=True):
        output = atf.run_command_output(
            f"scontrol show assoc_mgr users={user} flags=assoc", fatal=True
        )
        if f"Account={account}" in output:
            break


def _wait_for_assoc_mgr_user(user, field):
    """Wait until slurmctld's user cache has user with the given field, or
    doesn't have user if field is None.

    The tests run their requests right after the fixtures add or delete the
    user, and the next test adds it again right after it was deleted.
    """
    for t in atf.timer(fatal=True):
        output = atf.run_command_output(
            f"scontrol show assoc_mgr users={user} flags=users", fatal=True
        )
        records = [
            line for line in output.splitlines() if line.startswith(f"UserName={user}(")
        ]
        if field is None and not records:
            break
        if field is not None and any(field in r.split() for r in records):
            break


def _wait_for_no_assoc_mgr_user(user):
    """Wait until slurmctld's association cache no longer has any
    association for user (see _wait_for_assoc_mgr_account)."""
    for t in atf.timer(fatal=True):
        output = atf.run_command_output(
            f"scontrol show assoc_mgr users={user} flags=assoc", fatal=True
        )
        if f"UserName={user}(" not in output:
            break


@pytest.fixture(scope="function")
def create_local_user_assoc(create_accounts):
    """Create association for local user when AccountingStorageEnforce=associations."""
    atf.run_command(
        f"sacctmgr -i add user {local_user_name} cluster={local_cluster_name} account={account_name}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    _wait_for_assoc_mgr_account(local_user_name, account_name)

    yield

    atf.run_command(
        f"sacctmgr -i delete user {local_user_name} cluster={local_cluster_name} account={account_name}",
        user=atf.properties["slurm-user"],
    )


@pytest.fixture(scope="function")
def no_local_user_assoc():
    """Ensure local_user_name has no association for the duration of the test.

    Removes any association before the test runs (so tests relying on this
    do not depend on another test's teardown having already removed one)
    and again afterwards, waiting for slurmctld's association cache to
    reflect the removal so job submissions aren't raced against a stale
    cache.
    """

    atf.require_auto_config("deletes all associations of the local user")

    def _remove_and_wait():
        atf.run_command(
            f"sacctmgr -i delete user {local_user_name} cluster={local_cluster_name}",
            user=atf.properties["slurm-user"],
        )
        _wait_for_no_assoc_mgr_user(local_user_name)

    _remove_and_wait()
    yield
    _remove_and_wait()


@pytest.fixture(scope="module")
def distinct_token_user(setup):
    """Unix user other than the slurmrestd process, with no association."""
    user = distinct_token_user_name
    assert user != local_user_name, f"{user} collides with the test runner"
    assert user != atf.properties["slurm-user"], f"{user} collides with SlurmUser"

    # Fail if the user exists, so teardown only removes a user created here
    if atf.run_command(f"id {user}", quiet=True)["exit_code"] == 0:
        pytest.fail(
            f"User {user} already exists, possibly left by an interrupted run. "
            f"Remove it with 'userdel {user}' and retry"
        )
    atf.run_command(
        f"useradd -M {user}",
        user="root",
        fatal=True,
    )
    try:
        # Make sure this user doesn't have a assoc at the start of the module
        atf.run_command(
            f"sacctmgr -i delete user {user}",
            user=atf.properties["slurm-user"],
            fatal=False,
        )
        _wait_for_no_assoc_mgr_user(user)

        yield user
    finally:
        atf.run_command(f"userdel {user}", user="root", fatal=False)


@pytest.fixture(scope="function")
def distinct_token_user_assoc(distinct_token_user, create_accounts):
    """Create association for distinct_token_user when AccountingStorageEnforce=associations."""
    atf.run_command(
        f"sacctmgr -i add user {distinct_token_user_name} cluster={local_cluster_name} account={account_name}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    _wait_for_assoc_mgr_account(distinct_token_user_name, account_name)

    yield

    atf.run_command(
        f"sacctmgr -i delete user {distinct_token_user_name} cluster={local_cluster_name} account={account_name}",
        user=atf.properties["slurm-user"],
    )
    # some tests require this user not to have an association
    _wait_for_no_assoc_mgr_user(distinct_token_user_name)


@pytest.fixture(scope="function")
def slurm_distinct_token(data_parser, distinct_token_user):
    """Slurm API authenticated as distinct_token_user, not the slurmrestd process."""
    import openapi_client

    config = openapi_client.Configuration()
    config.host = atf.properties["openapi_config"].host
    config.access_token = atf.get_jwt_token(
        token_user=distinct_token_user,
        lifespan=600,
        fatal=True,
        quiet=True,
        user=atf.properties["slurm-user"],
    )
    return atf.openapi_data_parser(
        data_parser.name, openapi_client.ApiClient(config)
    ).slurm


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 11),
    reason="Ticket 25590: slurmdb requests that change nothing returned HTTP 304 before 26.11",
)
@pytest.mark.parametrize("case", ["nonexistent-job-list", "nonexistent-job-single"])
@pytest.mark.min_data_parser(
    44, reason="The slurmdb job update endpoints were added in v0.0.44"
)
def test_jobs_post_no_change_returns_200(data_parser, slurmdb, admin_level, case):
    """POST of a slurmdb job modify that matches no job returns HTTP 200 with a warning, not HTTP 304."""
    from openapi_client.exceptions import ApiException

    calls = {
        "nonexistent-job-list": lambda: slurmdb.post_jobs_with_http_info(
            openapi_job_modify_req=data_parser.models.OpenapiJobModifyReq(
                job_id_list=[NONEXISTENT_JOB_ID],
                job_rec=data_parser.models.JobModify(extra="no-change-probe"),
            )
        ),
        "nonexistent-job-single": lambda: slurmdb.post_job_with_http_info(
            NONEXISTENT_JOB_ID,
            job_modify=data_parser.models.JobModify(extra="no-change-probe"),
        ),
    }

    # The generated client raises ApiException for any non-2xx status.
    try:
        resp = calls[case]()
    except ApiException as e:
        pytest.fail(f"POST jobs ({case}): raised HTTP {e.status}, expected 200")
    assert resp.status_code == 200, f"POST jobs ({case}): {resp.status_code}"
    assert (
        resp.data.errors == []
    ), f"POST jobs ({case}): unexpected errors: {resp.data.errors}"
    assert any(
        "reports nothing changed" in w.description for w in resp.data.warnings
    ), f"POST jobs ({case}): expected a 'reports nothing changed' warning: {resp.data.warnings}"
    assert any(
        "found nothing" in w.description for w in resp.data.warnings
    ), f"POST jobs ({case}): expected a 'found nothing' warning: {resp.data.warnings}"


def test_jobs(data_parser, slurm, slurmdb, non_admin):
    # Ticket 20394: v0.0.40 to v0.0.42 fail to dump a job whose user has no
    # association, so the jobs need the one non_admin gives their user

    # Jobs of the other data_parsers are also in slurmctld and slurmdbd
    run_job_name = f"runjob-{data_parser.tag}"
    script = "#!/bin/bash\n/bin/true"
    env = ["PATH=/bin/:/sbin/:/usr/bin/:/usr/sbin/"]

    # The layout and slurm_rc fields were added in v0.0.46
    layout = None
    layout_args = {}
    if data_parser.number >= 46:
        layout = "tpu7x=4x4x4,foo=bar"
        layout_args["layout"] = layout

    job = data_parser.models.JobSubmitReq(
        script=script,
        job=data_parser.models.JobDescMsg(
            partition=partition_name,
            name=run_job_name,
            environment=env,
            current_working_directory="/tmp/",
            **layout_args,
        ),
    )

    resp = slurm.post_job_submit(job)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.job_id
    assert resp.step_id
    jobid1 = int(resp.job_id)

    resp = slurm.get_jobs()
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    jobs = [job for job in resp.jobs if job.name == run_job_name]
    assert len(jobs) == 1, f"Expected 1 job named {run_job_name}, not {len(jobs)}"
    for job in jobs:
        assert job.job_id == jobid1
        assert (
            job.name == run_job_name
        ), f"Job {job.job_id} should be named {run_job_name}"
        assert job.partition == partition_name
        # slurm_rc is the job's Slurm error code. Slurm did not fail this job, so
        # it is 0.
        if data_parser.number >= 46:
            assert (
                job.slurm_rc == 0
            ), f"Job {job.job_id} was not failed by Slurm, so its slurm_rc should be 0"

    resp = slurm.get_job(str(jobid1))
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    for job in resp.jobs:
        assert job.job_id == jobid1
        assert (
            job.name == run_job_name
        ), f"Job {job.job_id} should be named {run_job_name}"
        assert job.partition == partition_name
        if data_parser.number >= 46:
            assert job.layout == layout, f"slurmctld should return layout {layout}"

    job = data_parser.models.JobSubmitReq(
        script=script,
        job=data_parser.models.JobDescMsg(
            partition=partition_name,
            name=run_job_name,
            environment=env,
            current_working_directory="/tmp/",
        ),
    )

    resp = slurm.post_job_submit(job)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.job_id
    assert resp.step_id
    jobid2 = int(resp.job_id)

    resp = slurm.get_job(str(jobid2))
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert len(resp.jobs) == 1
    for job in resp.jobs:
        assert job.job_id == jobid2
        assert (
            job.name == run_job_name
        ), f"Job {job.job_id} should be named {run_job_name}"
        assert job.partition == partition_name

    # submit a HELD job to be able to update it
    job = data_parser.models.JobSubmitReq(
        script=script,
        job=data_parser.models.JobDescMsg(
            partition=partition_name,
            name="test job",
            environment=env,
            priority=dict(number=0, set=True),
            current_working_directory="/tmp/",
        ),
    )

    resp = slurm.post_job_submit(job)
    assert len(resp.warnings) > 0
    assert len(resp.errors) == 0
    assert resp.job_id
    assert resp.step_id
    jobid3 = int(resp.job_id)

    job = data_parser.models.JobDescMsg(
        environment=env,
        partition=partition_name,
        name="updated test job",
        priority=dict(number=0, set=True),
    )

    resp = slurm.post_job(str(jobid3), job_desc_msg=job)
    assert not len(resp.warnings)
    assert not len(resp.errors)
    if resp.results:
        for result in resp.results:
            assert result.job_id == jobid3
            assert result.error_code == 0

    resp = slurm.get_job(str(jobid3))
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    for job in resp.jobs:
        assert job.job_id == jobid3
        assert job.name == "updated test job"
        assert job.partition == partition_name
        assert job.priority.set
        assert job.priority.number == 0
        assert job.user_name == local_user_name

    resp = slurm.delete_job(str(jobid3))
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0

    resp = slurm.get_job(str(jobid3))
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    for job in resp.jobs:
        assert job.job_id == jobid3
        assert job.name == "updated test job"
        assert job.partition == partition_name
        assert job.user_name == local_user_name
        assert job.job_state == ["CANCELLED"]

    # Ensure that job is in the DB before querying it
    atf.wait_for_job_accounted(jobid3, fatal=True)

    resp = slurmdb.get_jobs()
    assert len(resp.errors) == 0

    for t in atf.timer():
        resp = slurmdb.get_job(str(jobid3))
        assert len(resp.warnings) == 0
        assert len(resp.errors) == 0
        assert resp.jobs
        updated_job_found = False
        for job in resp.jobs:
            if job.name == "updated test job":
                assert job.job_id == jobid3
                assert job.name == "updated test job"
                assert job.partition == partition_name
                updated_job_found = True
                break
        if updated_job_found:
            break
    else:
        assert False, "Updated job should reach the DB"

    resp = slurmdb.get_jobs(users=local_user_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.jobs
    for job in resp.jobs:
        assert job.user == local_user_name

    # The slurmdb endpoints to update jobs were added in v0.0.44
    if data_parser.number < 44:
        return

    # Update job in db -- posting to /job/jobid/
    atf.wait_for_job_accounted(jobid1, "State", "COMPLETED", fatal=True)
    atf.wait_for_job_accounted(jobid2, "State", "COMPLETED", fatal=True)

    if data_parser.number >= 46:
        resp = slurmdb.get_job(str(jobid1))
        assert len(resp.warnings) == 0, f"Unexpected warnings: {resp.warnings}"
        assert len(resp.errors) == 0, f"Unexpected errors: {resp.errors}"
        assert len(resp.jobs) == 1, f"Expected job {jobid1} in the DB"
        assert resp.jobs[0].layout == layout, f"slurmdbd should return layout {layout}"

    atf.run_command(
        f"sacctmgr -i mod user {local_user_name} set AdminLevel=Admin",
        user=atf.properties["slurm-user"],
        fatal=True,
    )

    WIFEXIT_CODE = data_parser.models.Uint32NoValStruct(
        set=True, infinite=False, number=4  # 1024 >> 8
    )

    job_modify = data_parser.models.JobModify(
        comment=dict(
            administrator="admin1",
            job="job1",
            system="system1",
        ),
        derived_exit_code=data_parser.models.ProcessExitCodeVerbose(
            return_code=dict(set=True, infinite=False, number=1024),
        ),
        extra="extra1",
        tres=dict(
            allocated=[data_parser.models.Tres(type="energy", count=12346, id=3)]
        ),
        wckey="mywckey1",
    )

    resp = slurmdb.post_job(str(jobid1), job_modify=job_modify)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0

    resp = slurmdb.get_jobs(step=str(jobid1))
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert len(resp.jobs) == 1
    for job in resp.jobs:
        logging.debug(job)
        assert job.comment == job_modify.comment
        assert job.derived_exit_code.return_code == WIFEXIT_CODE
        # The same on the slurmdb job model, a separate model behind a
        # separate endpoint.
        if data_parser.number >= 46:
            assert (
                job.slurm_rc == 0
            ), f"Job {job.job_id} was not failed by Slurm, so its slurm_rc should be 0"
        assert job.extra == job_modify.extra
        found_tres = False
        for tres in job.tres.allocated:
            if tres.type == "energy":
                found_tres = True
                assert (
                    tres.count == job_modify.tres.allocated[0].count
                ), f"Job {job.job_id} should have the updated energy TRES count"
        assert found_tres, f"Job {job.job_id} should have an energy TRES"
        assert job.wckey.wckey == job_modify.wckey

    # Update jobs in db -- posting to /jobs/
    # Update values to be different
    WIFEXIT_CODE = data_parser.models.Uint32NoValStruct(
        set=True, infinite=False, number=8  # 2048 >> 8
    )

    job_modify = data_parser.models.JobModify(
        comment=dict(
            administrator="admin2",
            job="job2",
            system="system2",
        ),
        derived_exit_code=data_parser.models.ProcessExitCodeVerbose(
            return_code=dict(set=True, infinite=False, number=2048),
        ),
        extra="extra2",
        tres=dict(
            allocated=[data_parser.models.Tres(type="energy", count=54321, id=3)]
        ),
        wckey="mywckey2",
    )

    job_modify_req = data_parser.models.OpenapiJobModifyReq(
        job_id_list=[str(jobid1), str(jobid2)], job_rec=job_modify
    )
    resp = slurmdb.post_jobs(openapi_job_modify_req=job_modify_req)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0

    resp = slurmdb.get_jobs(job_name=run_job_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert len(resp.jobs) == 2
    for job in resp.jobs:
        logging.debug(job)
        assert job.comment == job_modify.comment
        assert job.derived_exit_code.return_code == WIFEXIT_CODE
        assert job.extra == job_modify.extra
        found_tres = False
        for tres in job.tres.allocated:
            if tres.type == "energy":
                found_tres = True
                assert (
                    tres.count == job_modify.tres.allocated[0].count
                ), f"Job {job.job_id} should have the updated energy TRES count"
        assert found_tres, f"Job {job.job_id} should have an energy TRES"
        assert job.wckey.wckey == job_modify.wckey


@pytest.fixture
def runtime_job_hook(request):
    """Install an accepting or rejecting runtime hook for the job subtests."""
    atf.require_build_config("HAVE_LUA", reason="Issue 50190: runtime/lua requires Lua")
    result = "ERROR" if request.param else "SUCCESS"
    atf.require_config_file(
        "runtime.lua",
        runtime_lua_script
        + f"""
function slurm_runtime_apply_job_desc(id, task_id)
    io.stderr:write("{runtime_hook_marker}\\n")
    io.stderr:flush()
    return slurm.{result}
end
""",
    )
    log_command = f"cat {shlex.quote(atf.properties['slurmrestd_log'].name)}"
    before = atf.run_command_output(log_command, fatal=True).count(runtime_hook_marker)
    yield request.param, log_command, before
    atf.require_config_file("runtime.lua", runtime_lua_script)


@pytest.mark.skip(reason="Issue 50190: runtime/lua building is disabled")
@pytest.mark.parametrize(
    "operation", ["submit", "het-submit", "allocate", "het-allocate"]
)
@pytest.mark.parametrize(
    "runtime_job_hook", [False, True], indirect=True, ids=["accept", "reject"]
)
@pytest.mark.min_data_parser(46, reason="The job runtime field was added in v0.0.46")
def test_jobs_runtime_hook(data_parser, operation, runtime_job_hook, non_admin):
    """Job submit and allocate endpoints run the runtime hook before their RPC."""
    reject, log_command, calls_before = runtime_job_hook
    job = {
        "name": "rest_runtime_hook",
        "runtime": {"type": "lua"},
        "environment": ["PATH=/usr/bin:/bin"],
        "current_working_directory": os.getcwd(),
        "minimum_nodes": 1,
        "maximum_nodes": 1,
        "tasks": 1,
    }
    path = "job/allocate" if "allocate" in operation else "job/submit"
    if "submit" in operation:
        job["hold"] = True
    if operation.startswith("het-"):
        # The Lua component comes second: checking only the first must fail.
        first = {**job, "runtime": {"type": "none"}}
        payload = {"hetjob" if "allocate" in operation else "jobs": [first, job]}
    else:
        payload = {"job": job}
    if "submit" in operation:
        payload["script"] = "#!/bin/sh\ntrue\n"

    before = set(atf.get_jobs(fatal=True))
    response = requests.post(
        f"{atf.properties['slurmrestd_url'].rstrip('/')}/slurm/{data_parser.name}/{path}",
        headers=atf.properties["slurmrestd-headers"],
        json=payload,
        timeout=30,
    )
    body = response.json()
    calls = (
        atf.run_command_output(log_command, fatal=True).count(runtime_hook_marker)
        - calls_before
    )
    assert calls == 1, f"{operation} must call the Lua hook once: {response.text}"
    if reject:
        assert (
            not response.ok
        ), f"Rejected {operation} returned success: {response.text}"
        assert any(
            error["source"] == "runtime_g_cli_apply_job_desc()"
            for error in body["errors"]
        ), f"Expected runtime hook error: {response.text}"
        new_jobs = set(atf.get_jobs(fatal=True)) - before
        assert (
            not new_jobs
        ), f"Rejected request must not create any jobs or heterogeneous components: {new_jobs}"
    else:
        assert response.ok and not body["errors"], response.text
        assert body["job_id"], f"Successful {operation} returned no job ID: {body}"


@pytest.mark.parametrize("runtime_job_hook", [False], indirect=True)
@pytest.mark.min_data_parser(46, reason="The job runtime field was added in v0.0.46")
def test_jobs_update_runtime(data_parser, runtime_job_hook, non_admin):
    """A job update that sets a runtime is rejected without calling its hook."""
    _, log_command, calls_before = runtime_job_hook
    job_id = atf.submit_job_sbatch("--hold --comment=original --wrap=true", fatal=True)
    response = requests.post(
        f"{atf.properties['slurmrestd_url'].rstrip('/')}/slurm/{data_parser.name}/job/{job_id}",
        headers=atf.properties["slurmrestd-headers"],
        json={"runtime": {"type": "lua"}, "comment": "updated"},
        timeout=30,
    )
    body = response.json()
    assert not response.ok, f"Runtime update was accepted: {response.text}"
    assert any(
        "runtime" in error["description"] for error in body["errors"]
    ), f"Expected runtime update error: {response.text}"
    calls = (
        atf.run_command_output(log_command, fatal=True).count(runtime_hook_marker)
        - calls_before
    )
    assert calls == 0, "A job update must not call the runtime hook"
    assert (
        atf.get_job_parameter(job_id, "Comment", fatal=True) == "original"
    ), "A rejected runtime update must not change the job"


@pytest.mark.parametrize("runtime_job_hook", [True], indirect=True)
@pytest.mark.min_data_parser(46, reason="The job runtime field was added in v0.0.46")
def test_jobs_unknown_runtime(data_parser, runtime_job_hook):
    """A missing plugin returns an API error without submitting a job."""
    _, log_command, calls_before = runtime_job_hook
    before = set(atf.get_jobs(fatal=True))
    response = requests.post(
        f"{atf.properties['slurmrestd_url'].rstrip('/')}/slurm/{data_parser.name}/job/submit",
        headers=atf.properties["slurmrestd-headers"],
        json={
            "script": "#!/bin/sh\ntrue\n",
            "job": {"runtime": {"type": "nonexistent_50190"}, "hold": True},
        },
        timeout=30,
    )
    body = response.json()
    assert not response.ok, f"Unknown runtime was accepted: {response.text}"
    assert any(
        error["source"] == "runtime_g_init()" for error in body["errors"]
    ), f"Expected runtime initialization error: {response.text}"
    calls = (
        atf.run_command_output(log_command, fatal=True).count(runtime_hook_marker)
        - calls_before
    )
    assert calls == 0, "An unknown runtime must not invoke another plugin's hook"
    new_jobs = set(atf.get_jobs(fatal=True)) - before
    assert not new_jobs, f"Unknown runtime created jobs: {new_jobs}"


def _assert_invalid_account_rejection(exc):
    """Check a rejected job submission against the documented response."""
    resp = json.loads(exc.body)
    assert resp["errors"], f"Expected errors in the response, got: {resp}"
    assert any(
        "invalid account" in err["error"].lower() for err in resp["errors"]
    ), f"Expected an Invalid account error, got: {resp['errors']}"
    assert resp.get("job_id") is None, f"Rejected job got a job_id: {resp}"


def _assert_user_id_rejection(exc):
    """Check a rejected job submission for ESLURM_USER_ID_MISSING."""
    resp = json.loads(exc.body)
    assert resp["errors"], f"Expected errors in the response, got: {resp}"
    # ESLURM_USER_ID_MISSING. The text also matches ESLURM_USER_ID_INVALID
    # ("Invalid user ID"), which the parser returns for a bad user_id value.
    assert 2010 in [
        err.get("error_number") for err in resp["errors"]
    ], f"Expected ESLURM_USER_ID_MISSING (2010), got: {resp['errors']}"
    assert resp.get("job_id") is None, f"Rejected job got a job_id: {resp}"


def test_jobs_associated_account(
    data_parser, slurm, association_enforcement, create_local_user_assoc
):
    """Test that job submission with an associated account is accepted.

    Verifies that when AccountingStorageEnforce=associations is set,
    submitting a job with an account the user is associated with succeeds.
    """

    script = "#!/bin/bash\n/bin/true"
    env = ["PATH=/bin/:/sbin/:/usr/bin/:/usr/sbin/"]

    job = data_parser.models.JobSubmitReq(
        script=script,
        job=data_parser.models.JobDescMsg(
            account=account_name,
            partition=partition_name,
            name="test-associated-account",
            environment=env,
            current_working_directory="/tmp/",
        ),
    )

    resp = slurm.post_job_submit(job)
    assert len(resp.errors) == 0, f"Expected no errors, got: {resp.errors}"
    assert resp.job_id, f"Expected a job_id for an associated account: {resp}"

    # The account and association can't be removed while the job is active.
    atf.wait_for_job_accounted(resp.job_id, "End", r"^\d", fatal=True)


@pytest.mark.parametrize(
    "invalid_account",
    ["totally_invalid_account_name", account2_name],
    ids=["nonexistent", "not_associated"],
)
def test_jobs_invalid_account(
    data_parser,
    slurm,
    association_enforcement,
    create_local_user_assoc,
    invalid_account,
):
    """Test that job submission with invalid account is rejected.

    Verifies that when AccountingStorageEnforce=associations is set,
    submitting a job with an account that does not exist, or that exists
    but the user is not associated with, is properly rejected.
    """
    from openapi_client.exceptions import ApiException

    script = "#!/bin/bash\n/bin/true"
    env = ["PATH=/bin/:/sbin/:/usr/bin/:/usr/sbin/"]

    # Test that job submission with invalid account is rejected
    invalid_job = data_parser.models.JobSubmitReq(
        script=script,
        job=data_parser.models.JobDescMsg(
            account=invalid_account,
            partition=partition_name,
            name="test-invalid-account",
            environment=env,
            current_working_directory="/tmp/",
        ),
    )

    with pytest.raises(ApiException) as exc_info:
        slurm.post_job_submit(invalid_job)
    _assert_invalid_account_rejection(exc_info.value)


def test_jobs_missing_user_association(
    data_parser, slurm, association_enforcement, no_local_user_assoc
):
    """Test that job submission by user with no associations is rejected.

    Verifies that when AccountingStorageEnforce=associations is set,
    a user without any associations cannot submit jobs.
    """
    from openapi_client.exceptions import ApiException

    script = "#!/bin/bash\n/bin/true"
    env = ["PATH=/bin/:/sbin/:/usr/bin/:/usr/sbin/"]

    # Test that job submission without user associations is rejected
    # Don't specify account or user - job will run as local_user_name with no associations
    job = data_parser.models.JobSubmitReq(
        script=script,
        job=data_parser.models.JobDescMsg(
            partition=partition_name,
            name="test-no-association",
            environment=env,
            current_working_directory="/tmp/",
        ),
    )

    # A user with no default account/association is rejected the same
    # way as an invalid account (ESLURM_INVALID_ACCOUNT).
    with pytest.raises(ApiException) as exc_info:
        slurm.post_job_submit(job)
    _assert_invalid_account_rejection(exc_info.value)


def test_job_submit_token_user_without_association(
    data_parser, association_enforcement, create_local_user_assoc, slurm_distinct_token
):
    """A token for a user with no association is rejected as that user.

    slurmrestd runs as the test runner, who has an association. The request
    omits user_id. Acceptance would mean the association check used the
    process uid. Rejection with an invalid account means it used the token.
    """
    from openapi_client.exceptions import ApiException

    job = data_parser.models.JobSubmitReq(
        script="#!/bin/bash\n/bin/true",
        job=data_parser.models.JobDescMsg(
            partition=partition_name,
            name="test-token-user",
            environment=["PATH=/bin/:/sbin/:/usr/bin/:/usr/sbin/"],
            current_working_directory="/tmp/",
        ),
    )

    with pytest.raises(ApiException) as exc_info:
        slurm_distinct_token.post_job_submit(job)
    _assert_invalid_account_rejection(exc_info.value)


def test_job_submit_rejects_mismatched_user_id(data_parser, slurm_distinct_token):
    """Batch submit rejects a user_id that is not the authenticated user.

    The token is the unprivileged distinct user. user_id names the test
    runner, which may be root or SlurmUser, so the request claims an identity
    other than the authenticated one.
    _valid_id() returns ESLURM_USER_ID_MISSING for an unprivileged caller.
    """
    from openapi_client.exceptions import ApiException

    job = data_parser.models.JobSubmitReq(
        script="#!/bin/bash\n/bin/true",
        job=data_parser.models.JobDescMsg(
            partition=partition_name,
            name="test-mismatched-user-id",
            environment=["PATH=/bin/:/sbin/:/usr/bin/:/usr/sbin/"],
            current_working_directory="/tmp/",
            user_id=local_user_name,
        ),
    )

    with pytest.raises(ApiException) as exc_info:
        slurm_distinct_token.post_job_submit(job)
    _assert_user_id_rejection(exc_info.value)


def test_job_submit_token_user_with_association(
    data_parser,
    association_enforcement,
    no_local_user_assoc,
    distinct_token_user_assoc,
    slurm_distinct_token,
):
    """A token for a user with an association is accepted as that user.

    slurmrestd runs as the test runner, who doesn't have an association. The
    request omits user_id. Rejection would mean the association check used the
    process uid. Accepting with a valid account means it used the token.
    """
    job = data_parser.models.JobSubmitReq(
        script="#!/bin/bash\n/bin/true",
        job=data_parser.models.JobDescMsg(
            partition=partition_name,
            name="test-valid-token-user",
            environment=["PATH=/bin/:/sbin/:/usr/bin/:/usr/sbin/"],
            current_working_directory="/tmp/",
        ),
    )

    resp = slurm_distinct_token.post_job_submit(job)
    assert len(resp.errors) == 0
    assert resp.job_id
    jobid = int(resp.job_id)

    assert (distinct_token_user_name + "(") in atf.get_job_parameter(jobid, "UserId")

    # The account and association can't be removed while the job is active.
    atf.wait_for_job_accounted(resp.job_id, "End", r"^\d", fatal=True)


def _get_slurmdb_jobs(data_parser, path, params=None):
    """GET a slurmdb jobs endpoint and return the job records"""
    response = requests.get(
        f"{atf.properties['slurmrestd_url'].rstrip('/')}/slurmdb/{data_parser.name}/{path}",
        headers=atf.properties["slurmrestd-headers"],
        params=params,
        timeout=30,
    )
    assert response.ok, f"GET {path} {params}: {response.status_code} {response.text}"
    body = response.json()
    assert not body["errors"], f"GET {path} {params}: errors: {body['errors']}"
    return body["jobs"]


@pytest.mark.min_data_parser(
    47, reason="truncate_usage_time and not truncating by default were added in v0.0.47"
)
def test_jobs_truncate_usage_time(data_parser, non_admin):
    """slurmdb jobs endpoints do not truncate times unless truncate_usage_time is set"""
    # A finished job to check its times against query windows.
    done_id = atf.submit_job_sbatch('--wrap "sleep 4"', fatal=True)
    atf.wait_for_job_accounted(done_id, "State", "COMPLETED", fatal=True)
    done = _get_slurmdb_jobs(data_parser, f"job/{done_id}")[0]
    start, end = done["time"]["start"], done["time"]["end"]
    assert start and end, f"Job {done_id} should have start and end times"
    later = int(time.time()) + 60
    windows = (
        # The job started before the window.
        {"start_time": start + 2, "end_time": later},
        # The job ended after the window.
        {"start_time": start - 60, "end_time": start + 1},
        # The job ran inside the window.
        {"start_time": start - 60, "end_time": later},
    )

    # Like sacct, neither no flag nor an unrelated flag truncates.
    for window in windows:
        for params in ({}, {"skip_steps": "true"}, {"show_duplicates": "true"}):
            jobs = _get_slurmdb_jobs(data_parser, "jobs", {**window, **params})
            job = next((j for j in jobs if j["job_id"] == done_id), None)
            assert job, f"Job {done_id} should match {window} {params}"
            got = (job["time"]["start"], job["time"]["end"])
            assert got == (start, end), (
                f"Job {done_id} times should not be truncated by {window} "
                f"{params}, got {got} instead of {(start, end)}"
            )

    # Like sacct -T, truncate_usage_time clamps the times to the window.
    for window in windows:
        want = (max(start, window["start_time"]), min(end, window["end_time"]))
        for params in ({}, {"skip_steps": "true"}):
            jobs = _get_slurmdb_jobs(
                data_parser, "jobs", {**window, **params, "truncate_usage_time": "true"}
            )
            job = next((j for j in jobs if j["job_id"] == done_id), None)
            assert job, f"Job {done_id} should match {window} {params}"
            got = (job["time"]["start"], job["time"]["end"])
            assert got == want, (
                f"Job {done_id} times should be truncated to {want} by "
                f"{window} {params}, got {got}"
            )

    # A running job has no end time until a query truncates it to now.
    run_id = atf.submit_job_sbatch('--wrap "sleep infinity"', fatal=True)
    atf.wait_for_job_accounted(run_id, fatal=True)
    for path, params in (
        (f"job/{run_id}", {}),
        (f"job/{run_id}", {"skip_steps": "true"}),
        ("jobs", {}),
        ("jobs", {"job_name": "wrap"}),
    ):
        jobs = _get_slurmdb_jobs(data_parser, path, params)
        job = next((j for j in jobs if j["job_id"] == run_id), None)
        assert job, f"Job {run_id} should be returned by {path} {params}"
        assert (
            job["time"]["end"] == 0
        ), f"Job {run_id} end should not be truncated by {path} {params}"

    for path in (f"job/{run_id}", "jobs"):
        before = int(time.time())
        jobs = _get_slurmdb_jobs(data_parser, path, {"truncate_usage_time": "true"})
        after = int(time.time())
        job = next((j for j in jobs if j["job_id"] == run_id), None)
        assert job, f"Job {run_id} should be returned by {path}"
        end = job["time"]["end"]
        assert before - 2 <= end <= after + 2, (
            f"Job {run_id} end should be truncated to now by {path}, "
            f"got {end} outside {before}..{after}"
        )

    # Like sacct -T, truncate_usage_time also clamps a running job to an
    # explicit window, which must have ended to tell it apart from now.
    for _ in atf.timer(fatal=True):
        run_start = _get_slurmdb_jobs(data_parser, f"job/{run_id}")[0]["time"]["start"]
        if run_start and time.time() > run_start + 2:
            break
    window = {"start_time": run_start + 1, "end_time": run_start + 2}
    for params, want in (
        ({}, (run_start, 0)),
        ({"truncate_usage_time": "true"}, (run_start + 1, run_start + 2)),
    ):
        jobs = _get_slurmdb_jobs(data_parser, "jobs", {**window, **params})
        job = next((j for j in jobs if j["job_id"] == run_id), None)
        assert job, f"Job {run_id} should match {window} {params}"
        got = (job["time"]["start"], job["time"]["end"])
        assert (
            got == want
        ), f"Job {run_id} times should be {want} with {window} {params}, got {got}"


@pytest.mark.min_data_parser(
    47, reason="Not returning duplicate job records by default was added in v0.0.47"
)
def test_jobs_duplicates(data_parser, non_admin):
    """slurmdb jobs endpoints only return duplicate records with show_duplicates"""

    def records(path, params):
        jobs = _get_slurmdb_jobs(data_parser, path, params)
        return [j for j in jobs if j["job_id"] == job_id]

    # A requeued job has a record for each run.
    job_id = atf.submit_job_sbatch('--requeue --wrap "sleep infinity"', fatal=True)
    atf.wait_for_job_state(job_id, "RUNNING", fatal=True)
    atf.run_command(
        f"scontrol requeue {job_id}", user=atf.properties["slurm-user"], fatal=True
    )
    for t in atf.timer(fatal=True):
        dups = records(f"job/{job_id}", {"show_duplicates": "true"})
        if len(dups) >= 2:
            break

    # A requeue always gives the new record a later submit time.
    newest = max(r["time"]["submission"] for r in dups)

    # Like sacct, only the newest record is returned unless duplicates are
    # requested.
    for path, params in (
        (f"job/{job_id}", {}),
        (f"job/{job_id}", {"skip_steps": "true"}),
        ("jobs", {"step": str(job_id)}),
        ("jobs", {"step": str(job_id), "skip_steps": "true"}),
    ):
        jobs = records(path, params)
        assert (
            len(jobs) == 1
        ), f"{path} {params} should return 1 record, got {len(jobs)}"
        submitted = jobs[0]["time"]["submission"]
        assert submitted == newest, (
            f"{path} {params} should return the newest record, submitted at "
            f"{newest}, got the one submitted at {submitted}"
        )

    for path, params in (
        (f"job/{job_id}", {"show_duplicates": "true"}),
        ("jobs", {"step": str(job_id), "show_duplicates": "true"}),
    ):
        found = len(records(path, params))
        assert found >= 2, f"{path} {params} should return 2 or more, got {found}"


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 11),
    reason="Ticket 25590: slurmdb requests that change nothing returned HTTP 304 before 26.11",
)
@pytest.mark.min_data_parser(
    44, reason="The slurmdb job update endpoints were added in v0.0.44"
)
def test_jobs_post_empty_modify_returns_200(data_parser, slurmdb, admin_level):
    """POST of a slurmdb job modify with no modifiable field returns HTTP 200 with a warning, not HTTP 304."""
    from openapi_client.exceptions import ApiException

    job_id = atf.submit_job_sbatch('--wrap "true"', fatal=True)
    for _ in atf.timer(fatal=True):
        if atf.run_command_output(f"sacct -XPnj {job_id} -o JobID", fatal=True):
            break

    try:
        resp = slurmdb.post_jobs_with_http_info(
            openapi_job_modify_req=data_parser.models.OpenapiJobModifyReq(
                job_id_list=[str(job_id)], job_rec=data_parser.models.JobModify()
            )
        )
    except ApiException as e:
        pytest.fail(
            f"empty modify of job {job_id}: raised HTTP {e.status}, expected 200"
        )
    assert resp.status_code == 200, f"empty modify of job {job_id}: {resp.status_code}"
    assert (
        resp.data.errors == []
    ), f"empty modify of job {job_id}: unexpected errors: {resp.data.errors}"
    assert any(
        "reports nothing changed" in w.description for w in resp.data.warnings
    ), f"empty modify of job {job_id}: expected a no-change warning: {resp.data.warnings}"


def test_job_stdio_expanded(slurmdb, create_local_user_assoc):
    """Verify the slurmdb job record exposes raw and expanded stdio paths."""
    # --expand-patterns is a text-only flag for sacct/squeue; the data parser
    # emits the raw and the *_expanded fields unconditionally.
    directory = os.getcwd()
    name = "expandpat"
    stdin_pattern = f"{directory}/restd_%%.in"
    atf.run_command(f"touch '{directory}/restd_%.in'", fatal=True)

    job_id = atf.submit_job_sbatch(
        f"-J {name} -A {account_name} --output={directory}/restd_%j.out"
        f" --error={directory}/restd_%x.err --input={stdin_pattern}"
        f" --wrap 'true'",
        fatal=True,
    )
    # The stdio fields are set at submit time, so the job need not run: waiting
    # for the record to reach the DB is enough, and keeps this test independent
    # of whatever reservations the rest of the module has created.
    atf.wait_for_job_accounted(job_id, fatal=True)

    resp = slurmdb.get_job(str(job_id))
    assert not resp.errors, "Getting the job record should not return errors"
    assert len(resp.jobs) == 1, f"Expected exactly one record for job {job_id}"
    job = resp.jobs[0]

    assert job.stdout == f"{directory}/restd_%j.out", "stdout should be unexpanded"
    assert job.stderr == f"{directory}/restd_%x.err", "stderr should be unexpanded"
    assert job.stdin == stdin_pattern, "stdin should be unexpanded"
    assert (
        job.stdout_expanded == f"{directory}/restd_{job_id}.out"
    ), "stdout_expanded should replace %j with the job id"
    assert (
        job.stderr_expanded == f"{directory}/restd_{name}.err"
    ), "stderr_expanded should replace %x with the job name"
    assert (
        job.stdin_expanded == f"{directory}/restd_%.in"
    ), "stdin_expanded should replace %% with a single percent"

    # The account and association can't be removed while the job is active.
    atf.run_command(f"scancel {job_id}", fatal=True)
    atf.wait_for_job_accounted(job_id, "End", r"^\d", fatal=True)


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 5, 3),
    reason="Ticket 25443: the implicit max_nodes rederive was fixed in 26.05.3",
)
def test_rejected_max_nodes_update_keeps_implicit_bound(data_parser, non_admin):
    """Verify a rejected node count update leaves the implicit max_nodes intact"""

    job_id = atf.submit_job_sbatch(
        f'--hold -n{MAX_NODES_TASKS} -t 1 --wrap "hostname" -o /dev/null',
        fatal=True,
    )
    max_nodes = atf.get_jobs(job_id, use_json=True, fatal=True)[job_id]["max_nodes"][
        "number"
    ]
    assert (
        max_nodes == IMPLICIT_MAX_NODES
    ), f"max_nodes should start implicitly derived as {IMPLICIT_MAX_NODES}"

    # Raising only the minimum leaves max_nodes implicitly derived, which is
    # what lets the next update be rejected by slurmctld
    response = requests.post(
        f"{atf.properties['slurmrestd_url']}/slurm/{data_parser.name}/job/{job_id}",
        headers=atf.properties["slurmrestd-headers"],
        json={"minimum_nodes": MAX_NODES_MIN_NODES},
    )
    assert (
        response.status_code == 200
    ), f"Raising minimum_nodes should return HTTP 200, got {response.status_code}"
    errors = response.json().get("errors")
    assert not errors, f"Raising minimum_nodes should succeed: {errors}"

    # slurmrestd can set maximum_nodes without minimum_nodes, which scontrol
    # cannot, so this is the only way to have slurmctld reject the update
    response = requests.post(
        f"{atf.properties['slurmrestd_url']}/slurm/{data_parser.name}/job/{job_id}",
        headers=atf.properties["slurmrestd-headers"],
        json={"maximum_nodes": MAX_NODES_MIN_NODES - 1},
    )
    assert response.headers.get("content-type", "").startswith(
        "application/json"
    ), f"Expected a JSON response, got {response.headers.get('content-type')}"
    assert response.json().get(
        "errors"
    ), "A maximum_nodes below the minimum should be rejected"

    atf.run_command(
        f"scontrol update jobid={job_id} TasksPerNode={MAX_NODES_TASKS_PER_NODE}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )

    max_nodes = atf.get_jobs(job_id, use_json=True, fatal=True)[job_id]["max_nodes"][
        "number"
    ]
    assert max_nodes == REDERIVED_MAX_NODES, (
        f"max_nodes should be rederived as "
        f"ROUNDUP({MAX_NODES_TASKS}, {MAX_NODES_TASKS_PER_NODE})="
        f"{REDERIVED_MAX_NODES}, but is {max_nodes}"
    )


def _job_submit_request(data_parser, **fields):
    """Returns a minimal batch job submission with the given job fields."""
    return data_parser.models.JobSubmitReq(
        script="#!/bin/bash\ndate\n",
        job=data_parser.models.JobDescMsg(
            environment=["PATH=/bin"],
            current_working_directory="/tmp",
            standard_output="/dev/null",
            **fields,
        ),
    )


def _kill_jobs_request(data_parser, job_id_str):
    """Returns a request to cancel the job named by job_id_str."""
    return data_parser.models.KillJobsMsg(jobs=[job_id_str])


# slurmrestd answered HTTP 500 for these rejections before 26.11
job_422_fixed = pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 11),
    reason="Ticket 25423: slurmrestd answered HTTP 500 instead of 422 for the job array error codes added in 26.11",
)


@pytest.fixture
def array_job_id(non_admin):
    """Submits a held job array and returns its job id.

    non_admin cancels it.
    """
    yield atf.submit_job_sbatch(
        f"-a 0-{array_size - 1} -t5 --hold --wrap 'sleep infinity'",
        fatal=True,
    )


def _array_task_ids(job_id):
    """Returns the sorted task ids of a job array that were not cancelled."""
    return sorted(
        atf.run_command_output(
            f"squeue --noheader --jobs={job_id} --array --Format=ArrayTaskId",
            fatal=True,
        ).split()
    )


def _assert_rejected_422(slurm, request, response_type, what):
    """Asserts that request answers 422 with one error that says why."""
    from openapi_client.api_response import ApiResponse
    from openapi_client.exceptions import ApiException

    try:
        request()
        pytest.fail(f"{what} should have been rejected")
    except ApiException as e:
        assert e.status == 422, f"{what} answered {e.status}: {e.body}"
        response = slurm.api_client.deserialize(
            response=ApiResponse(data=e.body), response_type=response_type
        )
        assert len(response.errors) == 1, f"{what} should report one error"
        assert response.errors[0].error, f"{what} should describe its error"
        assert not response.warnings, f"{what} should warn about nothing"


@job_422_fixed
@pytest.mark.parametrize("fields", INVALID_ARRAY_FIELDS)
def test_invalid_job_returns_422(data_parser, slurm, non_admin, fields):
    """Verify a job rejected for its array answers 422, and says why."""
    _assert_rejected_422(
        slurm,
        lambda: slurm.post_job_submit_with_http_info(
            _job_submit_request(data_parser, **fields)
        ),
        data_parser.model_name("OpenapiJobSubmitResponse"),
        fields,
    )


@job_422_fixed
@pytest.mark.min_data_parser(46, reason="max_pids was added in v0.0.46")
def test_invalid_max_pids_returns_422(data_parser, slurm, non_admin):
    """Verify a job with a max_pids of 0, which would let no process start,
    answers 422, and says why."""
    fields = {"max_pids": {"set": True, "infinite": False, "number": 0}}
    _assert_rejected_422(
        slurm,
        lambda: slurm.post_job_submit_with_http_info(
            _job_submit_request(data_parser, **fields)
        ),
        data_parser.model_name("OpenapiJobSubmitResponse"),
        fields,
    )


@job_422_fixed
def test_valid_array_returns_200(data_parser, slurm, non_admin):
    """Verify an accepted job still answers 200."""
    response = slurm.post_job_submit(
        _job_submit_request(data_parser, array=f"0-{array_size - 1}")
    )
    assert len(response.errors) == 0, f"submission reported {response.errors}"
    assert response.job_id, "submission should return a job id"


@job_422_fixed
@pytest.mark.parametrize("expr", INVALID_ARRAY_IDS)
def test_invalid_array_id_signal_returns_422(data_parser, slurm, array_job_id, expr):
    """Verify signalling an invalid array task id answers 422 and cancels nothing."""
    max_array_size = atf.get_config_parameter("MaxArraySize")
    job_id_str = f"{array_job_id}{expr.format(max=max_array_size)}"
    _assert_rejected_422(
        slurm,
        lambda: slurm.delete_jobs_with_http_info(
            _kill_jobs_request(data_parser, job_id_str)
        ),
        data_parser.model_name("OpenapiKillJobsResp"),
        job_id_str,
    )
    assert _array_task_ids(array_job_id) == [
        str(task_id) for task_id in range(array_size)
    ], f"Signalling {job_id_str} should leave every task of {array_job_id}"


@job_422_fixed
def test_valid_array_id_signal_returns_200(data_parser, slurm, array_job_id):
    """Verify signalling a valid array task id answers 200 and cancels it."""
    cancelled = array_size - 1
    response = slurm.delete_jobs(
        _kill_jobs_request(data_parser, f"{array_job_id}_{cancelled}")
    )
    assert len(response.errors) == 0, f"signal reported {response.errors}"
    assert _array_task_ids(array_job_id) == [
        str(task_id) for task_id in range(cancelled)
    ], f"Only task {cancelled} of {array_job_id} should have been cancelled"


def _job_name_desc(data_parser, name, environment=JOB_NAME_ENV):
    return data_parser.models.JobDescMsg(
        name=name,
        environment=environment,
        current_working_directory=os.getcwd(),
        standard_output="job.out",
    )


def _submit_job_name_job(data_parser, slurm, **job):
    """Submits a batch job running PRINT_JOB_NAMES and waits for it to end."""
    resp = slurm.post_job_submit(
        data_parser.models.JobSubmitReq(
            script=f"#!/bin/bash\n{PRINT_JOB_NAMES}\n", **job
        )
    )
    assert not resp.errors, f"Job submission should succeed: {resp.errors}"
    job_id = int(resp.job_id)
    atf.properties["submitted-jobs"].append(job_id)
    atf.wait_for_job_state(job_id, "COMPLETED", fatal=True)


@pytest.mark.parametrize("name", ["job_name", "job name with spaces"])
def test_job_name(data_parser, slurm, non_admin, name):
    """Verify SLURM_JOB_NAME is the job name, not the client's value"""
    _submit_job_name_job(data_parser, slurm, job=_job_name_desc(data_parser, name))
    atf.assert_file_contents("job.out", f"SLURM_JOB_NAME={name}")


def test_het_job_name(data_parser, slurm, non_admin):
    """Verify SLURM_JOB_NAME and its per-component variants for het jobs"""
    _submit_job_name_job(
        data_parser,
        slurm,
        jobs=[
            _job_name_desc(data_parser, "het0_name"),
            _job_name_desc(data_parser, "het1_name"),
        ],
    )

    # The batch script gets the name of the first component
    atf.assert_file_contents(
        "job.out",
        "SLURM_JOB_NAME=het0_name\n"
        "SLURM_JOB_NAME_HET_GROUP_0=het0_name\n"
        "SLURM_JOB_NAME_HET_GROUP_1=het1_name",
    )


@pytest.mark.parametrize(
    "environment,expected",
    [(JOB_NAME_ENV, "SLURM_JOB_NAME=client_name"), (["PATH=/bin:/usr/bin"], "")],
    ids=["client_env", "no_client_env"],
)
def test_no_job_name(data_parser, slurm, non_admin, environment, expected):
    """Verify Slurm does not set SLURM_JOB_NAME when the job has no name"""
    _submit_job_name_job(
        data_parser,
        slurm,
        job=_job_name_desc(data_parser, None, environment=environment),
    )
    atf.assert_file_contents("job.out", expected)
