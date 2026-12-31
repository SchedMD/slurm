############################################################################
# Copyright (C) 2026 Advanced Micro Devices, Inc. All rights reserved.
############################################################################
"""Test that a sibling cluster accepts a federated job when associations
are enforced.

The other federation tests forward jobs to a sibling but leave
AccountingStorageEnforce unset, so a failed association lookup on the
receiving cluster is not fatal and the job is created anyway. This module
sets AccountingStorageEnforce and DisableRootJobs, under which a sibling
submission that is not made as the job owner is rejected with

  _job_create: invalid account or partition for User=Unknown
  (UID=<SlurmUser>,Level=Internal), account '...', and partition '...'

and the job only ever runs on the origin cluster.
"""

import pytest

import atf

pytestmark = pytest.mark.slow

# The names of the clusters, set by setup()
cls1 = cls2 = None

account_name = "test_133_19_acct"


@pytest.fixture(scope="module", autouse=True)
def setup():
    global cls1, cls2

    cls1, cls2 = atf.require_multicluster(2, federation=True)

    for _ in atf.foreach_cluster():
        atf.require_nodes(1)
        atf.require_config_parameter("AccountingStorageEnforce", "associations,limits")
        atf.require_config_parameter("DisableRootJobs", "YES")
        atf.require_config_parameter("MinJobAge", 60, ">=")

    atf.require_slurm_running()

    # With enforcement on, the submitting user needs an association on every
    # cluster of the federation.
    user_name = atf.get_user_name()
    slurm_user = atf.properties["slurm-user"]
    for cluster in (cls1, cls2):
        atf.run_command(
            f"sacctmgr -i add account {account_name} cluster={cluster}",
            user=slurm_user,
            fatal=True,
        )
        atf.run_command(
            f"sacctmgr -i add user {user_name} account={account_name}"
            f" cluster={cluster}",
            user=slurm_user,
            fatal=True,
        )

    # Cluster features let the filler job be pinned to the origin cluster
    for cluster, feature in ((cls1, "fa"), (cls2, "fb")):
        atf.run_command(
            f"sacctmgr -i modify cluster {cluster} set features={feature}",
            user=slurm_user,
            fatal=True,
        )
    atf.wait_for_federation_sync()

    yield

    atf.run_command(f"scancel -M{cls1},{cls2} --user {user_name}")


def _wait_running_cluster(job_id, clusters, timeout=180):
    """Wait for job_id to run and return the cluster it is running on."""
    atf.wait_for_job_state(
        job_id,
        "RUNNING",
        siblings=True,
        clusters=clusters,
        timeout=timeout,
        fatal=True,
    )
    running = atf.get_job_clusters(job_id, "RUNNING", clusters=clusters)
    assert (
        len(running) == 1
    ), f"Job {job_id} should be running on exactly one cluster ({running})"
    return running[0]


@pytest.fixture(scope="function")
def filled_origin():
    """Fill cls1 so that the next job cannot start there."""
    job_id = atf.submit_job_sbatch(
        f"-N1 --exclusive -A {account_name} --cluster-constraint=fa"
        " --output=/dev/null --error=/dev/null --wrap 'sleep infinity'",
        fatal=True,
    )
    # The filler is constrained to cls1, so no sibling record is expected
    assert (
        _wait_running_cluster(job_id, cls1) == cls1
    ), f"Filler job {job_id} should be running on {cls1}"

    yield

    atf.run_command(f"scancel -M{cls1} {job_id}")


def test_sibling_accepts_job(filled_origin):
    """A job the origin cannot run should be forwarded to the sibling."""

    # No -M, so the federation has to place the job
    job_id = atf.submit_job_sbatch(
        f"-N1 --exclusive -A {account_name}"
        " --output=/dev/null --error=/dev/null --wrap 'sleep 30'",
        fatal=True,
    )

    run_cluster = _wait_running_cluster(job_id, f"{cls1},{cls2}")
    assert run_cluster == cls2, (
        f"Job {job_id} should have been forwarded to the sibling {cls2},"
        f" but it ran on {run_cluster}"
    )


def test_sibling_job_keeps_its_owner(filled_origin):
    """A forwarded job should belong to the submitting user on the sibling,
    and be charged to the account it was submitted with."""

    user_name = atf.get_user_name()
    job_id = atf.submit_job_sbatch(
        f"-N1 --exclusive -A {account_name}"
        " --output=/dev/null --error=/dev/null --wrap 'sleep 30'",
        fatal=True,
    )

    assert (
        _wait_running_cluster(job_id, f"{cls1},{cls2}") == cls2
    ), f"Job {job_id} should have been forwarded to the sibling {cls2}"

    output = atf.run_command_output(
        f"scontrol -M{cls2} -a --local show job {job_id}", fatal=True
    )
    assert (
        f"UserId={user_name}(" in output
    ), f"Job {job_id} on {cls2} should be owned by {user_name} ({output})"
    assert (
        f"Account={account_name}" in output
    ), f"Job {job_id} on {cls2} should be charged to {account_name} ({output})"
