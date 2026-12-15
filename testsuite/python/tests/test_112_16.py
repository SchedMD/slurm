############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test slurmrestd association requests of all data_parser versions."""

import random

import pytest
import requests

import atf

pytestmark = pytest.mark.slow

local_user_name = atf.get_user_name()

random.seed()

user_name = f"test-user-{random.randrange(0, 99999999999)}"
user_name2 = f"{user_name}-2"
account_name = f"test-account-{random.randrange(0, 99999999999)}"
account2_name = f"{account_name}-2"
account3_name = f"{account_name}-3"
coord_name = f"{user_name}-commander"
qos_name = f"test-qos-{random.randrange(0, 99999999999)}"
qos2_name = f"{qos_name}-2"
flags_user_name = f"{user_name}-flags"
flags_account_name = f"{account_name}-flags"
flags_account2_name = f"{flags_account_name}-2"

req_node_count = 10

# The data_parser versions to test, all loaded by the same slurmrestd
data_parsers = atf.get_supported_data_parsers()


@pytest.fixture(scope="module", autouse=True)
def setup():
    global local_cluster_name, partition_name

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


@pytest.fixture(scope="function")
def create_qos(create_coords):
    atf.run_command(
        f"sacctmgr -i create qos {qos_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
    )
    atf.run_command(
        f"sacctmgr -i create qos {qos2_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
    )

    yield

    atf.run_command(
        f"sacctmgr -i delete qos {qos_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
    )
    atf.run_command(
        f"sacctmgr -i delete qos {qos2_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
    )


@pytest.fixture(scope="function")
def cleanup_created_user2():
    yield
    atf.run_command(
        f"sacctmgr -i delete user {user_name2} "
        f"cluster={local_cluster_name} account={account_name}",
        user=atf.properties["slurm-user"],
    )


@pytest.fixture(scope="function")
def cleanup_created_account3():
    yield
    atf.run_command(
        f"sacctmgr -i delete account {account3_name}",
        user=atf.properties["slurm-user"],
    )


def test_db_assoc(data_parser, slurmdb, create_coords, create_qos, admin_level):
    # shares_raw changed from an integer to a struct in v0.0.46
    def shares(number):
        if data_parser.number >= 46:
            return data_parser.models.SharesStruct(set=True, number=number)
        return number

    def assert_shares(assoc, number):
        if data_parser.number >= 46:
            assert assoc.shares_raw.set
            assert not assoc.shares_raw.parent
            assert (
                assoc.shares_raw.number == number
            ), f"shares_raw of {assoc.account} should be {number}"
        else:
            assert (
                assoc.shares_raw == number
            ), f"shares_raw of {assoc.account} should be {number}"

    associations = data_parser.models.OpenapiAssocsResp(
        associations=[
            data_parser.models.Assoc(
                account=account_name,
                cluster=local_cluster_name,
                default=dict(
                    qos=qos_name,
                ),
                flags=[],
                max=dict(
                    jobs=dict(
                        per=dict(
                            wall_clock=dict(
                                set=True,
                                number=150,
                            )
                        ),
                    ),
                ),
                min=dict(
                    priority_threshold=dict(
                        set=True,
                        number=10,
                    )
                ),
                partition=partition_name,
                priority=dict(number=9, set=True),
                qos=[qos_name, qos2_name],
                shares_raw=shares(23),
                user=user_name,
            ),
            data_parser.models.Assoc(
                account=account_name,
                cluster=local_cluster_name,
                default=dict(
                    qos=qos_name,
                ),
                flags=[],
                max=dict(
                    jobs=dict(
                        per=dict(
                            wall_clock=dict(
                                set=True,
                                number=150,
                            )
                        ),
                    ),
                ),
                min=dict(
                    priority_threshold=dict(
                        set=True,
                        number=10,
                    )
                ),
                priority=dict(number=9, set=True),
                qos=[qos_name, qos2_name],
                shares_raw=shares(23),
                user=user_name,
            ),
            data_parser.models.Assoc(
                account=account2_name,
                cluster=local_cluster_name,
                default=dict(
                    qos=qos2_name,
                ),
                flags=[],
                max=dict(
                    jobs=dict(
                        per=dict(
                            wall_clock=dict(
                                set=True,
                                number=50,
                            )
                        ),
                    ),
                ),
                min=dict(
                    priority_threshold=dict(
                        set=True,
                        number=4,
                    )
                ),
                partition=partition_name,
                priority=dict(number=90, set=True),
                qos=[qos2_name],
                shares_raw=shares(1012),
                user=user_name,
            ),
        ]
    )

    resp = slurmdb.post_associations(openapi_assocs_resp=associations)
    assert not resp.warnings
    assert len(resp.errors) == 0

    resp = slurmdb.get_associations()
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.associations

    resp = slurmdb.get_association(
        cluster=local_cluster_name,
        account=account_name,
        user=user_name,
        partition=partition_name,
    )
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.associations
    for assoc in resp.associations:
        assert assoc.cluster == local_cluster_name
        assert assoc.account == account_name
        assert assoc.user == user_name
        assert assoc.partition == partition_name
        assert assoc.default.qos == qos_name
        assert not assoc.flags
        assert assoc.max.jobs.per.wall_clock.set
        assert assoc.max.jobs.per.wall_clock.number == 150
        assert assoc.min.priority_threshold.set
        assert assoc.min.priority_threshold.number == 10
        assert assoc.priority.set
        assert assoc.priority.number == 9
        for qos in assoc.qos:
            assert qos == qos_name or qos == qos2_name
        assert_shares(assoc, 23)

    associations = data_parser.models.OpenapiAssocsResp(
        associations=[
            data_parser.models.Assoc(
                account=account_name,
                cluster=local_cluster_name,
                partition=partition_name,
                user=user_name,
                default=dict(
                    qos=qos2_name,
                ),
                qos=[qos2_name],
                max=dict(
                    jobs=dict(
                        per=dict(wall_clock=dict(set=True, number=250)),
                    ),
                ),
                min=dict(
                    priority_threshold=dict(set=True, number=100),
                ),
                priority=dict(number=848, set=True),
                shares_raw=shares(230),
            )
        ]
    )

    resp = slurmdb.post_associations(openapi_assocs_resp=associations)
    assert not resp.warnings
    assert len(resp.errors) == 0

    resp = slurmdb.get_association(
        cluster=local_cluster_name,
        account=account_name,
        user=user_name,
        partition=partition_name,
    )
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.associations
    for assoc in resp.associations:
        assert assoc.cluster == local_cluster_name
        assert assoc.account == account_name
        assert assoc.user == user_name
        assert assoc.partition == partition_name
        assert assoc.default.qos == qos2_name
        assert not assoc.flags
        assert assoc.max.jobs.per.wall_clock.set
        assert assoc.max.jobs.per.wall_clock.number == 250
        assert assoc.min.priority_threshold.set
        assert assoc.min.priority_threshold.number == 100
        assert assoc.priority.set
        assert assoc.priority.number == 848
        for qos in assoc.qos:
            assert qos == qos2_name
        assert_shares(assoc, 230)

    if data_parser.number >= 46:
        # fairshare=parent (SLURMDB_FS_USE_PARENT) instead of a share count
        associations = data_parser.models.OpenapiAssocsResp(
            associations=[
                data_parser.models.Assoc(
                    account=account_name,
                    cluster=local_cluster_name,
                    partition=partition_name,
                    user=user_name,
                    shares_raw=data_parser.models.SharesStruct(parent=True),
                )
            ]
        )

        resp = slurmdb.post_associations(openapi_assocs_resp=associations)
        assert not resp.warnings
        assert len(resp.errors) == 0

        resp = slurmdb.get_association(
            cluster=local_cluster_name,
            account=account_name,
            user=user_name,
            partition=partition_name,
        )
        assert not resp.warnings
        assert len(resp.errors) == 0
        assert resp.associations
        for assoc in resp.associations:
            assert assoc.shares_raw.parent
            assert not assoc.shares_raw.set
            # A fairshare-only POST must not clobber the other limits the previous
            # modify set on this association (they survive because the parser leaves
            # omitted fields at NO_VAL and slurmdbd skips NO_VAL).
            assert assoc.cluster == local_cluster_name
            assert assoc.account == account_name
            assert assoc.user == user_name
            assert assoc.partition == partition_name
            assert assoc.default.qos == qos2_name
            assert assoc.priority.set
            assert assoc.priority.number == 848
            assert assoc.max.jobs.per.wall_clock.set
            assert assoc.max.jobs.per.wall_clock.number == 250
            assert assoc.min.priority_threshold.set
            assert assoc.min.priority_threshold.number == 100

    resp = slurmdb.delete_association(
        cluster=local_cluster_name,
        account=account_name,
        user=user_name,
        partition=partition_name,
    )
    assert len(resp.errors) == 0

    resp = slurmdb.get_association(
        cluster=local_cluster_name,
        account=account_name,
        user=user_name,
        partition=partition_name,
    )
    assert len(resp.warnings) > 0
    assert len(resp.errors) == 0
    assert not resp.associations

    resp = slurmdb.delete_associations(
        cluster=local_cluster_name,
        user=user_name,
    )
    assert len(resp.errors) == 0

    resp = slurmdb.delete_associations(
        cluster=local_cluster_name,
        account=account_name,
    )
    assert len(resp.errors) == 0

    resp = slurmdb.get_association(
        cluster=local_cluster_name,
        account=account_name,
    )
    assert len(resp.warnings) > 0
    assert len(resp.errors) == 0
    assert not resp.associations

    resp = slurmdb.delete_associations(
        cluster=local_cluster_name,
        account=account2_name,
    )
    assert len(resp.errors) == 0

    resp = slurmdb.get_association(
        cluster=local_cluster_name,
        account=account2_name,
    )
    assert len(resp.warnings) > 0
    assert len(resp.errors) == 0
    assert not resp.associations


@pytest.mark.min_data_parser(
    46, reason="Issue 50920: TresDecayHalfLife was added in v0.0.46"
)
def test_db_assoc_and_qos_tres_decay_half_life(
    data_parser, slurmdb, create_coords, create_qos, admin_level
):
    """TresDecayHalfLife round-trips through the assoc and QOS fields.

    Issue 50920: added tres/decay/half_life on the assoc and
    limits/tres/decay/half_life on the QOS. A bare number is stored and read
    back in seconds by both sacctmgr and the REST API
    (test_102_17.py:210-212 pins that agreement on the sacctmgr side); this
    is the REST half of that same claim. cpu=0 is included since it is the
    value that actually matters -- it is what makes a GrpTRESMins quota
    non-replenishing.
    """

    associations = data_parser.models.OpenapiAssocsResp(
        associations=[
            data_parser.models.Assoc(
                account=account_name,
                cluster=local_cluster_name,
                user=user_name,
                tres=dict(
                    decay=dict(
                        half_life=[
                            data_parser.models.Tres(type="cpu", count=0),
                            data_parser.models.Tres(type="mem", count=1800),
                        ],
                    ),
                ),
            ),
        ]
    )
    resp = slurmdb.post_associations(openapi_assocs_resp=associations)
    assert not resp.warnings
    assert len(resp.errors) == 0

    resp = slurmdb.get_association(
        cluster=local_cluster_name,
        account=account_name,
        user=user_name,
    )
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.associations
    for assoc in resp.associations:
        assert assoc.tres.decay.half_life
        for tres in assoc.tres.decay.half_life:
            assert tres.type == "cpu" or tres.type == "mem"
            if tres.type == "cpu":
                assert tres.count == 0
            if tres.type == "mem":
                assert tres.count == 1800

    qos = data_parser.models.OpenapiSlurmdbdQosResp(
        qos=[
            data_parser.models.Qos(
                name=qos_name,
                limits=dict(
                    tres=dict(
                        decay=dict(
                            half_life=[
                                data_parser.models.Tres(type="cpu", count=0),
                                data_parser.models.Tres(type="mem", count=1800),
                            ],
                        ),
                    ),
                ),
            ),
        ]
    )
    resp = slurmdb.post_qos(openapi_slurmdbd_qos_resp=qos)
    assert not resp.warnings
    assert len(resp.errors) == 0

    resp = slurmdb.get_single_qos(qos_name)
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.qos
    for qos in resp.qos:
        assert qos.limits.tres.decay.half_life
        for tres in qos.limits.tres.decay.half_life:
            assert tres.type == "cpu" or tres.type == "mem"
            if tres.type == "cpu":
                assert tres.count == 0
            if tres.type == "mem":
                assert tres.count == 1800


def _slurmrestd_post(path, body, expect_status=200, expect_error=False):
    """POST raw JSON to slurmrestd and return the decoded response.

    Used for request shapes the generated OpenAPI client cannot express: the
    bare string "parent" and a bare integer/null shares value (the field's
    generated model is the data_parser.models.SharesStruct object), and an explicit null
    meta (the client omits unset fields).
    """
    r = requests.post(
        f"{atf.properties['slurmrestd_url']}{path}",
        headers=atf.properties["slurmrestd-headers"],
        json=body,
    )
    if expect_error:
        assert r.status_code >= 400, f"POST {path} -> {r.status_code}: {r.text[:300]}"
    else:
        assert (
            r.status_code == expect_status
        ), f"POST {path} -> {r.status_code}: {r.text[:300]}"
    return r.json()


@pytest.mark.min_data_parser(
    46, reason="shares_raw was changed to the SHARES struct in v0.0.46"
)
def test_db_assoc_create_user_fairshare_parent(
    data_parser, slurmdb, create_accounts, admin_level, cleanup_created_user2
):
    """Creating a user association in fairshare=parent mode via POST
    /users_association/ (ASSOC_REC_SET.fairshare) -- the creation path bug 25581
    is about, which the modify-path coverage in test_db_assoc does not exercise.
    """

    req = data_parser.models.OpenapiUsersAddCondResp(
        association_condition=data_parser.models.UsersAddCond(
            accounts=[account_name],
            clusters=[local_cluster_name],
            users=[user_name2],
            association=data_parser.models.AssocRecSet(
                fairshare=data_parser.models.SharesStruct(parent=True)
            ),
        ),
        user=data_parser.models.UserShort(),
    )
    resp = slurmdb.post_users_association(openapi_users_add_cond_resp=req)
    assert not resp.warnings, resp.warnings
    assert len(resp.errors) == 0, resp.errors

    got = slurmdb.get_association(
        cluster=local_cluster_name,
        account=account_name,
        user=user_name2,
    )
    assert len(got.errors) == 0, got.errors
    assert got.associations, "created user association was not returned"
    for assoc in got.associations:
        assert assoc.shares_raw.parent, "created assoc not in parent mode"
        assert not assoc.shares_raw.set, "parent assoc must not set a share count"

    # Cross-check through a second, independent interface: sacctmgr reads the
    # stored value via assoc_mgr/DB, not the REST parse/dump, and prints the
    # literal "parent" for SLURMDB_FS_USE_PARENT. This catches a symmetric
    # parse<->dump mis-mapping the REST round-trip alone would hide (e.g. parent
    # mapped onto INFINITE, which would persist as 1 share).
    share = atf.run_command_output(
        f"sacctmgr -n -P show assoc cluster={local_cluster_name} "
        f"account={account_name} user={user_name2} format=Share",
        fatal=True,
    ).strip()
    assert share == "parent", f"sacctmgr Share should be parent, got {share!r}"


@pytest.mark.min_data_parser(
    46, reason="shares_raw was changed to the SHARES struct in v0.0.46"
)
def test_db_assoc_create_user_fairshare_parent_string(
    data_parser, slurmdb, create_accounts, admin_level, cleanup_created_user2
):
    """Creating a user association with the bare string "parent" via POST
    /users_association/ -- the exact payload reported in bug 25581. The
    generated client cannot express it: the schema types fairshare as the
    data_parser.models.SharesStruct object.
    """
    body = {
        "association_condition": {
            "accounts": [account_name],
            "clusters": [local_cluster_name],
            "users": [user_name2],
            "association": {"fairshare": "parent"},
        },
        "user": {},
    }
    resp = _slurmrestd_post(f"/slurmdb/{data_parser.name}/users_association/", body)
    assert not resp.get("errors"), resp.get("errors")
    assert not resp.get("warnings"), resp.get("warnings")

    got = slurmdb.get_association(
        cluster=local_cluster_name,
        account=account_name,
        user=user_name2,
    )
    assert len(got.errors) == 0, got.errors
    assert got.associations, "created user association was not returned"
    for assoc in got.associations:
        assert assoc.shares_raw.parent, "created assoc not in parent mode"
        assert not assoc.shares_raw.set, "parent assoc must not set a share count"


@pytest.mark.min_data_parser(
    46, reason="shares_raw was changed to the SHARES struct in v0.0.46"
)
def test_db_assoc_create_account_fairshare_parent_string(
    data_parser, slurmdb, admin_level, cleanup_created_account3
):
    """Creating an account association via POST /accounts_association/ using the
    bare string "parent" (the sacctmgr keyword form; the generated client can
    only send the struct). Covers both the accounts creation endpoint and the
    DATA_TYPE_STRING branch of PARSE_FUNC(SHARES).
    """
    body = {
        "association_condition": {
            "accounts": [account3_name],
            "clusters": [local_cluster_name],
            "association": {"fairshare": "parent"},
        }
    }
    resp = _slurmrestd_post(f"/slurmdb/{data_parser.name}/accounts_association/", body)
    assert not resp.get("errors"), resp.get("errors")
    assert not resp.get("warnings"), resp.get("warnings")

    got = slurmdb.get_association(
        cluster=local_cluster_name,
        account=account3_name,
    )
    assert len(got.errors) == 0, got.errors
    assert got.associations, "created account association was not returned"
    for assoc in got.associations:
        assert assoc.shares_raw.parent, "created account assoc not in parent mode"
        assert not assoc.shares_raw.set, "parent assoc must not set a share count"


@pytest.mark.min_data_parser(
    46, reason="shares_raw was changed to the SHARES struct in v0.0.46"
)
def test_db_assoc_shares_infinite_and_unset(
    data_parser, slurmdb, create_users, admin_level
):
    """The accepted SHARES forms on ASSOC.shares_raw: a bare -1 resets shares to
    1 (like sacctmgr FairShare=-1), null leaves the stored value unchanged (no
    shares= clause emitted), the bare string "parent" selects parent mode, and
    the struct discriminators resolve in the documented order parent > infinite
    > set/number. The null case is the dangerous one -- a regression there
    silently rewrites the share count of any association updated without
    mentioning fairshare.
    """
    ident = {
        "cluster": local_cluster_name,
        "account": account_name,
        "user": user_name,
    }

    def get_shares():
        got = slurmdb.get_association(**ident)
        assert len(got.errors) == 0, got.errors
        assert (
            len(got.associations) == 1
        ), f"expected exactly one association, got {got.associations}"
        return got.associations[0].shares_raw

    def post_shares(value):
        _slurmrestd_post(
            f"/slurmdb/{data_parser.name}/associations/",
            {"associations": [{**ident, "shares_raw": value}]},
        )

    # Seed a known share count, then -1 must reset it to a single share.
    post_shares(55)
    shares = get_shares()
    assert shares.set and shares.number == 55, "seed of 55 shares did not take"
    post_shares(-1)
    shares = get_shares()
    assert shares.set and shares.number == 1, "fairshare=-1 should reset to 1 share"

    # Re-seed, then null must leave the value untouched.
    post_shares(77)
    assert get_shares().number == 77, "re-seed of 77 shares did not take"
    post_shares(None)
    shares = get_shares()
    assert shares.set and shares.number == 77, "shares=null must not change shares"

    # Same two behaviors via the SHARES struct fields (distinct parser
    # branches from the bare integer/null above): infinite=True resets to 1, and
    # set=False leaves the value unchanged. These are the forms an OpenAPI client
    # sending the generated SharesStruct model actually uses.
    post_shares(55)
    post_shares({"infinite": True})
    shares = get_shares()
    assert shares.set and shares.number == 1, "shares={infinite} should reset to 1"
    post_shares(88)
    post_shares({"set": False})
    assert get_shares().number == 88, "shares={set:false} must not change shares"

    # An update that omits shares_raw entirely must also leave it unchanged (the
    # field stays NO_VAL via slurmdb_init_assoc_rec), explicitly not reset to 0.
    _slurmrestd_post(
        f"/slurmdb/{data_parser.name}/associations/",
        {"associations": [{**ident, "priority": {"set": True, "number": 5}}]},
    )
    got = slurmdb.get_association(**ident)
    assert len(got.errors) == 0, got.errors
    assert got.associations, "association not found"
    assert got.associations[0].priority.number == 5, "the modify did not land"
    shares = got.associations[0].shares_raw
    assert (
        shares.set and shares.number == 88
    ), "omitting fairshare must not change shares"

    # The bare string form bug 25581 reported against this endpoint.
    post_shares("parent")
    shares = get_shares()
    assert shares.parent, 'shares_raw="parent" should select parent mode'
    assert not shares.set, "parent assoc must not set a share count"

    # Precedence: "parent" outranks every other discriminator, and "infinite"
    # outranks "set"/"number".
    post_shares(99)
    shares = get_shares()
    assert (
        shares.set and shares.number == 99 and not shares.parent
    ), "a numeric POST must clear parent mode"
    post_shares({"parent": True, "infinite": True, "set": True, "number": 42})
    shares = get_shares()
    assert shares.parent, "parent must outrank infinite and set/number"
    assert not shares.set, "parent assoc must not set a share count"
    post_shares(99)
    post_shares({"infinite": True, "set": True, "number": 42})
    shares = get_shares()
    assert shares.set and shares.number == 1, "infinite must outrank set/number"


@pytest.mark.min_data_parser(
    46, reason="shares_raw was changed to the SHARES struct in v0.0.46"
)
def test_db_assoc_shares_rejects_invalid(
    data_parser, slurmdb, create_users, admin_level
):
    """An unrecognized fairshare string is rejected and the stored share count
    survives. sacctmgr.1 documents the value set as {<fairshare_number>|parent},
    so anything outside it must not silently become a share count.
    """
    ident = {
        "cluster": local_cluster_name,
        "account": account_name,
        "user": user_name,
    }

    def get_shares():
        got = slurmdb.get_association(**ident)
        assert len(got.errors) == 0, got.errors
        assert (
            len(got.associations) == 1
        ), f"expected exactly one association, got {got.associations}"
        return got.associations[0].shares_raw

    _slurmrestd_post(
        f"/slurmdb/{data_parser.name}/associations/",
        {"associations": [{**ident, "shares_raw": 33}]},
    )
    assert get_shares().number == 33, "seed of 33 shares did not take"

    resp = _slurmrestd_post(
        f"/slurmdb/{data_parser.name}/associations/",
        {"associations": [{**ident, "shares_raw": "parnet"}]},
        expect_error=True,
    )
    assert resp["errors"], "an unrecognized fairshare string must be reported"

    shares = get_shares()
    assert shares.set and shares.number == 33, "rejected input must not change shares"


@pytest.mark.min_data_parser(
    46, reason="shares_raw was changed to the SHARES struct in v0.0.46"
)
def test_shares_render_parent(data_parser, slurm, create_users, admin_level):
    """GET /slurm/<data_parser>/shares renders an inherited shares value as "parent".
    This is the third SHARES use-site (ASSOC_SHARES_OBJ_WRAP.shares_raw, a
    parser instance distinct from the ASSOC and ASSOC_REC_SET write parsers),
    so its dump of the parent sentinel is otherwise unobserved. Reads through
    slurmctld's assoc_mgr, which updates asynchronously from slurmdbd.
    """
    atf.run_command(
        f"sacctmgr -i modify account {account_name} where "
        f"cluster={local_cluster_name} set fairshare=7",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    atf.run_command(
        f"sacctmgr -i modify user {user_name} where cluster={local_cluster_name} "
        f"account={account_name} set fairshare=parent",
        user=atf.properties["slurm-user"],
        fatal=True,
    )

    entry = None
    account_entry = None
    for _ in atf.timer(fatal=True):
        resp = slurm.get_shares(accounts=account_name, users=user_name)
        assert len(resp.errors) == 0, resp.errors
        entry = next((s for s in resp.shares.shares if s.name == user_name), None)
        account_entry = next(
            (s for s in resp.shares.shares if s.name == account_name), None
        )
        if entry is not None and entry.shares.parent and account_entry is not None:
            break

    assert entry.shares.parent, "shares of a parent assoc must render parent"
    assert not entry.shares.set, "parent assoc must not report a share count"

    # The numeric account in the same response is the control: a dump stuck on
    # parent would satisfy the user assertions above on its own.
    assert account_entry.shares.set, "numeric assoc must report set"
    assert not account_entry.shares.parent, "numeric assoc must not render parent"
    assert account_entry.shares.number == 7, "numeric assoc must report its shares"


@pytest.fixture(scope="function")
def flag_assocs():
    """Gives flags_user_name two accounts, flags_account_name as default."""
    atf.run_command(
        f"sacctmgr -i add account {flags_account_name},{flags_account2_name}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    atf.run_command(
        f"sacctmgr -i add user {flags_user_name} "
        f"account={flags_account_name},{flags_account2_name} "
        f"defaultaccount={flags_account_name}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )

    yield

    _delete_user(flags_user_name)
    atf.run_command(
        f"sacctmgr -i delete account {flags_account_name},{flags_account2_name}",
        user=atf.properties["slurm-user"],
    )


def _flag_assoc_accounts(data_parser, params):
    """Returns the sorted accounts of the associations of flags_user_name."""
    response = requests.get(
        f"{atf.properties['slurmrestd_url']}/slurmdb/{data_parser.name}/associations",
        headers=atf.properties["slurmrestd-headers"],
        params={"user": flags_user_name, **params},
    )
    assert (
        response.status_code == 200
    ), f"Query should return HTTP 200, got {response.status_code}"
    resp = response.json()
    assert not resp["errors"], f"Unexpected errors: {resp['errors']}"
    return sorted(assoc["account"] for assoc in resp["associations"])


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 5, 5),
    reason="Ticket 25876: query flags with spaces were fixed in 26.05.5",
)
def test_db_assoc_flag_with_spaces(data_parser, flag_assocs):
    """Verify a query flag whose name contains spaces is applied"""

    assert _flag_assoc_accounts(data_parser, {}) == sorted(
        [flags_account_name, flags_account2_name]
    ), f"User {flags_user_name} should have associations with both accounts"

    assert _flag_assoc_accounts(data_parser, {"Filter to only defaults": "true"}) == [
        flags_account_name
    ], f"Only the default account {flags_account_name} should be returned with the flag"
