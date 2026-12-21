############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test PrivateData=jobs with MCSParameters=privatedata."""

import pytest

import atf

acct = "test-acct-177-5"
other_acct = f"{acct}-2"
test_user = atf.properties["test-user"]
slurm_user = atf.properties["slurm-user"]

pytestmark = [
    # SlurmUser and root always see everything.
    pytest.mark.skipif(
        atf.properties["test-user-uid"] == 0 or test_user == slurm_user,
        reason="Issue 50564: test-user must not be SlurmUser or root",
    ),
    # Before 26.05, sprio from a regular user with mcs/account privatedata
    # aborts a developer-build slurmctld, so the xfail does not run the test.
    pytest.mark.xfail(
        atf.get_version() < (26, 5),
        reason="Issue 51376: sprio from a user aborts slurmctld with MCS privatedata",
        run=False,
    ),
]


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_accounting(modify=True)
    # Without it, mcs/account lets any user use any label.
    atf.require_config_parameter_includes("AccountingStorageEnforce", "associations")
    atf.require_config_parameter_includes("PrivateData", "jobs")
    atf.require_config_parameter("MCSPlugin", "mcs/account")
    atf.require_config_parameter_includes("MCSParameters", "enforced")
    atf.require_config_parameter_includes("MCSParameters", "privatedata")
    atf.require_config_parameter("PriorityType", "priority/multifactor")
    atf.require_sudo_rights()
    atf.require_slurm_running()

    atf.run_command(
        f"sacctmgr -i add account {acct},{other_acct}",
        user=slurm_user,
        fatal=True,
    )
    atf.run_command(
        f"sacctmgr -i add user {test_user},{slurm_user} account={acct}",
        user=slurm_user,
        fatal=True,
    )
    atf.run_command(
        f"sacctmgr -i add user {slurm_user} account={other_acct}",
        user=slurm_user,
        fatal=True,
    )
    for _ in atf.timer(fatal=True):
        output = atf.run_command_output(
            f"scontrol show assoc_mgr users={test_user},{slurm_user} flags=assoc",
            user=slurm_user,
            fatal=True,
        )
        if (
            f"Account={acct} UserName={test_user}(" in output
            and f"Account={other_acct} UserName={slurm_user}(" in output
        ):
            break


@pytest.fixture
def jobs():
    blocker = atf.submit_job_sbatch(
        f'--exclusive -A {acct} -o /dev/null --wrap "sleep infinity"',
        user=slurm_user,
        fatal=True,
    )
    atf.wait_for_job_state(blocker, "RUNNING", user=slurm_user, fatal=True)
    node = atf.get_job_parameter(blocker, "NodeList", user=slurm_user, fatal=True)

    # Pending and not held, so sprio lists them.
    shared_job = atf.submit_job_sbatch(
        f'-w {node} -A {acct} -o /dev/null --wrap "sleep infinity"',
        user=slurm_user,
        fatal=True,
    )
    other_job = atf.submit_job_sbatch(
        f'-w {node} -A {other_acct} -o /dev/null --wrap "sleep infinity"',
        user=slurm_user,
        fatal=True,
    )
    for _ in atf.timer(fatal=True):
        if {shared_job, other_job} <= prio_jobs_seen_by(slurm_user):
            break
    return shared_job, other_job


def prio_jobs_seen_by(user):
    result = atf.run_command("sprio -h -o %i", user=user)
    assert result["exit_code"] == 0, f"sprio failed for {user}"
    return {int(job_id) for job_id in result["stdout"].split()}


def test_sprio(jobs):
    """Verify sprio shows a user only the jobs with an MCS label it can use."""

    shared_job, other_job = jobs
    for job_id, account in ((shared_job, acct), (other_job, other_acct)):
        assert (
            atf.get_job_parameter(job_id, "MCS_label", user=slurm_user, fatal=True)
            == account
        ), f"Job {job_id} should have its account as MCS label"

    seen = prio_jobs_seen_by(test_user)
    assert shared_job in seen, "A user should see the jobs labeled with its account"
    assert (
        other_job not in seen
    ), "A user should not see the jobs labeled with another account"
