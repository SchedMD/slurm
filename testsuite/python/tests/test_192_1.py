############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""A node keeps its MCS label across a reconfigure or slurmctld restart.

With MCSParameters=select a node running labeled jobs carries their MCS label,
and only jobs with the same label can use the node. slurmctld rebuilds the
label from the running jobs when it loads its state. If that rebuild is skipped
the node is left with no label and running jobs, which no labeled job may use,
so the free resources of the node stay idle until its jobs end.

This checks, with mcs/user (the label is the job's user name):
 - a node running a job keeps that job's label after `scontrol reconfigure`
   and after a slurmctld restart;
 - a job with the same label can still use the free resources of the node;
 - a job with another label stays pending;
   (these two need a SelectType that shares nodes, so select/linear only
   checks the label);
 - slurmctld keeps working with the mcs plugin after a reconfigure that fails
   because slurm.conf is invalid;
 - the label is dropped when the mcs plugin is disabled by a reconfigure, so
   the node no longer rejects jobs.
"""

import pytest

import atf

JOB_SLEEP = 600
INVALID_OPTION = "InvalidOptionForTest192"


pytestmark = pytest.mark.skipif(
    atf.properties["test-user"] == atf.properties["slurm-user"],
    reason="Issue 51588: needs two different users to get two MCS labels",
)


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_nodes(1, [("CPUs", 4), ("RealMemory", 100)])
    atf.require_config_parameter("MCSPlugin", "mcs/user")
    atf.require_config_parameter_includes("MCSParameters", "enforced")
    atf.require_config_parameter_includes("MCSParameters", "select")
    atf.require_slurm_running()


@pytest.fixture(scope="module")
def node_name():
    return list(atf.get_nodes(quiet=True, fatal=True).keys())[0]


@pytest.fixture(scope="module")
def owner():
    return atf.properties["test-user"]


@pytest.fixture(scope="module")
def other_user():
    return atf.properties["slurm-user"]


def _xfail_if_unfixed():
    """The node label was lost on reconfigure and restart before 26.11.1."""
    if atf.get_version("sbin/slurmctld") < (26, 11, 1):
        pytest.xfail(
            "Issue 51588: node MCS label lost on reconfigure/restart, fixed in 26.11.1"
        )


def _submit(node_name, user):
    return atf.submit_job_sbatch(
        f'-w {node_name} -n1 --mem=1 --wrap "sleep {JOB_SLEEP}"',
        user=user,
        fatal=True,
    )


def _wait_for_node_label(node_name, label):
    """Wait for the node label; label None means the node has no label."""
    current = None
    for _ in atf.timer():
        current = atf.get_node_parameter(node_name, "mcs_label", fatal=True) or None
        if current == label:
            break
    else:
        pytest.fail(f"Node {node_name} should have MCS_label={label}, got {current}")


def _node_can_be_shared():
    """select/linear allocates whole nodes, so two jobs cannot share one."""
    select_type = atf.get_config_parameter("SelectType", default="", live=False)
    return select_type != "select/linear"


def _check_node_sharing(node_name, owner, other_user):
    """The owner's label is kept, the owner can share the node, others cannot."""
    _wait_for_node_label(node_name, owner)
    if not _node_can_be_shared():
        return

    same_label_job = _submit(node_name, owner)
    atf.wait_for_job_state(same_label_job, "RUNNING", fatal=True)

    other_label_job = _submit(node_name, other_user)
    atf.wait_for_job_state(
        other_label_job, "PENDING", desired_reason="Resources", fatal=True
    )


def test_label_kept_after_reconfigure(node_name, owner, other_user):
    """A reconfigure must not clear the label of a node with running jobs."""
    _xfail_if_unfixed()
    first_job = _submit(node_name, owner)
    atf.wait_for_job_state(first_job, "RUNNING", fatal=True)
    _wait_for_node_label(node_name, owner)

    atf.run_command(
        "scontrol reconfigure", fatal=True, user=atf.properties["slurm-user"]
    )

    _check_node_sharing(node_name, owner, other_user)


def test_label_kept_after_slurmctld_restart(node_name, owner, other_user):
    """A slurmctld restart must not clear the label of a node with running jobs."""
    _xfail_if_unfixed()
    first_job = _submit(node_name, owner)
    atf.wait_for_job_state(first_job, "RUNNING", fatal=True)
    _wait_for_node_label(node_name, owner)

    atf.restart_slurmctld(quiet=True)

    _check_node_sharing(node_name, owner, other_user)


def test_failed_reconfigure_keeps_mcs_working(node_name, owner, other_user):
    """A reconfigure that fails must leave the mcs plugin initialized."""
    first_job = _submit(node_name, owner)
    atf.wait_for_job_state(first_job, "RUNNING", fatal=True)
    _wait_for_node_label(node_name, owner)

    config_file = f"{atf.properties['cluster'].config_dir}/slurm.conf"
    slurm_user = atf.properties["slurm-user"]
    original = atf.run_command_output(
        f"cat {config_file}", user=slurm_user, fatal=True, quiet=True
    )

    # scontrol parses slurm.conf too, so it cannot ask for the reconfigure.
    # The new slurmctld refuses the unknown option and the running one resumes
    # operation without reading slurm.conf again.
    # slurm.conf may not end with a newline, start the option on its own line
    atf.run_command(
        f"(echo; echo {INVALID_OPTION}=1) >> {config_file}",
        user=slurm_user,
        fatal=True,
        quiet=True,
    )
    try:
        slurmctld_pid = atf.cluster_pids("slurmctld")[0]
        atf.run_command(
            f"kill -HUP {slurmctld_pid}", user=slurm_user, fatal=True, quiet=True
        )
        for _ in atf.timer(fatal=True):
            if "Resuming operation, reconfigure failed" in atf.get_log(
                "slurmctld", fatal=True
            ):
                break
    finally:
        atf.run_command(
            f"cat > {config_file}",
            input=original,
            user=slurm_user,
            fatal=True,
            quiet=True,
        )

    assert atf.is_slurmctld_running(quiet=True), "slurmctld should keep running"
    _check_node_sharing(node_name, owner, other_user)


def test_label_dropped_when_mcs_disabled(node_name, owner, other_user):
    """Disabling mcs and reconfiguring must not leave the node labeled."""
    first_job = _submit(node_name, owner)
    atf.wait_for_job_state(first_job, "RUNNING", fatal=True)
    _wait_for_node_label(node_name, owner)

    # slurm.conf is invalid with MCSParameters but no MCSPlugin, and unsetting
    # only MCSParameters already drops the label, so remove both and reconfigure
    # once. set_config_parameter() reconfigures after every change.
    config_file = f"{atf.properties['cluster'].config_dir}/slurm.conf"
    slurm_user = atf.properties["slurm-user"]
    atf.run_command(
        f"sed -i -E '/^\\s*MCS(Plugin|Parameters)\\s*=/Id' {config_file}",
        user=slurm_user,
        fatal=True,
        quiet=True,
    )
    atf.run_command("scontrol reconfigure", user=slurm_user, fatal=True, quiet=True)

    _wait_for_node_label(node_name, None)

    if not _node_can_be_shared():
        return
    other_label_job = _submit(node_name, other_user)
    atf.wait_for_job_state(other_label_job, "RUNNING", fatal=True)
