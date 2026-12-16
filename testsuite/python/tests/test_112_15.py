############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test slurmrestd accounts, users and WCKeys of all data_parsers."""

import random

import pytest
import requests

import atf

pytestmark = pytest.mark.slow

local_user_name = atf.get_user_name()

random.seed()

user_name = f"test-user-{random.randrange(0, 99999999999)}"

account_name = f"test-account-{random.randrange(0, 99999999999)}"
account2_name = f"{account_name}-2"
account3_name = f"{account_name}-3"
coord_name = f"{user_name}-commander"
wckey_name = f"test-wckey-{random.randrange(0, 99999999999)}"
wckey2_name = f"{wckey_name}-2"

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
def create_wckeys():
    atf.run_command(
        f"sacctmgr -i create user {user_name} cluster={local_cluster_name} wckey={wckey_name}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    atf.run_command(
        f"sacctmgr -i create user {coord_name} cluster={local_cluster_name} wckey={wckey_name}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )

    yield

    atf.cancel_all_jobs()
    _delete_user(f"{user_name} cluster={local_cluster_name} wckey={wckey_name}")
    _delete_user(f"{coord_name} cluster={local_cluster_name} wckey={wckey_name}")


@pytest.fixture(scope="function")
def assoc_account(setup):
    acct = f"test-acct-assoc-{random.randrange(0, 99999999999)}"

    yield acct

    atf.run_command(
        f"sacctmgr -i delete account {acct}",
        user=atf.properties["slurm-user"],
    )

    # sacctmgr exits 0 even when it refuses the delete, so confirm it happened.
    assert not atf.run_command_output(
        f"sacctmgr -n -P show account {acct} format=account",
        user=atf.properties["slurm-user"],
        fatal=True,
    ), f"cleanup failed: account {acct} still exists"


@pytest.fixture(scope="function")
def assoc_user_account(setup):
    acct = f"test-user-assoc-acct-{random.randrange(0, 99999999999)}"
    user = f"test-user-assoc-{random.randrange(0, 99999999999)}"
    atf.run_command(
        f"sacctmgr -i create account {acct} cluster={local_cluster_name}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )

    yield user, acct

    # The first association added for a user with no default account becomes
    # that user's default account, and sacctmgr refuses to delete an account
    # that is still some user's default, so remove the user first or the
    # account delete below silently does nothing.
    atf.run_command(
        f"sacctmgr -i delete user {user}",
        user=atf.properties["slurm-user"],
    )
    atf.run_command(
        f"sacctmgr -i delete account {acct}",
        user=atf.properties["slurm-user"],
    )

    # sacctmgr exits 0 even when it refuses the delete, so confirm it happened.
    assert not atf.run_command_output(
        f"sacctmgr -n -P show user {user} format=user",
        user=atf.properties["slurm-user"],
        fatal=True,
    ), f"cleanup failed: user {user} still exists"
    assert not atf.run_command_output(
        f"sacctmgr -n -P show account {acct} format=account",
        user=atf.properties["slurm-user"],
        fatal=True,
    ), f"cleanup failed: account {acct} still exists"


@pytest.fixture(scope="function")
def assoc_other_cluster(data_parser, slurmdb, admin_level):

    name = f"test-no-acct-cluster-{random.randrange(0, 99999999999)}"
    clusters = data_parser.models.OpenapiClustersResp(
        clusters=[data_parser.models.ClusterRec(name=name)]
    )
    resp = slurmdb.post_clusters(openapi_clusters_resp=clusters)
    assert resp.errors == [], f"failed to register {name}: {resp.errors}"

    yield name

    slurmdb.delete_cluster(name)

    # sacctmgr exits 0 even when it refuses the delete, so confirm it happened.
    assert not atf.run_command_output(
        f"sacctmgr -n -P show cluster {name} format=cluster",
        user=atf.properties["slurm-user"],
        fatal=True,
    ), f"cleanup failed: cluster {name} still exists"


@pytest.fixture(scope="function")
def assoc_user(setup):
    user = f"test-user-assoc-{random.randrange(0, 99999999999)}"

    yield user

    atf.run_command(
        f"sacctmgr -i delete user {user}",
        user=atf.properties["slurm-user"],
    )

    # sacctmgr exits 0 even when it refuses the delete, so confirm it happened.
    assert not atf.run_command_output(
        f"sacctmgr -n -P show user {user} format=user",
        user=atf.properties["slurm-user"],
        fatal=True,
    ), f"cleanup failed: user {user} still exists"


@pytest.fixture(scope="function")
def cleanup_created_account3():
    yield
    atf.run_command(
        f"sacctmgr -i delete account {account3_name}",
        user=atf.properties["slurm-user"],
    )


@pytest.fixture(scope="function")
def cleanup_db_accounts():
    """Removes the accounts of test_db_accounts if it fails before deleting
    them, as the test of the next data_parser expects that they don't exist.
    """
    yield
    for account in (account_name, account2_name):
        atf.run_command(
            f"sacctmgr -i delete account {account}",
            user=atf.properties["slurm-user"],
        )


def test_db_accounts(
    data_parser, slurm, slurmdb, create_wckeys, admin_level, cleanup_db_accounts
):
    # make sure account doesn't already exist
    resp = slurmdb.get_account_with_http_info(account_name)
    assert resp.status_code == 200
    assert len(resp.data.accounts) == 0
    resp = slurmdb.get_account_with_http_info(account2_name)
    assert resp.status_code == 200
    assert len(resp.data.accounts) == 0

    # create account
    accounts = data_parser.models.OpenapiAccountsResp(
        accounts=[
            data_parser.models.Account(
                description="test description",
                name=account_name,
                organization="test organization",
            ),
            data_parser.models.Account(
                coordinators=[
                    data_parser.models.Coord(
                        name=coord_name,
                    )
                ],
                description="test description",
                name=account2_name,
                organization="test organization",
            ),
        ]
    )
    resp = slurmdb.post_accounts_with_http_info(accounts)
    assert resp.status_code == 200

    accounts = data_parser.models.OpenapiAccountsResp(
        accounts=[
            data_parser.models.Account(
                name=account2_name,
                description="fail description",
                organization="fail organization",
            )
        ]
    )
    resp = slurmdb.post_accounts_with_http_info(accounts)
    assert resp.status_code == 200

    # verify account matches modify request
    resp = slurmdb.get_account(account2_name)
    assert resp.accounts
    for account in resp.accounts:
        assert account.name == account2_name
        assert account.description == accounts.accounts[0].description
        assert account.organization == accounts.accounts[0].organization
        assert not account.flags

    # change account desc and org
    accounts = data_parser.models.OpenapiAccountsResp(
        accounts=[
            data_parser.models.Account(
                coordinators=[],
                description="test description modified",
                name=account2_name,
                organization="test organization modified",
            )
        ]
    )
    resp = slurmdb.post_accounts(accounts)
    assert not resp.warnings
    assert len(resp.errors) == 0
    resp = slurmdb.get_account(account2_name)
    assert resp.accounts
    for account in resp.accounts:
        assert account.name == account2_name
        assert account.description == accounts.accounts[0].description
        assert account.organization == accounts.accounts[0].organization
        assert not account.coordinators

    resp = slurmdb.get_account(account_name)
    assert resp.accounts
    for account in resp.accounts:
        assert account.name == account_name

    # check full listing works
    if data_parser.number < 41:
        # v0.0.40 named the query parameter with_deleted
        resp = slurmdb.get_accounts(with_deleted="true")
    else:
        resp = slurmdb.get_accounts(deleted="true")
    assert resp.accounts
    resp = slurmdb.get_accounts()
    assert resp.accounts

    accounts = data_parser.models.OpenapiAccountsResp(
        accounts=[
            data_parser.models.Account(
                coordinators=[],
                description="test description modified",
                name=account2_name,
                organization="test organization modified",
            )
        ]
    )

    resp = slurmdb.delete_account(account_name)
    assert not resp.warnings
    assert len(resp.errors) == 0

    resp = slurmdb.delete_account(account2_name)
    assert not resp.warnings
    assert len(resp.errors) == 0

    resp = slurmdb.get_account(account_name)
    assert len(resp.warnings) > 0
    assert len(resp.errors) == 0
    assert not resp.accounts

    resp = slurmdb.get_account(account2_name)
    assert len(resp.warnings) > 0
    assert len(resp.errors) == 0
    assert not resp.accounts


@pytest.mark.min_data_parser(
    46, reason="Issue 51205: A null meta is accepted since v0.0.46"
)
def test_db_accounts_null_meta(
    data_parser, slurmdb, admin_level, cleanup_created_account3
):
    """Issue 51205: POST /accounts/ accepts an explicit "meta": null.

    data_parser registers meta as a null-allowed pointer and dumps it as null
    when unset (the OpenAPI schema does not mark it nullable), so a null must
    parse back to an unset meta rather than be rejected. The generated client
    cannot send this: it drops None-valued fields.
    """
    resp = slurmdb.get_account(account3_name)
    assert not resp.accounts, f"account {account3_name} already exists"

    body = {
        "meta": None,
        "accounts": [
            {
                "name": account3_name,
                "description": "test description",
                "organization": "test organization",
            }
        ],
    }
    resp = _slurmrestd_post(f"/slurmdb/{data_parser.name}/accounts/", body)
    assert not resp.get("errors"), resp.get("errors")
    assert not resp.get("warnings"), resp.get("warnings")

    resp = slurmdb.get_account(account3_name)
    assert len(resp.errors) == 0, resp.errors
    assert resp.accounts, "account posted with a null meta was not created"


def test_db_wckeys(data_parser, slurmdb, create_coords, admin_level):

    wckeys = data_parser.models.OpenapiWckeyResp(
        wckeys=[
            data_parser.models.Wckey(
                cluster=local_cluster_name,
                name=wckey_name,
                user=user_name,
            ),
            data_parser.models.Wckey(
                cluster=local_cluster_name,
                name=wckey2_name,
                user=user_name,
            ),
            data_parser.models.Wckey(
                cluster=local_cluster_name,
                name=wckey2_name,
                user=coord_name,
            ),
        ]
    )

    resp = slurmdb.post_wckeys_with_http_info(openapi_wckey_resp=wckeys)
    assert resp.status_code == 200

    resp = slurmdb.get_wckeys()
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert len(resp.wckeys) >= 1

    resp = slurmdb.get_wckey(wckey_name)
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.wckeys
    for wckey in resp.wckeys:
        assert wckey.name == wckey_name or wckey.name == wckey2_name
        assert wckey.user == user_name or wckey.user == coord_name

    resp = slurmdb.get_wckey(wckey2_name)
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.wckeys
    for wckey in resp.wckeys:
        assert wckey.name == wckey2_name
        assert wckey.user == user_name or wckey.user == coord_name

    resp = slurmdb.delete_wckey(wckey_name)
    assert not resp.warnings
    assert len(resp.errors) == 0

    resp = slurmdb.delete_wckey(wckey2_name)
    assert not resp.warnings
    assert len(resp.errors) == 0

    resp = slurmdb.get_wckey(wckey_name)
    assert len(resp.warnings) > 0
    assert len(resp.errors) == 0
    assert len(resp.wckeys) == 0

    resp = slurmdb.get_wckey(wckey2_name)
    assert len(resp.warnings) > 0
    assert len(resp.errors) == 0
    assert len(resp.wckeys) == 0


def test_db_users(data_parser, slurmdb, admin_level):

    users = data_parser.models.OpenapiUsersResp(
        users=[
            data_parser.models.User(
                administrator_level=["None"],
                default=dict(
                    wckey=wckey_name,
                ),
                name=user_name,
            ),
            data_parser.models.User(
                administrator_level=["Operator"],
                wckeys=[
                    data_parser.models.Wckey(
                        cluster=local_cluster_name, name=wckey_name, user=coord_name
                    ),
                    data_parser.models.Wckey(
                        cluster=local_cluster_name,
                        name=wckey2_name,
                        user=coord_name,
                    ),
                ],
                default=dict(
                    wckey=wckey2_name,
                ),
                name=coord_name,
            ),
        ]
    )

    resp = slurmdb.post_users(openapi_users_resp=users)
    assert not resp.warnings
    assert len(resp.errors) == 0

    resp = slurmdb.get_users()
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.users

    # Using query parameters (i.e. with_wckeys/with_deleted) results in warnings
    # Slurmrestd expected OpenAPI type=boolean but got OpenAPI type=string

    resp = slurmdb.get_user(user_name, with_wckeys="true")
    if resp.warnings:
        assert len(resp.warnings) == 1
        assert resp.warnings[0].source == "#/with_wckeys/"
    assert len(resp.errors) == 0
    assert resp.users
    for user in resp.users:
        assert user.name == user_name
        assert user.default.wckey == wckey_name

    resp = slurmdb.get_user(coord_name, with_wckeys="true")
    if resp.warnings:
        assert len(resp.warnings) == 1
        assert resp.warnings[0].source == "#/with_wckeys/"
    assert len(resp.errors) == 0
    assert resp.users
    for user in resp.users:
        assert user.name == coord_name
        assert user.default.wckey == wckey2_name
        for wckey in user.wckeys:
            assert wckey.name == wckey_name or wckey.name == wckey2_name
            assert wckey.user == coord_name
            assert wckey.cluster == local_cluster_name

    resp = slurmdb.delete_user(coord_name)
    assert len(resp.errors) == 0

    user_exists = False
    resp = slurmdb.get_user(coord_name, with_deleted="true")
    assert len(resp.errors) == 0
    for user in resp.users:
        assert user.name == coord_name
        assert user.flags[0] == "DELETED"
        user_exists = True

    if not user_exists:
        users = data_parser.models.OpenapiUsersResp(
            users=[
                data_parser.models.User(
                    administrator_level=["Administrator"],
                    default=dict(
                        wckey=wckey_name,
                    ),
                    old_name=user_name,
                    name=coord_name,
                )
            ]
        )

        resp = slurmdb.post_users(openapi_users_resp=users)
        assert not resp.warnings
        assert len(resp.errors) == 0

        resp = slurmdb.get_user(coord_name, with_wckeys="true")
        if resp.warnings:
            assert len(resp.warnings) == 1
            assert resp.warnings[0].source == "#/with_wckeys/"
        assert len(resp.errors) == 0
        assert resp.users
        for user in resp.users:
            assert user.name == coord_name
            assert not user.old_name
            assert user.default.wckey == wckey_name
            for wckey in user.wckeys:
                assert wckey.name == wckey_name
                assert wckey.user == coord_name
                assert wckey.cluster == local_cluster_name

        resp = slurmdb.delete_user(coord_name)
        assert len(resp.errors) == 0

        resp = slurmdb.get_user(coord_name)
        assert len(resp.warnings) > 0
        assert len(resp.errors) == 0
        assert not resp.users


def _slurmrestd_post(path, body, expect_status=200, expect_error=False):
    """POST raw JSON to slurmrestd and return the decoded response.

    Used for request shapes the generated OpenAPI client cannot express: an
    explicit null meta (the client omits unset fields).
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


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 11),
    reason="Ticket 25590: slurmdb requests that change nothing returned HTTP 304 before 26.11",
)
def test_accounts_association_idempotent(
    data_parser, slurmdb, admin_level, assoc_account
):
    """POST /slurmdb/<data_parser>/accounts_association/ returns 200 with warnings (not 304) when account/association already exists."""
    ApiException = data_parser.openapi_client.ApiException

    acct = assoc_account
    req = data_parser.models.OpenapiAccountsAddCondResp(
        association_condition=data_parser.models.AccountsAddCond(
            accounts=[acct],
            clusters=[local_cluster_name],
        ),
        account=data_parser.models.AccountShort(
            description="test account for idempotent POST",
            organization="test",
        ),
    )
    # A /slurmdb/ POST that changes nothing answers HTTP 200 with a warning
    # stating that nothing changed.
    no_change = "reports nothing changed"
    warn_source = "slurmdb_accounts_add_cond"

    resp = slurmdb.post_accounts_association_with_http_info(
        openapi_accounts_add_cond_resp=req
    )
    assert resp.status_code == 200, f"initial POST failed: {resp.status_code}"
    assert resp.data.errors == [], f"unexpected errors: {resp.data.errors}"
    assert (
        acct in resp.data.added_accounts
    ), f"account not reported as added: {resp.data.added_accounts!r}"
    assert not any(
        no_change in w.description for w in resp.data.warnings
    ), f"initial POST unexpectedly reported no change: {resp.data.warnings}"

    before_assocs = slurmdb.get_associations(cluster=local_cluster_name, account=acct)
    assert before_assocs.errors == [], f"unexpected errors: {before_assocs.errors}"
    assert (
        len(before_assocs.associations) == 1
    ), f"expected one association, got {len(before_assocs.associations)}"
    before_acct = slurmdb.get_account(acct)
    assert before_acct.errors == [], f"unexpected errors: {before_acct.errors}"
    assert (
        len(before_acct.accounts) == 1
    ), f"expected one account: {before_acct.accounts}"

    # The generated client raises ApiException for any non-2xx status.
    try:
        resp = slurmdb.post_accounts_association_with_http_info(
            openapi_accounts_add_cond_resp=req
        )
    except ApiException as e:
        pytest.fail(f"idempotent POST raised HTTP {e.status}, expected 200")
    assert resp.status_code == 200, f"idempotent POST: {resp.status_code}"
    assert (
        resp.data.errors == []
    ), f"unexpected errors on idempotent POST: {resp.data.errors}"
    assert f"Already existing account {acct}" in (
        resp.data.added_accounts or ""
    ), f"expected an already-exists report: {resp.data.added_accounts!r}"
    assert resp.data.warnings, "expected the no-op POST to report a warning"
    assert any(
        w.source == warn_source and no_change in w.description
        for w in resp.data.warnings
    ), f"expected a {no_change!r} warning from {warn_source}: {resp.data.warnings}"

    after_assocs = slurmdb.get_associations(cluster=local_cluster_name, account=acct)
    assert after_assocs.errors == [], f"unexpected errors: {after_assocs.errors}"
    assert (
        after_assocs.associations == before_assocs.associations
    ), f"associations changed: {after_assocs.associations}"

    after_acct = slurmdb.get_account(acct)
    assert after_acct.errors == [], f"unexpected errors: {after_acct.errors}"
    assert (
        after_acct.accounts == before_acct.accounts
    ), f"account changed: {after_acct.accounts}"


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 11),
    reason="Ticket 25590: slurmdb requests that change nothing returned HTTP 304 before 26.11",
)
def test_users_association_idempotent(
    data_parser, slurmdb, admin_level, assoc_user_account
):
    """POST /slurmdb/<data_parser>/users_association/ returns 200 with warnings (not 304) when user/association already exists."""
    ApiException = data_parser.openapi_client.ApiException

    user, acct = assoc_user_account
    req = data_parser.models.OpenapiUsersAddCondResp(
        association_condition=data_parser.models.UsersAddCond(
            users=[user],
            accounts=[acct],
            clusters=[local_cluster_name],
        ),
        user=data_parser.models.UserShort(),
    )
    # A /slurmdb/ POST that changes nothing answers HTTP 200 with a warning
    # stating that nothing changed.
    no_change = "reports nothing changed"
    warn_source = "slurmdb_users_add_cond"

    resp = slurmdb.post_users_association_with_http_info(
        openapi_users_add_cond_resp=req
    )
    assert resp.status_code == 200, f"initial POST failed: {resp.status_code}"
    assert resp.data.errors == [], f"unexpected errors: {resp.data.errors}"
    assert (
        user in resp.data.added_users
    ), f"user not reported as added: {resp.data.added_users!r}"
    assert not any(
        no_change in w.description for w in resp.data.warnings
    ), f"initial POST unexpectedly reported no change: {resp.data.warnings}"

    before_assocs = slurmdb.get_associations(
        cluster=local_cluster_name, account=acct, user=user
    )
    assert before_assocs.errors == [], f"unexpected errors: {before_assocs.errors}"
    assert (
        len(before_assocs.associations) == 1
    ), f"expected one association, got {len(before_assocs.associations)}"
    before_user = slurmdb.get_user(user)
    assert before_user.errors == [], f"unexpected errors: {before_user.errors}"
    assert len(before_user.users) == 1, f"expected one user: {before_user.users}"

    # The generated client raises ApiException for any non-2xx status.
    try:
        resp = slurmdb.post_users_association_with_http_info(
            openapi_users_add_cond_resp=req
        )
    except ApiException as e:
        pytest.fail(f"idempotent POST raised HTTP {e.status}, expected 200")
    assert resp.status_code == 200, f"idempotent POST: {resp.status_code}"
    assert (
        resp.data.errors == []
    ), f"unexpected errors on idempotent POST: {resp.data.errors}"
    assert user not in (
        resp.data.added_users or ""
    ), f"idempotent POST added something: {resp.data.added_users!r}"
    assert resp.data.warnings, "expected the no-op POST to report a warning"
    assert any(
        w.source == warn_source and no_change in w.description
        for w in resp.data.warnings
    ), f"expected a {no_change!r} warning from {warn_source}: {resp.data.warnings}"

    after_assocs = slurmdb.get_associations(
        cluster=local_cluster_name, account=acct, user=user
    )
    assert after_assocs.errors == [], f"unexpected errors: {after_assocs.errors}"
    assert (
        after_assocs.associations == before_assocs.associations
    ), f"associations changed: {after_assocs.associations}"

    after_user = slurmdb.get_user(user)
    assert after_user.errors == [], f"unexpected errors: {after_user.errors}"
    assert after_user.users == before_user.users, f"user changed: {after_user.users}"


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 11),
    reason="Ticket 25590: slurmdb requests that change nothing returned HTTP 304 before 26.11",
)
def test_users_association_account_not_on_cluster(
    data_parser, slurmdb, admin_level, assoc_user_account, assoc_other_cluster
):
    """POST /slurmdb/<data_parser>/users_association/ skips an account with no association on the target cluster and returns HTTP 200, as sacctmgr add user does."""

    user, acct = assoc_user_account
    other_cluster = assoc_other_cluster

    req = data_parser.models.OpenapiUsersAddCondResp(
        association_condition=data_parser.models.UsersAddCond(
            users=[user],
            accounts=[acct],
            clusters=[other_cluster],
        ),
        user=data_parser.models.UserShort(),
    )

    # An account with no association on a requested cluster is skipped and
    # reported in the response body; a POST that adds nothing returns HTTP 200
    # with a warning stating that nothing changed.
    resp = slurmdb.post_users_association_with_http_info(
        openapi_users_add_cond_resp=req
    )
    assert resp.status_code == 200, f"expected HTTP 200, got {resp.status_code}"
    assert not resp.data.errors, f"unexpected errors: {resp.data.errors}"
    assert any(
        "reports nothing changed" in w.description for w in resp.data.warnings
    ), f"expected a nothing-changed warning: {resp.data.warnings}"
    assert f"No account {acct} on cluster {other_cluster}, skipping." in (
        resp.data.added_users or ""
    ), f"expected the skipped account to be reported: {resp.data.added_users!r}"

    # No association should have been created.
    assocs = slurmdb.get_associations(cluster=other_cluster, account=acct, user=user)
    assert (
        len(assocs.associations) == 0
    ), f"association created despite account not on cluster: {assocs.associations}"
    assert not atf.run_command_output(
        f"sacctmgr -n -P show user {user} format=user",
        user=atf.properties["slurm-user"],
        fatal=True,
    ), f"user {user} created although nothing was added"


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 11),
    reason="Ticket 25590: slurmdb requests that change nothing returned HTTP 304 before 26.11",
)
def test_users_association_clusters_omitted(
    data_parser, slurmdb, admin_level, assoc_user_account, assoc_other_cluster
):
    """POST /slurmdb/<data_parser>/users_association/ with no clusters adds the user only where the account has an association and returns HTTP 200."""

    user, acct = assoc_user_account
    other_cluster = assoc_other_cluster

    req = data_parser.models.OpenapiUsersAddCondResp(
        association_condition=data_parser.models.UsersAddCond(
            users=[user], accounts=[acct]
        ),
        user=data_parser.models.UserShort(),
    )

    # With no clusters listed, clusters where the account has no association are
    # skipped and the request returns HTTP 200.
    resp = slurmdb.post_users_association_with_http_info(
        openapi_users_add_cond_resp=req
    )
    assert resp.status_code == 200, f"expected HTTP 200, got {resp.status_code}"
    assert not resp.data.errors, f"unexpected errors: {resp.data.errors}"
    assert f"No account {acct} on cluster {other_cluster}, skipping." in (
        resp.data.added_users or ""
    ), f"expected {other_cluster} to be reported skipped: {resp.data.added_users!r}"

    assocs = slurmdb.get_associations(
        cluster=local_cluster_name, account=acct, user=user
    )
    assert (
        len(assocs.associations) == 1
    ), f"expected an association on {local_cluster_name}: {assocs.associations}"

    assocs = slurmdb.get_associations(cluster=other_cluster, account=acct, user=user)
    assert (
        len(assocs.associations) == 0
    ), f"association created on {other_cluster}: {assocs.associations}"


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 11),
    reason="Ticket 25590: slurmdb requests that change nothing returned HTTP 304 before 26.11",
)
def test_users_association_missing_account(
    data_parser, slurmdb, admin_level, assoc_user
):
    """POST /slurmdb/<data_parser>/users_association/ skips a nonexistent account and returns HTTP 200, as sacctmgr add user does."""

    user = assoc_user
    bad_acct = f"nonexistent-acct-{random.randrange(0, 99999999999)}"

    req = data_parser.models.OpenapiUsersAddCondResp(
        association_condition=data_parser.models.UsersAddCond(
            users=[user],
            accounts=[bad_acct],
            clusters=[local_cluster_name],
        ),
        user=data_parser.models.UserShort(),
    )

    # A nonexistent account is skipped and reported in the response body;
    # a POST that adds nothing returns HTTP 200 with a warning stating that
    # nothing changed.
    resp = slurmdb.post_users_association_with_http_info(
        openapi_users_add_cond_resp=req
    )
    assert resp.status_code == 200, f"expected HTTP 200, got {resp.status_code}"
    assert not resp.data.errors, f"unexpected errors: {resp.data.errors}"
    assert any(
        "reports nothing changed" in w.description for w in resp.data.warnings
    ), f"expected a nothing-changed warning: {resp.data.warnings}"
    assert f"No account {bad_acct} on cluster {local_cluster_name}, skipping." in (
        resp.data.added_users or ""
    ), f"expected the skipped account to be reported: {resp.data.added_users!r}"

    # Confirm no association was created for the nonexistent account.
    assocs = slurmdb.get_associations(
        cluster=local_cluster_name, account=bad_acct, user=user
    )
    assert (
        len(assocs.associations) == 0
    ), f"association was created for nonexistent account: {assocs.associations}"
    assert not atf.run_command_output(
        f"sacctmgr -n -P show user {user} format=user",
        user=atf.properties["slurm-user"],
        fatal=True,
    ), f"user {user} created although nothing was added"


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 11),
    reason="Ticket 25590: slurmdb requests that change nothing returned HTTP 304 before 26.11",
)
def test_users_association_partial_invalid_account(
    data_parser, slurmdb, admin_level, assoc_user_account
):
    """POST /slurmdb/<data_parser>/users_association/ adds the valid account and skips the invalid one, as sacctmgr add user does."""

    user, acct = assoc_user_account
    bad_acct = f"nonexistent-acct-{random.randrange(0, 99999999999)}"

    req = data_parser.models.OpenapiUsersAddCondResp(
        association_condition=data_parser.models.UsersAddCond(
            users=[user],
            accounts=[acct, bad_acct],
            clusters=[local_cluster_name],
        ),
        user=data_parser.models.UserShort(),
    )

    # Accounts that cannot be added are skipped and reported in the response
    # body; the rest of the request is committed.
    resp = slurmdb.post_users_association_with_http_info(
        openapi_users_add_cond_resp=req
    )
    assert resp.status_code == 200, f"expected HTTP 200, got {resp.status_code}"
    assert not resp.data.errors, f"unexpected errors: {resp.data.errors}"
    assert not any(
        "reports nothing changed" in w.description for w in resp.data.warnings
    ), f"partial add reported no change: {resp.data.warnings}"
    assert f"No account {bad_acct} on cluster {local_cluster_name}, skipping." in (
        resp.data.added_users or ""
    ), f"expected the skipped account to be reported: {resp.data.added_users!r}"

    assocs = slurmdb.get_associations(
        cluster=local_cluster_name, account=acct, user=user
    )
    assert (
        len(assocs.associations) == 1
    ), f"valid account not added: {assocs.associations}"
    assocs = slurmdb.get_associations(
        cluster=local_cluster_name, account=bad_acct, user=user
    )
    assert (
        len(assocs.associations) == 0
    ), f"association created for nonexistent account: {assocs.associations}"
