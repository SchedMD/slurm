############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test slurmrestd QOS, TRES, cluster and other slurmdbd requests."""

import random

import pytest

import atf

pytestmark = pytest.mark.slow

local_user_name = atf.get_user_name()

random.seed()

cluster_name = f"test-cluster-{random.randrange(0, 99999999999)}"
cluster2_name = f"{cluster_name}-2"
user_name = f"test-user-{random.randrange(0, 99999999999)}"
account_name = f"test-account-{random.randrange(0, 99999999999)}"
account2_name = f"{account_name}-2"
coord_name = f"{user_name}-commander"
qos_name = f"test-qos-{random.randrange(0, 99999999999)}"
qos2_name = f"{qos_name}-2"

req_node_count = 10

# The data_parser versions to test, all loaded by the same slurmrestd
data_parsers = atf.get_supported_data_parsers()


@pytest.fixture(scope="module", autouse=True)
def setup():
    global local_cluster_name
    openapi_plugins = "slurmctld,slurmdbd"
    if atf.get_version("sbin/slurmrestd") >= (25, 11):
        # openapi/util was added in 25.11
        openapi_plugins += ",util"
    atf.require_slurmrestd(openapi_plugins, data_parsers)

    atf.require_accounting(modify=True)
    atf.require_nodes(req_node_count)
    atf.require_config_parameter("AllowNoDefAcct", "Yes", source="slurmdbd")
    atf.require_config_parameter("TrackWCKey", "Yes", source="slurmdbd")
    atf.require_config_parameter("TrackWCKey", "Yes")
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt")
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt", source="slurmdbd")
    atf.require_slurm_running()

    # Setup OpenAPI client with OpenAPI-Generator once Slurm(restd) is running
    atf.require_openapi_generator("7.3.0")

    # Conf reliant variables (put here to avert --auto-config errors)
    local_cluster_name = atf.get_config_parameter("ClusterName")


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
def create_users(create_accounts):
    atf.run_command(
        f"sacctmgr -i create user {user_name} cluster={local_cluster_name} account={account_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
    )

    yield

    atf.cancel_all_jobs()
    _delete_user(f"{user_name} cluster={local_cluster_name} account={account_name}")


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


@pytest.fixture(scope="function")
def create_coords(create_users):
    atf.run_command(
        f"sacctmgr -i create user {coord_name} cluster={local_cluster_name} account={account2_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
    )

    yield

    atf.cancel_all_jobs()
    _delete_user(f"{coord_name} cluster={local_cluster_name} account={account2_name}")


def test_db_diag(slurmdb, admin_level):
    resp = slurmdb.get_diag()
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.statistics.time_start > 0


def test_db_clusters(data_parser, slurmdb, admin_level):

    clusters = data_parser.models.OpenapiClustersResp(
        clusters=[
            data_parser.models.ClusterRec(
                name=cluster_name,
            ),
            data_parser.models.ClusterRec(
                name=cluster2_name,
            ),
        ]
    )

    resp = slurmdb.post_clusters(openapi_clusters_resp=clusters)
    assert not resp.warnings
    assert len(resp.errors) == 0

    resp = slurmdb.get_clusters()
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.clusters

    resp = slurmdb.get_cluster(cluster_name)
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.clusters
    for cluster in resp.clusters:
        assert cluster.name == cluster_name
        assert not cluster.nodes

    resp = slurmdb.get_cluster(cluster2_name)
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.clusters
    for cluster in resp.clusters:
        assert cluster.name == cluster2_name
        assert not cluster.nodes

    resp = slurmdb.delete_cluster(cluster_name)
    assert len(resp.errors) == 0

    resp = slurmdb.delete_cluster(cluster2_name)
    assert len(resp.errors) == 0

    resp = slurmdb.get_cluster(cluster_name)
    assert len(resp.warnings) > 0
    assert len(resp.errors) == 0
    assert not resp.clusters

    resp = slurmdb.get_cluster(cluster2_name)
    assert len(resp.warnings) > 0
    assert len(resp.errors) == 0
    assert not resp.clusters


def test_db_qos(data_parser, slurmdb, create_coords, admin_level):

    qos = data_parser.models.OpenapiSlurmdbdQosResp(
        qos=[
            data_parser.models.Qos(
                description="test QOS",
                flags=[
                    "PARTITION_MAXIMUM_NODE",
                    "PARTITION_TIME_LIMIT",
                    "ENFORCE_USAGE_THRESHOLD",
                    "NO_RESERVE",
                    "DENY_LIMIT",
                    "OVERRIDE_PARTITION_QOS",
                    "NO_DECAY",
                ],
                limits=dict(
                    min=dict(
                        tres=dict(
                            per=dict(
                                job=[
                                    data_parser.models.Tres(
                                        type="cpu",
                                        count=100,
                                    ),
                                    data_parser.models.Tres(
                                        type="memory",
                                        count=100000,
                                    ),
                                ],
                            ),
                        ),
                    ),
                ),
                name=qos_name,
                preempt=dict(
                    exempt_time=dict(set=True, number=199),
                ),
                priority=dict(number=180, set=True),
                usage_factor=dict(
                    set=True,
                    number=82382.23823,
                ),
                usage_threshold=dict(
                    set=True,
                    number=929392.33,
                ),
            ),
            data_parser.models.Qos(
                description="test QOS 2",
                name=qos2_name,
            ),
        ]
    )

    resp = slurmdb.post_qos(openapi_slurmdbd_qos_resp=qos)
    assert not resp.warnings
    assert len(resp.errors) == 0

    resp = slurmdb.get_qos()
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.qos

    resp = slurmdb.get_single_qos(qos_name)
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.qos
    for qos in resp.qos:
        assert qos.description == "test QOS"
        assert qos.flags
        for flag in qos.flags:
            assert flag in [
                "PARTITION_MAXIMUM_NODE",
                "PARTITION_TIME_LIMIT",
                "ENFORCE_USAGE_THRESHOLD",
                "NO_RESERVE",
                "DENY_LIMIT",
                "OVERRIDE_PARTITION_QOS",
                "NO_DECAY",
            ]
        assert qos.limits.min.tres.per.job
        for tres in qos.limits.min.tres.per.job:
            assert tres.type == "cpu" or tres.type == "memory"
            if tres.type == "cpu":
                assert tres.count == 100
            if tres.type == "memory":
                assert tres.count == 100000
        assert qos.name == qos_name
        assert qos.preempt.exempt_time.set
        assert qos.preempt.exempt_time.number == 199
        assert qos.priority.set
        assert qos.priority.number == 180
        assert qos.usage_factor.set
        assert qos.usage_factor.number == 82382.23823
        assert qos.usage_threshold.set
        assert qos.usage_threshold.number == 929392.33

    resp = slurmdb.get_single_qos(qos2_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.qos
    for qos in resp.qos:
        assert qos.description == "test QOS 2"
        assert not qos.flags
        assert not qos.limits.min.tres.per.job
        assert qos.name == qos2_name
        assert not qos.preempt.exempt_time.set
        assert qos.priority.set
        assert qos.priority.number == 0
        assert qos.usage_factor.set
        assert qos.usage_factor.number == 1
        assert not qos.usage_threshold.set

    resp = slurmdb.delete_single_qos(qos_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0

    resp = slurmdb.get_single_qos(qos_name)
    assert len(resp.warnings) > 0
    assert len(resp.errors) == 0
    assert not resp.qos

    resp = slurmdb.delete_single_qos(qos2_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0

    resp = slurmdb.get_single_qos(qos2_name)
    assert len(resp.warnings) > 0
    assert len(resp.errors) == 0
    assert not resp.qos


def test_db_tres(slurmdb):
    resp = slurmdb.get_tres()
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0


def test_db_config(slurmdb, admin_level):
    resp = slurmdb.get_config()
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 11),
    reason="Ticket 25590: slurmdb requests that change nothing returned HTTP 304 before 26.11",
)
@pytest.mark.parametrize(
    "entity,removed_field",
    [
        ("account", "removed_accounts"),
        ("user", None),
        ("wckey", "deleted_wckeys"),
        ("qos", "removed_qos"),
        ("cluster", "deleted_clusters"),
        ("association", "removed_associations"),
        ("associations", "removed_associations"),
    ],
)
def test_delete_nonexistent_returns_200(
    data_parser, slurmdb, admin_level, entity, removed_field
):
    """DELETE of a nonexistent entity returns HTTP 200 with a warning, not HTTP 304."""
    ApiException = data_parser.openapi_client.ApiException

    bad = f"nonexistent-{random.randrange(0, 99999999999)}"

    deletes = {
        "account": lambda: slurmdb.delete_account_with_http_info(bad),
        "user": lambda: slurmdb.delete_user_with_http_info(bad),
        "wckey": lambda: slurmdb.delete_wckey_with_http_info(bad),
        "qos": lambda: slurmdb.delete_single_qos_with_http_info(bad),
        "cluster": lambda: slurmdb.delete_cluster_with_http_info(bad),
        "association": lambda: slurmdb.delete_association_with_http_info(
            cluster=local_cluster_name, account=bad, user=bad
        ),
        "associations": lambda: (
            slurmdb.delete_associations_with_http_info(
                cluster=local_cluster_name, account=bad, user=bad
            )
        ),
    }

    # The generated client raises ApiException for any non-2xx status.
    try:
        resp = deletes[entity]()
    except ApiException as e:
        pytest.fail(f"DELETE {entity}: raised HTTP {e.status}, expected 200")
    assert resp.status_code == 200, f"DELETE {entity}: {resp.status_code}"
    assert (
        resp.data.errors == []
    ), f"DELETE {entity}: unexpected errors: {resp.data.errors}"
    assert any(
        "found nothing" in w.description for w in resp.data.warnings
    ), f"DELETE {entity}: expected a 'found nothing' warning: {resp.data.warnings}"

    # The removed-entity list is required on a DELETE 200 response, so it must
    # be present and empty rather than omitted when nothing matched.
    if removed_field is not None:
        assert (
            getattr(resp.data, removed_field) == []
        ), f"DELETE {entity}: expected an empty {removed_field}"
