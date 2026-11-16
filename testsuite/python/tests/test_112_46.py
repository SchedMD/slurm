############################################################################
# Copyright (C) SchedMD LLC.
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
import copy
import getpass
import json
import logging
import os
import pwd
import random
import shlex
import time

import jsonpatch
import pytest
import requests
import yaml

import atf

pytestmark = pytest.mark.slow

random.seed()

cluster_name = f"test-cluster-{random.randrange(0, 99999999999)}"
cluster2_name = f"{cluster_name}-2"
user_name = f"test-user-{random.randrange(0, 99999999999)}"
user_name2 = f"{user_name}-2"
local_user_name = getpass.getuser()
# Not the pytest uid. slurmrestd and the default JWT use that uid.
distinct_token_user_name = "test_112_46_token_user"
account_name = f"test-account-{random.randrange(0, 99999999999)}"
account2_name = f"{account_name}-2"
account3_name = f"{account_name}-3"
coord_name = f"{user_name}-commander"
wckey_name = f"test-wckey-{random.randrange(0, 99999999999)}"
wckey2_name = f"{wckey_name}-2"
qos_name = f"test-qos-{random.randrange(0, 99999999999)}"
qos2_name = f"{qos_name}-2"
resv_name = f"test-reservation-{random.randrange(0, 99999999999)}"
req_node_count = 10

# The data_parser versions to test, all loaded by the same slurmrestd
data_parsers = atf.get_supported_data_parsers()

# The saved OpenAPI specs of these data_parsers were generated with flags
data_parser_flags = {"v0.0.41": "+prefer_refs", "v0.0.42": "+prefer_refs"}

topology_names = [
    "tree",
    "block",
    "flat1",
    "flat2",
    "flat_shorthand",
    "ring",
    "torus",
]
topology_yaml = """
---
- topology: tree
  cluster_default: false
  tree:
    switches:
      - switch: sw_root
        children: s[1-2]
      - switch: s1
        nodes: node[1-2]
      - switch: s2
        nodes: node[3-4]
- topology: block
  cluster_default: false
  block:
    block_sizes:
      - 2
      - 4
    blocks:
      - block: b1
        nodes: node[1-2]
      - block: b2
        nodes: node[3-4]
      - block: b3
        nodes: node[5-6]
      - block: b4
        nodes: node[7-8]
- topology: flat1
  cluster_default: false
  flat:
    alpha_step_rank: false
- topology: flat2
  cluster_default: true
  flat:
    alpha_step_rank: true
# The documented shorthand form, which carries no config object and so
# exercises the default-config branch of the flat topoinfo dump.
- topology: flat_shorthand
  cluster_default: false
  flat: true
- topology: ring
  cluster_default: false
  ring:
    rings:
      - ring: ring0
        nodes: node[1-4]
      - ring: ring1
        nodes: node[5-8]
- topology: torus
  cluster_default: false
  torus3d:
    toruses:
      - name: pod1
        dims:
          x: 2
          y: 2
          z: 2
        nodes: node[1-8]
        placements:
          - dims:
              x: 1
              y: 1
              z: 1
          - dims:
              x: 1
              y: 1
              z: 2
          - dims:
              x: 2
              y: 2
              z: 2
"""
NONEXISTENT_JOB_ID = "999999999"
runtime_hook_marker = "REST_RUNTIME_JOB_DESC_HOOK"
runtime_lua_script = """
function slurm_runtime_setup(id) return slurm.SUCCESS end
function slurm_runtime_cleanup(id) return slurm.SUCCESS end
function slurm_runtime_task_init(id, task_id) return slurm.SUCCESS end
function slurm_runtime_run(id, task_id) return slurm.SUCCESS end
"""


@pytest.fixture(scope="module", autouse=True)
def setup():
    global slurmrestd_url, token, slurmrestd
    global local_cluster_name, partition_name

    openapi_plugins = "slurmctld,slurmdbd"
    if atf.get_version("sbin/slurmrestd") >= (25, 11):
        # openapi/util was added in 25.11
        openapi_plugins += ",util"
    atf.require_slurmrestd(
        openapi_plugins,
        ",".join(p + data_parser_flags.get(p, "") for p in data_parsers),
    )

    atf.require_accounting(modify=True)
    atf.require_nodes(req_node_count)
    atf.require_config_parameter("AllowNoDefAcct", "Yes", source="slurmdbd")
    atf.require_config_parameter("TrackWCKey", "Yes", source="slurmdbd")
    atf.require_config_parameter("TrackWCKey", "Yes")
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt")
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt", source="slurmdbd")
    # The topology endpoints were added in v0.0.46 (26.11), and topology_yaml
    # needs the ring and torus3d plugins of 26.05+
    slurmrestd_version = atf.get_version("sbin/slurmrestd")
    if slurmrestd_version >= (26, 11) and atf.get_version("sbin/slurmd") >= (26, 5):
        atf.require_config_file("topology.yaml", topology_yaml)
    atf.require_slurm_running()

    # Setup OpenAPI client with OpenAPI-Generator once Slurm(restd) is running
    atf.require_openapi_generator("7.3.0")

    # Uncomment the following two lines to generate a new openapi_spec.json
    # file, then it could be moved to the testsuite_data_dir if we really
    # want to change the OpenAPI specs after .0. Load only the data_parser
    # of the spec, as the saved specs are generated with only one.
    # with open("openapi_spec.json", "w") as f:
    #     json.dump(atf.properties["openapi_spec"], f, indent=2)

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
        f"sacctmgr -i add user {local_cluster_name} defaultaccount=root AdminLevel=Admin",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    _wait_for_assoc_mgr_user(local_cluster_name, "AdminLevel=Administrator")
    yield
    atf.cancel_all_jobs()
    _delete_user(local_cluster_name)
    _wait_for_assoc_mgr_user(local_cluster_name, None)


@pytest.fixture(scope="function")
def non_admin(setup):
    atf.run_command(
        f"sacctmgr -i add user {local_cluster_name} defaultaccount=root",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    _wait_for_assoc_mgr_account(local_cluster_name, "root")
    yield
    atf.cancel_all_jobs()
    _delete_user(local_cluster_name)
    _wait_for_assoc_mgr_user(local_cluster_name, None)


@pytest.fixture(scope="function")
def resv_crash(setup):
    """Ensure that slurmrestd is running and reservation is deleted"""

    resv_name = "crash_resv_name"
    yield resv_name

    if not atf.is_slurmrestd_running():
        atf.start_slurmrestd()
        # We have a new port
        atf.properties["openapi_config"].host = atf.properties["slurmrestd_url"]

    atf.run_command(f"scontrol delete reservationname={resv_name}", user="root")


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


@pytest.fixture(scope="module")
def dynamic_node_conf(setup):
    """Sets the required MaxNodeCount + cons_tres for dynamic nodes

    Restarting Slurm for each test of each data_parser takes too long, so the
    configuration is kept until the end of the module. The tests using it are
    the last ones, so that no other test runs with it.
    """
    atf.stop_slurm()
    atf.require_config_parameter("SelectType", "select/cons_tres")
    atf.require_config_parameter("SelectTypeParameters", "CR_CPU")
    atf.require_config_parameter("MaxNodeCount", str(req_node_count + 1))
    atf.start_slurm()


@pytest.fixture(scope="function")
def dynamic_node(dynamic_node_conf):
    """Returns a non-existing node"""
    nonexistent_node_name = "nonexistent_node"

    atf.run_command(
        f"scontrol delete node {nonexistent_node_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
        xfail=True,
    )

    yield nonexistent_node_name

    atf.run_command(
        f"scontrol delete node {nonexistent_node_name}",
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


def test_loaded_versions():
    r = atf.request_slurmrestd("openapi/v3")
    assert r.status_code == 200, f"Unable to get the OpenAPI spec: {r.text}"

    paths = r.json()["paths"].keys()

    # verify the supported plugins are loaded
    for data_parser in data_parsers:
        assert f"/slurm/{data_parser}/jobs/" in paths, f"{data_parser} isn't loaded"
        assert f"/slurmdb/{data_parser}/jobs/" in paths, f"{data_parser} isn't loaded"

    # verify older plugins are not loaded
    oldest = int(data_parsers[0].split(".")[-1])
    for number in range(35, oldest):
        assert (
            f"/slurm/v0.0.{number}/jobs/" not in paths
        ), f"v0.0.{number} shouldn't be loaded"
        assert (
            f"/slurmdb/v0.0.{number}/jobs/" not in paths
        ), f"v0.0.{number} shouldn't be loaded"


def _release_of(number):
    """Returns the Slurm release that added the given data_parser number."""
    releases_since_23_11 = number - 40
    return (
        23 + (releases_since_23_11 + 1) // 2,
        11 if releases_since_23_11 % 2 == 0 else 5,
    )


def _spec_subset(spec, data_parser, plugins):
    """Returns the part of an OpenAPI spec of one data_parser.

    slurmrestd loads all the data_parsers at once, but the saved specs were
    generated loading one data_parser and maybe less openapi plugins. Keep
    only the paths of the data_parser and plugins and the schemas they use.
    """
    subset = copy.deepcopy(spec)
    subset["paths"] = {
        path: value
        for path, value in spec["paths"].items()
        if path.split("/")[1] in plugins and path.split("/")[2] == data_parser
    }

    schemas = spec["components"]["schemas"]
    used = set()
    pending = [subset["paths"]]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            ref = value.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
                name = ref.split("/")[-1]
                if name not in used:
                    used.add(name)
                    pending.append(schemas[name])
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    subset["components"]["schemas"] = {
        name: value for name, value in schemas.items() if name in used
    }

    return subset


def _patch_spec(spec, number):
    """Patch a saved spec with the changes done after it was generated."""
    version = atf.get_version("sbin/slurmrestd")
    schemas = f"/components/schemas/v0.0.{number}_"
    paths = f"/paths/~1slurm~1v0.0.{number}"
    db_paths = f"/paths/~1slurmdb~1v0.0.{number}"
    ops = []

    # The specs of v0.0.41 and v0.0.42 were generated by 25.11 instead of
    # their original versions, so revert changes done since then.
    if number <= 42 and version < (25, 5):
        # Issue 50233: In 25.05 we added the delete reservation endpoint
        ops.append(
            {
                "op": "remove",
                "path": f"{paths}~1reservation~1{{reservation_name}}/delete",
            }
        )

        # In 25.05 we removed frontend code
        for path in (
            f"{db_paths}~1cluster~1{{cluster_name}}/delete/parameters/4/schema/enum/2",
            f"{db_paths}~1cluster~1{{cluster_name}}/get/parameters/4/schema/enum/2",
            f"{schemas}cluster_rec_flags/items/enum/2",
        ):
            ops.append({"op": "add", "path": path, "value": "FRONT_END"})

        # In 25.05 we remove node_record_t->alloc_tres_weighted (!881), and
        # deprecated it in the REST API
        ops.append(
            {
                "op": "remove",
                "path": f"{schemas}node/properties/tres_weighted/deprecated",
            }
        )

    if number <= 44 and version >= (25, 5):
        # Ticket 2450: We finally decided to revert deprecating job_submit_req script field
        ops.append(
            {
                "op": "remove",
                "path": f"{schemas}job_submit_req/properties/script/deprecated",
            }
        )

    if number <= 43 and version >= (25, 11):
        # Ticket 23874: In 25.11 we deprecated parts_packed
        ops.append(
            {
                "op": "add",
                "path": f"{schemas}stats_msg/properties/parts_packed/deprecated",
                "value": True,
            }
        )

        # Ticket 23874: In 25.11 we converted schedule_cycle_sum to int64
        ops.append(
            {
                "op": "replace",
                "path": f"{schemas}stats_msg/properties/schedule_cycle_sum/format",
                "value": "int64",
            }
        )

    if number <= 44 and version >= (26, 5):
        # Issue 50774: reason_uid removed
        ops.append(
            {
                "op": "add",
                "path": f"{schemas}update_node_msg/properties/reason_uid/deprecated",
                "value": True,
            }
        )

    if number <= 45 and version >= (26, 11):
        # Ticket 25180: In 26.11 we removed gres_drained
        ops.append(
            {
                "op": "add",
                "path": f"{schemas}node/properties/gres_drained/deprecated",
                "value": True,
            }
        )

    if number == 46 and version >= (26, 11, 1):
        # NODE.parameters was added to v0.0.46 in 26.11.1. The description
        # is needed, as the comparison only sets descriptions to None.
        ops.append(
            {
                "op": "add",
                "path": f"{schemas}node/properties/parameters",
                "value": {
                    "$ref": "#/components/schemas/v0.0.46_csv_string",
                    "description": "Node-specific additions to SlurmdParameters",
                },
            }
        )

    jsonpatch.JsonPatch(ops).apply(spec, in_place=True)

    # Each data_parser is deprecated in the release where it is the oldest
    # one supported. The spec of v0.0.41 was generated by 25.11, when it was
    # already deprecated.
    deprecated_in = _release_of(number + 3)
    if number == 41 and version < deprecated_in:
        patch = atf.get_deprecated_openapi_spec_patch(spec, undeprecate=True)
        patch.apply(spec, in_place=True)
    elif number != 41 and version >= deprecated_in:
        patch = atf.get_deprecated_openapi_spec_patch(spec)
        patch.apply(spec, in_place=True)


def test_specification(data_parser):
    if data_parser.number == 41 and atf.get_version("sbin/slurmrestd") < (24, 11):
        pytest.skip(
            "Ticket 24276: It fails in mixed versions with too old ones (!2726)"
        )

    if atf.get_version("sbin/slurmrestd") <= _release_of(data_parser.number) + (0,):
        pytest.skip("Specs may change until .0 is released")

    spec_file = f"{atf.properties['testsuite_data_dir']}/openapi_specs/openapi_spec_v{data_parser.number}.json"
    if data_parser.number < 41:
        pytest.skip(f"There is no saved OpenAPI spec for {data_parser.name}")
    assert os.path.exists(
        spec_file
    ), f"Save the OpenAPI spec of {data_parser.name} as {spec_file}, see setup()"
    with open(spec_file) as f:
        saved_spec = json.load(f)

    _patch_spec(saved_spec, data_parser.number)

    plugins = {path.split("/")[1] for path in saved_spec["paths"]}
    atf.assert_openapi_spec_eq(
        saved_spec,
        _spec_subset(atf.properties["openapi_spec"], data_parser.name, plugins),
    )


@pytest.mark.min_data_parser(46, reason="Empty required lists were removed in v0.0.46")
def test_specification_no_empty_required(data_parser):
    """No schema in the spec has an empty "required" list

    The spec declares OpenAPI 3.0.3, which takes "required" from JSON Schema
    Wright Draft 00: the list must have at least one element. An object with
    no required fields has to omit the keyword instead.
    """

    r = atf.request_slurmrestd("openapi/v3")
    assert r.status_code == 200, f"Unable to get the OpenAPI spec: {r.text}"

    # Only the part of the spec of this data_parser
    plugins = {path.split("/")[1] for path in r.json()["paths"]}
    spec = _spec_subset(r.json(), data_parser.name, plugins)

    def _find_empty_required(oas, path):
        """Returns the paths of every object in oas with "required": []"""

        found = []
        if type(oas) is dict:
            if oas.get("required") == []:
                found.append(path)
            for key, value in oas.items():
                found += _find_empty_required(value, f"{path}/{key}")
        elif type(oas) is list:
            for i, value in enumerate(oas):
                found += _find_empty_required(value, f"{path}/{i}")

        return found

    empty = _find_empty_required(spec, "#")
    assert not empty, f"Schemas with an empty required list: {empty}"

    # Objects with required fields must keep their non-empty list
    assert any(
        schema.get("required") for schema in spec["components"]["schemas"].values()
    ), "No schema has a non-empty required list"


def test_db_accounts(data_parser, slurm, slurmdb, create_wckeys, admin_level):
    from openapi_client import ApiClient as Client
    from openapi_client import Configuration as Config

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
    if data_parser.number >= 41:
        resp = slurmdb.get_accounts(deleted="true")
    else:
        resp = slurmdb.get_accounts(with_deleted="true")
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


def test_db_diag(slurmdb, admin_level):
    resp = slurmdb.get_diag()
    assert not resp.warnings
    assert len(resp.errors) == 0
    assert resp.statistics.time_start > 0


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
            assert assoc.shares_raw.number == number
        else:
            assert assoc.shares_raw == number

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
def test_accounts_association_idempotent(
    data_parser, slurmdb, admin_level, assoc_account
):
    """POST /slurmdb/<data_parser>/accounts_association/ returns 200 with warnings (not 304) when account/association already exists."""
    from openapi_client.exceptions import ApiException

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
    from openapi_client.exceptions import ApiException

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
def test_delete_nonexistent_returns_200(slurmdb, admin_level, entity, removed_field):
    """DELETE of a nonexistent entity returns HTTP 200 with a warning, not HTTP 304."""
    from openapi_client.exceptions import ApiException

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


def test_jobs(request, data_parser, slurm, slurmdb, non_admin):
    if data_parser.number < 43:
        # Not strict, as these steps changed since this was found
        request.applymarker(
            pytest.mark.xfail(
                strict=False,
                reason="Ticket 20394 about jobs without associations, fixed for v43+",
            )
        )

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
    assert len(jobs) == 1
    for job in jobs:
        assert job.job_id == jobid1
        assert job.name == run_job_name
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
        assert job.name == run_job_name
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
        assert job.name == run_job_name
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
        f"sacctmgr -i mod user {local_cluster_name} set AdminLevel=Admin",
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
                tres == job_modify.tres.allocated[0]
        assert found_tres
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
                tres == job_modify.tres.allocated[0]
        found_tres = True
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


@pytest.fixture(scope="function")
def reservation(setup):
    # Ensure that ALL nodes are idle before reserving them (or scontrol may return an error)
    nodes = atf.get_nodes()
    for node in nodes:
        atf.wait_for_node_state(node, "IDLE", fatal=True)

    atf.run_command(
        f"scontrol create reservation starttime=now duration=120 user=root nodes=ALL ReservationName={resv_name}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )

    yield

    atf.run_command(
        f"scontrol delete ReservationName={resv_name}",
        user=atf.properties["slurm-user"],
        fatal=False,
    )


def test_resv(slurm, reservation, admin_level):
    resp = slurm.get_reservation(resv_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.reservations
    for resv in resp.reservations:
        assert resv.name == resv_name

    resp = slurm.get_reservations()
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.reservations

    # Delete reservation
    if atf.get_version("sbin/slurmrestd") >= (25, 5):
        resp = slurm.delete_reservation(resv_name)
        assert not resp.warnings and not resp.errors
        assert resv_name not in [
            r.name for r in slurm.get_reservations().reservations
        ], f"Reservation {resv_name} should be deleted"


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
    # Runs after test_jobs, which expects slurmctld to list only its own jobs.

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
    # Runs after test_jobs, which expects slurmctld to list only its own jobs.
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


def test_partitions(slurm):
    resp = slurm.get_partition(partition_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.partitions
    for part in resp.partitions:
        assert part.name == partition_name

    resp = slurm.get_partitions()
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.partitions


@pytest.mark.min_data_parser(
    45, reason="The partition update endpoints were added in v0.0.45"
)
def test_partition_get_post_roundtrip(data_parser, slurm, admin_level):
    """GET one partition, POST the same partition descriptions as an update.

    Echoing read-only fields (cluster, totals, tres, etc.) may produce warnings
    but must not produce errors.
    """

    get_resp = slurm.get_partition(partition_name)
    assert len(get_resp.errors) == 0, "GET partition should not return errors"
    assert len(get_resp.warnings) == 0, "GET partition should not return warnings"
    assert len(get_resp.partitions) == 1, "GET partition should return one partition"

    for part in get_resp.partitions:
        assert part.name == partition_name, "GET should return the requested partition"

    req = data_parser.models.OpenapiPartitionsModReq(partitions=get_resp.partitions)
    post_resp = slurm.post_partitions(req)
    assert len(post_resp.errors) == 0, "POST echoed partition must not return errors"


@pytest.mark.min_data_parser(
    45, reason="The partition update endpoints were added in v0.0.45"
)
def test_post_partitions(data_parser, slurm, admin_level):

    part_1_name = "part_1"
    part_2_name = "part_2"

    nodes = list(atf.get_nodes().keys())
    part_1_nodes = atf.run_command_output(
        f"scontrol show hostlist {','.join(nodes[0:5])}"
    ).strip()
    part_2_nodes = atf.run_command_output(
        f"scontrol show hostlist {','.join(nodes[5:10])}"
    ).strip()

    req = data_parser.models.OpenapiPartitionsModReq(
        partitions=[
            data_parser.models.PartitionInfo(
                name=part_1_name,
                nodes=dict(configured=part_1_nodes),
                flags=[
                    "HIDDEN",
                    "NO_ROOT",
                    "ROOT_ONLY",
                    "REQ_RESV",
                    "LLN",
                    "PDOI",
                ],
                preempt_mode=[
                    "REQUEUE",
                ],
                defaults=dict(
                    partition_memory_per_cpu=data_parser.models.Uint64NoValStruct(
                        set=True,
                        number=10,
                    ),
                ),
                partition=dict(oversubscribe="FORCE:5", exclusive="USER"),
            ),
            data_parser.models.PartitionInfo(
                name=part_2_name,
                nodes=dict(configured=part_2_nodes),
                flags=[
                    "LLN",
                ],
                preempt_mode=["DISABLED"],
                defaults=dict(
                    partition_memory_per_node=data_parser.models.Uint64NoValStruct(
                        set=True,
                        number=12,
                    )
                ),
                partition=dict(oversubscribe="YES:6", exclusive="NO"),
            ),
        ]
    )

    # Create partitions part_1 and part_2
    resp = slurm.post_partitions(req)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    # Check that they were created
    resp = slurm.get_partitions()
    assert len(resp.errors) == 0
    match_cnt = 0
    inx = 0
    for part in resp.partitions:
        if part.name == part_1_name:
            inx = 0
        elif part.name == part_2_name:
            inx = 1
        else:
            continue

        match_cnt += 1

        assert (
            req.partitions[inx].nodes.configured == part.nodes.configured
        ), "Partition was not created with the correct nodes"
        assert set(req.partitions[inx].flags) == set(
            part.flags
        ), "Partition was not create with the correct flags"
        assert set(req.partitions[inx].preempt_mode) == set(
            part.preempt_mode
        ), "Partition was not create with the correct PreemptMode"
        if req.partitions[inx].defaults.partition_memory_per_cpu:
            assert (
                req.partitions[inx].defaults.partition_memory_per_cpu.number
                == part.defaults.partition_memory_per_cpu.number
            ), "Partition was not create with the correct DefMemPerCpu"
        if req.partitions[inx].defaults.partition_memory_per_node:
            assert (
                req.partitions[inx].defaults.partition_memory_per_node.number
                == part.defaults.partition_memory_per_node.number
            ), "Partition was not create with the correct DefMemPerNode"
        assert req.partitions[inx].partition is not None
        assert part.partition is not None
        assert (
            req.partitions[inx].partition.oversubscribe == part.partition.oversubscribe
        ), "Partition oversubscribe string did not round-trip"

    assert match_cnt == 2

    # Test updating
    req.partitions[0].nodes.configured = part_2_nodes  # swap nodes
    req.partitions[1].nodes.configured = part_1_nodes
    req.partitions[0].flags = [  # clear all flags
        "HIDDEN_CLEAR",
        "NO_ROOT_CLEAR",
        "ROOT_ONLY_CLEAR",
        "REQ_RESV_CLEAR",
        "LLN_CLEAR",
        "PDOI_CLEAR",
    ]
    req.partitions[1].flags = [  # append HIDDEN to existing LLN
        "HIDDEN",
    ]
    req.partitions[0].partition.oversubscribe = "NO"
    req.partitions[0].partition.exclusive = "TOPO"
    req.partitions[1].partition.oversubscribe = "FORCE:1"
    req.partitions[1].partition.exclusive = "USER"

    resp = slurm.post_partitions(req)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0

    # Check that they were updated
    resp = slurm.get_partitions()
    assert len(resp.errors) == 0
    match_cnt = 0
    for part in resp.partitions:
        if part.name == part_1_name:
            inx = 0
        elif part.name == part_2_name:
            inx = 1
        else:
            continue

        match_cnt += 1

        assert (
            req.partitions[inx].nodes.configured == part.nodes.configured
        ), "Partition nodes failed to update"
        if inx == 0:
            assert (
                len(part.flags) == 0
            ), f"Partition flags were not all cleared during update: {part.flags}"
        else:
            assert set(part.flags) == {
                "HIDDEN",
                "LLN",
            }, "Partition flags did not update correctly"

        assert (
            req.partitions[inx].partition.oversubscribe == part.partition.oversubscribe
        ), "Partition oversubscribe failed to update"
        assert (
            req.partitions[inx].partition.exclusive == part.partition.exclusive
        ), "Partition exclusive failed to update"

    assert match_cnt == 2

    atf.run_command_output(f"scontrol delete partition {part_1_name}")
    atf.run_command_output(f"scontrol delete partition {part_2_name}")


@pytest.mark.min_data_parser(
    45, reason="The partition update endpoints were added in v0.0.45"
)
def test_delete_partition(data_parser, slurm, admin_level):
    partition_name = "new_partition"
    atf.run_command_output(f"scontrol create partitionname={partition_name}")
    assert partition_name in atf.get_partitions(), "Failed to create partition"
    resp = slurm.delete_partition(partition_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert partition_name not in atf.get_partitions(), "Failed to delete partition"


def test_nodes(data_parser, slurm, admin_level):

    node_name = None
    reasonuid = None
    resp = slurm.get_nodes()
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.nodes
    for node in resp.nodes:
        if "IDLE" in node.state:
            node_name = node.name
            # comment = node.comment
            extra = node.extra
            feat = node.features
            actfeat = node.active_features
            # state = node.state
            reason = node.reason
            reasonuid = node.reason_set_by_user
            break

    # Skip if no idle nodes are found
    if node_name is None:
        pytest.fail("No idle nodes are found")

    if reasonuid is None or len(reasonuid) <= 0:
        reasonuid = local_user_name

    node = data_parser.models.UpdateNodeMsg(
        comment="test node comment",
        extra="test node extra",
        features=[
            "feat1",
            "feat2",
            "feat3",
        ],
        features_act=[
            "feat1",
            "feat3",
        ],
        state=["DRAIN"],
        reason="testing",
        reason_uid=local_user_name,
    )

    resp = slurm.post_node(node_name, update_node_msg=node)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0

    resp = slurm.get_node(node_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.nodes
    for node in resp.nodes:
        assert node.name == node_name
        assert node.comment == "test node comment"
        assert node.extra == "test node extra"
        assert "DRAIN" in node.state
        assert node.reason == "testing"
        assert node.reason_set_by_user == local_user_name

    ncomment = "test comment comment 2"
    node = data_parser.models.UpdateNodeMsg(
        comment=ncomment,
        extra=extra,
        features=feat,
        features_act=actfeat,
        state=["RESUME"],
        reason=reason,
        reason_uid=reasonuid,
    )

    resp = slurm.post_node(node_name, node)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0

    resp = slurm.get_node(node_name)
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.nodes
    for node in resp.nodes:
        assert node.name == node_name
        assert node.comment == ncomment
        assert node.extra == extra


@pytest.mark.min_data_parser(47, reason="Node parameters were added in v0.0.47")
def test_node_parameters(data_parser, slurm, admin_level):
    """GET /node/{name} reports the node's Parameters as a list"""
    node_name = "node1"
    node_parameters = ["allow_ecores", "contain_spank"]

    # Restores the original configuration after the test
    atf.set_node_parameter(node_name, "Parameters", ",".join(node_parameters))
    resp = slurm.get_node(node_name)
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert not resp.warnings, f"unexpected warnings: {resp.warnings}"
    assert len(resp.nodes) == 1
    assert resp.nodes[0].name == node_name
    assert resp.nodes[0].parameters == node_parameters, (
        f"GET /node/{node_name} should return the Parameters from the NodeName"
        f" line, got: {resp.nodes[0].parameters}"
    )


@pytest.mark.min_data_parser(
    46, reason="Rejecting suspend_time without power save was added in v0.0.46"
)
def test_slurmrestd_update_node_suspend_time_power_save_disabled(
    data_parser, slurm, admin_level
):
    """A finite suspend_time update is rejected while power save is disabled"""
    atf.require_config_parameter("SuspendProgram", None)

    resp = slurm.get_nodes()
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert resp.nodes, "expected at least one node"
    node_name = resp.nodes[0].name

    body = _slurmrestd_post(
        f"/slurm/{data_parser.name}/node/{node_name}",
        {"suspend_time": 300},
        expect_status=422,
    )
    assert body.get("errors"), (
        "Updating suspend_time over REST should be rejected when power save"
        f" is not configured, got: {body}"
    )
    # HTTP 422 covers many Slurm errors, so pin ESLURM_DISABLED (2037)
    assert 2037 in [
        e.get("error_number") for e in body["errors"]
    ], f"expected ESLURM_DISABLED (2037) from update_node(), got: {body['errors']}"


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 5, 3),
    reason="Ticket 25532: GET nodes with update_time returned HTTP 500 before 26.05.3",
)
def test_slurmrestd_slurm_nodes_update_time(data_parser, slurm, admin_level):
    """GET /nodes with update_time from a prior last_update succeeds."""
    resp = slurm.get_nodes()
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert resp.last_update is not None, "GET /nodes missing last_update"
    node_name = None
    for node in resp.nodes:
        if node.name:
            node_name = node.name
            break
    assert node_name, "expected at least one node from GET /nodes"
    expected_nodes = {node.name for node in resp.nodes if node.name}
    before_update = resp.last_update.number

    atf.run_command(
        f"scontrol update nodename={node_name} " "comment=slurmrestd-nodes-update-time",
        user=atf.properties["slurm-user"],
        fatal=True,
    )

    update_time = str(before_update)
    r = atf.request_slurmrestd(
        f"slurm/{data_parser.name}/nodes?update_time={update_time}"
    )
    assert r.status_code == 200, (
        f"GET /nodes with update_time={update_time} "
        f"returned HTTP {r.status_code}: {r.text[:500]}"
    )
    body = r.json()
    assert not body.get("errors"), (
        f"GET /nodes with update_time={update_time} "
        f"returned errors: {body.get('errors')}"
    )
    assert not body.get("warnings"), (
        f"GET /nodes with update_time={update_time} "
        f"returned warnings: {body.get('warnings')}"
    )
    nodes = body.get("nodes")
    assert nodes, "expected the changed node to be returned for a diverged update_time"
    changed = next((n for n in nodes if n.get("name") == node_name), None)
    assert changed, f"changed node {node_name} missing from response"
    assert (
        changed.get("comment") == "slurmrestd-nodes-update-time"
    ), f"changed node {node_name} did not reflect the updated comment"
    returned_nodes = {n.get("name") for n in nodes if n.get("name")}
    assert returned_nodes >= expected_nodes, (
        "expected the entire node collection to be returned for a diverged "
        f"update_time, missing: {expected_nodes - returned_nodes}"
    )
    after_update = body.get("last_update", {}).get("number")
    assert after_update, "response missing last_update"
    assert (
        after_update >= before_update
    ), f"last_update ({after_update}) went backwards past update_time ({before_update})"


@pytest.mark.skipif(
    atf.get_version("sbin/slurmrestd") < (26, 5, 3),
    reason="Ticket 25532: GET nodes with update_time returned HTTP 500 before 26.05.3",
)
def test_slurmrestd_slurm_nodes_update_time_no_change(data_parser, slurm):
    """GET /nodes with a future update_time returns 304 Not Modified."""
    r = atf.request_slurmrestd(f"slurm/{data_parser.name}/nodes?update_time=4102444800")
    assert r.status_code == 304, (
        f"GET /nodes with a future update_time "
        f"returned HTTP {r.status_code}: {r.text[:500]}"
    )
    assert not r.text, f"expected an empty body on 304, got: {r.text[:500]}"


def test_ping(slurm):
    resp = slurm.get_ping()
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0


def test_diag(slurm):
    resp = slurm.get_diag()
    assert len(resp.warnings) == 0
    assert len(resp.errors) == 0
    assert resp.statistics


def test_licenses(slurm):
    resp = slurm.get_licenses()
    assert len(resp.errors) == 0


@pytest.mark.min_data_parser(43, reason="Creating reservations was added in v0.0.43")
@pytest.mark.parametrize(
    "flags",
    [[], ["IGNORE_JOBS"], ["IGNORE_JOBS", "MAGNETIC"]],
)
def test_reservations(data_parser, slurm, flags, admin_level):

    resv_name = "test_resv"
    users = ["root", "atf"]
    duration = data_parser.models.Uint32NoValStruct(number=300, set=True)
    start_time = data_parser.models.Uint64NoValStruct(
        number=int(time.time()) + 60, set=True
    )
    end_time = data_parser.models.Uint64NoValStruct(
        number=start_time.number + duration.number * 60, set=True
    )
    partition = "primary"
    node_list = ["node1", "node7"]

    # Create a reservation
    logging.debug(f"Creating reservation '{resv_name}'...")
    reservation_info = data_parser.models.ReservationDescMsg(
        name=resv_name,
        users=users,
        duration=duration,
        start_time=start_time,
        node_list=node_list,
        partition=partition,
        flags=flags,
    )
    resp = slurm.post_reservations(
        data_parser.models.ReservationModReq(reservations=[reservation_info])
    )
    assert resp.reservations, f"Reservation {resv_name} should be created"
    assert not resp.warnings and not resp.errors

    # Verify the fields of the response
    retrieved_reservation = resp.reservations[0]
    assert (
        retrieved_reservation.name == resv_name
    ), f"Field 'name' should be {resv_name}"
    assert (
        retrieved_reservation.partition == partition
    ), f"Field 'partition' should be {partition}"
    assert (
        retrieved_reservation.node_list == node_list
    ), f"Field 'node_list' should be {node_list}"
    assert retrieved_reservation.users == users, f"Field 'users' should be {users}"
    assert (
        retrieved_reservation.start_time.number == start_time.number
    ), f"Field 'start_time' should be {start_time}"
    assert (
        retrieved_reservation.duration.number == duration.number
    ), f"Field 'duration' should be {duration}"
    assert (
        # SPEC_NODES is automatically added
        set([flag for flag in retrieved_reservation.flags if flag != "SPEC_NODES"])
        == set(flags)
    ), f"Field 'flags' should be {flags}"

    # Verify fields of reservation created
    resp = slurm.get_reservation(resv_name)
    assert len(resp.reservations) == 1, f"Reservation '{resv_name}' should be returned"

    retrieved_reservation = resp.reservations[0]
    assert (
        retrieved_reservation.name == resv_name
    ), f"Field 'name' should be {resv_name}"
    assert (
        retrieved_reservation.partition == partition
    ), f"Field 'partition' should be {partition}"
    assert (
        atf.node_range_to_list(retrieved_reservation.node_list) == node_list
    ), f"Field 'node_list' should be {node_list}"
    assert (
        retrieved_reservation.users.split(",") == users
    ), f"Field 'users' should be {users}"
    assert (
        retrieved_reservation.start_time.number == start_time.number
    ), f"Field 'start_time' should be {start_time}"
    assert (
        retrieved_reservation.end_time.number == end_time.number
    ), f"Field 'end_time' should be {end_time}"
    assert (
        # SPEC_NODES is automatically added
        set([flag for flag in retrieved_reservation.flags if flag != "SPEC_NODES"])
        == set(flags)
    ), f"Field 'flags' should be {flags}"

    # Update reservation
    new_end_time = retrieved_reservation.end_time.number + 300
    new_users = ["root"]
    new_node_list = ["node2"]
    new_start_time = data_parser.models.Uint64NoValStruct(
        number=int(time.time()) + 90, set=True
    )
    new_flags = ["IGNORE_JOBS", "MAGNETIC", "USER_DELETE"]

    update_info = data_parser.models.ReservationDescMsg(
        name=resv_name,
        end_time=data_parser.models.Uint64NoValStruct(set=True, number=new_end_time),
        users=new_users,
        node_list=new_node_list,
        start_time=new_start_time,
        flags=new_flags,
    )
    resp = slurm.post_reservation(update_info)
    assert resp.reservations, "Reservation should be updated"
    assert not resp.warnings and not resp.errors

    # Validate update
    resp = slurm.get_reservation(resv_name)
    assert len(resp.reservations) == 1, f"Reservation '{resv_name}' should be returned"

    updated = resp.reservations[0]

    assert updated.end_time.number == new_end_time
    assert updated.users.split(",") == new_users, f"Field 'users' should be {new_users}"
    assert (
        atf.node_range_to_list(updated.node_list) == new_node_list
    ), f"Field 'node_list' should be {new_node_list}"
    assert (
        updated.start_time.number == new_start_time.number
    ), f"Field 'start_time' should be {new_start_time}"
    assert (
        # SPEC_NODES is automatically added
        set([flag for flag in updated.flags if flag != "SPEC_NODES"])
        == set(new_flags)
    ), f"Field 'flags' should be {flags}"

    # Delete reservation
    resp = slurm.delete_reservation(reservation_name=resv_name)
    assert not resp.warnings and not resp.errors
    assert resv_name not in [
        r.name for r in slurm.get_reservations().reservations
    ], f"Reservation {resv_name} should be deleted"


# Test until endpoints
@pytest.fixture
def util_api(data_parser):
    yield data_parser.util


@pytest.mark.min_data_parser(44, reason="The util endpoints were added in v0.0.44")
def test_util_hostnames(data_parser, util_api):

    hostnames = ["node01", "node02", "node03"]
    request_body = data_parser.models.OpenapiHostlistReqResp(hostlist="node[01-03]")

    response = util_api.post_hostnames(openapi_hostlist_req_resp=request_body)
    assert response.hostnames is not None
    assert isinstance(response.hostnames, list)
    assert all(isinstance(host, str) for host in response.hostnames)
    assert hostnames == response.hostnames


@pytest.mark.min_data_parser(44, reason="The util endpoints were added in v0.0.44")
def test_util_hostlist(data_parser, util_api):

    request_body = data_parser.models.OpenapiHostnamesReqResp(
        hostnames=["node01", "node02", "node03"]
    )
    response = util_api.post_hostlist(openapi_hostnames_req_resp=request_body)
    assert response.hostlist is not None
    assert isinstance(response.hostlist, str)
    assert "node[01-03]" == response.hostlist


@pytest.mark.min_data_parser(43, reason="Creating reservations was added in v0.0.43")
@pytest.mark.xfail(
    atf.get_version("sbin/slurmrestd") < (25, 5, 1),
    reason="Ticket 23038 (!1574): slurmrestd - Fix crash for /reservations endpoint when a valid reservation_desc_msg body without node_list string array is submitted.",
)
def test_resv_crash(data_parser, slurm, admin_level, resv_crash):
    """Check for xfree crash (bug 23038)"""

    # Don't overlap with other resv in case of restd crash/restart
    resv_name = resv_crash
    users = ["root", "atf"]
    duration = data_parser.models.Uint32NoValStruct(number=1, set=True)
    start_time = data_parser.models.Uint64NoValStruct(
        number=int(time.time()) + 10000000,
        set=True,
    )
    partition = "primary"

    # Create a reservation with empty node_list
    reservation_info = data_parser.models.ReservationDescMsg(
        name=resv_name,
        users=users,
        duration=duration,
        start_time=start_time,
        partition=partition,
        node_list=[],
    )
    # Exception means restd crashed
    resp = slurm.post_reservations(
        data_parser.models.ReservationModReq(reservations=[reservation_info])
    )
    assert (
        not resp.warnings and not resp.errors
    ), "We should be able to get the server response from this message"


# Fields that legitimately differ between two independent dumps of the same
# config: runtime counters and the build/boot/update timestamps. The CLI and
# REST calls each sample a separate RPC, so these can disagree without a bug.
conf_volatile_fields = {
    "BOOT_TIME",
    "NEXT_JOB_ID",
    "next_job_id",
    "LastUpdate",
    "controllers",
}


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmrestd_slurm_conf(data_parser, slurm):
    """GET /slurm/<data_parser>/conf returns a well-formed slurm.conf payload."""
    resp = slurm.get_conf()
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert not resp.warnings, f"unexpected warnings: {resp.warnings}"
    assert resp.slurm_conf, "empty slurm_conf payload"
    assert resp.slurm_conf.cluster_name == atf.get_config_parameter(
        "ClusterName"
    ), "slurm_conf ClusterName does not match the running config"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmrestd_slurm_conf_update_time_no_change(data_parser, slurm):
    """A future update_time yields a no-change response with an empty body."""
    resp = slurm.get_conf(update_time="4102444800")
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert resp.warnings, "expected a no-change warning"
    assert not resp.slurm_conf, "expected empty body on no-change"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmrestd_slurm_conf_update_time_past(data_parser, slurm):
    """A past update_time still returns the full slurm.conf payload."""
    resp = slurm.get_conf(update_time="1")
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert resp.slurm_conf, "expected a full payload for a past update_time"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmrestd_slurm_conf_rejects_non_get(data_parser):
    """Only GET is registered for /slurm/<data_parser>/conf."""
    r = requests.post(
        f"{atf.properties['slurmrestd_url']}/slurm/{data_parser.name}/conf",
        headers=atf.properties["slurmrestd-headers"],
        timeout=30,
    )
    # A non-GET on a GET-only path is not served: slurmrestd's router returns
    # 404 (ESLURM_REST_UNKNOWN_URL) today. Accept 405 too so a future change to
    # the more correct status doesn't break this.
    assert r.status_code in (
        404,
        405,
    ), f"expected 404/405, got {r.status_code}: {r.text[:200]}"


@pytest.mark.min_data_parser(
    45, reason="Dumping the configuration as data was added in v0.0.45"
)
def test_scontrol_show_config_json(data_parser):
    """`scontrol show config --json=<data_parser>` emits a well-formed slurm_conf."""
    blob = json.loads(
        atf.run_command_output(
            f"scontrol show config --json={data_parser.name}", fatal=True
        )
    )
    assert blob["errors"] == [], f"unexpected errors: {blob['errors']}"
    assert blob["slurm_conf"], "empty slurm_conf payload"


@pytest.mark.min_data_parser(
    45, reason="Dumping the configuration as data was added in v0.0.45"
)
def test_scontrol_show_config_yaml(data_parser):
    """`scontrol show config --yaml=<data_parser>` produces the same shape as --json."""
    blob = yaml.safe_load(
        atf.run_command_output(
            f"scontrol show config --yaml={data_parser.name}", fatal=True
        )
    )
    assert blob["errors"] == [], f"unexpected errors: {blob['errors']}"
    assert blob["slurm_conf"], "empty slurm_conf payload"


@pytest.mark.skipif(
    atf.get_version("bin/scontrol") < (26, 5),
    reason="Ticket 24164: scontrol show config --json was added in 26.05",
)
def test_scontrol_show_config_json_list(data_parser):
    """`scontrol show config --json=list` lists the data_parser plugins."""
    out = atf.run_command_output("scontrol show config --json=list", fatal=True)
    assert data_parser.name in out, f"{data_parser.name} not listed in: {out}"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurm_conf_cli_matches_slurmrestd(data_parser):
    """scontrol --json=<data_parser> and /slurm/<data_parser>/conf yield equivalent payloads."""
    cli = json.loads(
        atf.run_command_output(
            f"scontrol show config --json={data_parser.name}", fatal=True
        )
    )["slurm_conf"]
    rest = atf.request_slurmrestd(f"slurm/{data_parser.name}/conf").json()["slurm_conf"]
    assert cli.get("ClusterName"), "slurm_conf payload missing ClusterName"
    cli = {k: v for k, v in cli.items() if k not in conf_volatile_fields}
    rest = {k: v for k, v in rest.items() if k not in conf_volatile_fields}
    assert cli == rest, "scontrol and slurmrestd slurm_conf payloads differ"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmrestd_slurmdbd_conf(data_parser, slurmdb):
    """GET /slurmdb/<data_parser>/conf returns a well-formed slurmdbd.conf payload."""
    resp = slurmdb.get_conf()
    assert not resp.errors, f"unexpected errors: {resp.errors}"
    assert not resp.warnings, f"unexpected warnings: {resp.warnings}"
    assert resp.slurmdbd_conf, "empty slurmdbd_conf payload"
    assert resp.slurmdbd_conf.dbd_host, "slurmdbd_conf missing DbdHost"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmrestd_slurmdbd_conf_rejects_non_get(data_parser):
    """Only GET is registered for /slurmdb/<data_parser>/conf."""
    r = requests.post(
        f"{atf.properties['slurmrestd_url']}/slurmdb/{data_parser.name}/conf",
        headers=atf.properties["slurmrestd-headers"],
        timeout=30,
    )
    # See test_slurmrestd_slurm_conf_rejects_non_get: a non-GET on a
    # GET-only path is not served (404 today, 405 acceptable).
    assert r.status_code in (
        404,
        405,
    ), f"expected 404/405, got {r.status_code}: {r.text[:200]}"


@pytest.mark.min_data_parser(
    45, reason="Dumping the configuration as data was added in v0.0.45"
)
def test_sacctmgr_show_config_json(data_parser):
    """`sacctmgr show config --json=<data_parser>` emits a well-formed slurmdbd_conf."""
    blob = json.loads(
        atf.run_command_output(
            f"sacctmgr show config --json={data_parser.name}", fatal=True
        )
    )
    assert blob["errors"] == [], f"unexpected errors: {blob['errors']}"
    assert blob["slurmdbd_conf"], "empty slurmdbd_conf payload"


@pytest.mark.min_data_parser(
    45, reason="Dumping the configuration as data was added in v0.0.45"
)
def test_sacctmgr_show_config_yaml(data_parser):
    """`sacctmgr show config --yaml=<data_parser>` produces the same shape as --json."""
    blob = yaml.safe_load(
        atf.run_command_output(
            f"sacctmgr show config --yaml={data_parser.name}", fatal=True
        )
    )
    assert blob["errors"] == [], f"unexpected errors: {blob['errors']}"
    assert blob["slurmdbd_conf"], "empty slurmdbd_conf payload"


@pytest.mark.skipif(
    atf.get_version("bin/sacctmgr") < (26, 5),
    reason="Ticket 24164: sacctmgr show config --json was added in 26.05",
)
def test_sacctmgr_show_config_json_list(data_parser):
    """`sacctmgr show config --json=list` lists the data_parser plugins."""
    out = atf.run_command_output("sacctmgr show config --json=list", fatal=True)
    assert data_parser.name in out, f"{data_parser.name} not listed in: {out}"


@pytest.mark.min_data_parser(45, reason="The conf endpoints were added in v0.0.45")
def test_slurmdbd_conf_cli_matches_slurmrestd(data_parser):
    """sacctmgr --json=<data_parser> and /slurmdb/<data_parser>/conf yield equivalent payloads."""
    cli = json.loads(
        atf.run_command_output(
            f"sacctmgr show config --json={data_parser.name}", fatal=True
        )
    )["slurmdbd_conf"]
    rest = atf.request_slurmrestd(f"slurmdb/{data_parser.name}/conf").json()[
        "slurmdbd_conf"
    ]
    assert cli.get("DbdHost"), "slurmdbd_conf payload missing DbdHost"
    cli = {k: v for k, v in cli.items() if k not in conf_volatile_fields}
    rest = {k: v for k, v in rest.items() if k not in conf_volatile_fields}
    assert cli == rest, "sacctmgr and slurmrestd slurmdbd_conf payloads differ"


@pytest.mark.min_data_parser(46, reason="The topology endpoints were added in v0.0.46")
def test_default_topology(data_parser, slurm):
    """GET /slurm/<data_parser>/default/topology/ returns the cluster's default topology."""

    expected = data_parser.models.TopoInfo(
        block=[],
        flat=data_parser.models.TopologyFlatConfig(alpha_step_rank=True),
        ring=[],
        torus3d=[],
        tree=[],
    )
    r = slurm.get_default_topology()
    assert len(r.errors) == 0, f"unexpected errors: {r.errors}"
    assert len(r.warnings) == 0, f"unexpected warnings: {r.warnings}"
    assert (
        r.topology == expected
    ), f"GET /slurm/{data_parser.name}/default/topology did not return the cluster default"


def _expected_topo_info(data_parser, name):
    """Return the TopoInfo model that the named topology should dump."""

    tree_expected = data_parser.models.TopoInfo(
        block=[],
        flat={},
        ring=[],
        torus3d=[],
        tree=[
            data_parser.models.TopoInfoTreeRecord(
                level=1,
                link_speed=0,
                name="sw_root",
                nodes="node[1-4]",
                switches="s[1-2]",
            ),
            data_parser.models.TopoInfoTreeRecord(
                level=0, link_speed=0, name="s1", nodes="node[1-2]", switches=""
            ),
            data_parser.models.TopoInfoTreeRecord(
                level=0, link_speed=0, name="s2", nodes="node[3-4]", switches=""
            ),
        ],
    )

    block_expected = data_parser.models.TopoInfo(
        block=[
            data_parser.models.TopoInfoBlockRecord(
                aggregated=False,
                block_index=0,
                name="b1",
                nodes="node[1-2]",
                block_size=2,
            ),
            data_parser.models.TopoInfoBlockRecord(
                aggregated=False,
                block_index=1,
                name="b2",
                nodes="node[3-4]",
                block_size=2,
            ),
            data_parser.models.TopoInfoBlockRecord(
                aggregated=False,
                block_index=2,
                name="b3",
                nodes="node[5-6]",
                block_size=2,
            ),
            data_parser.models.TopoInfoBlockRecord(
                aggregated=False,
                block_index=3,
                name="b4",
                nodes="node[7-8]",
                block_size=2,
            ),
            data_parser.models.TopoInfoBlockRecord(
                aggregated=True,
                block_index=4,
                name="b[1-2]",
                nodes="node[1-4]",
                block_size=4,
            ),
            data_parser.models.TopoInfoBlockRecord(
                aggregated=True,
                block_index=5,
                name="b[3-4]",
                nodes="node[5-8]",
                block_size=4,
            ),
        ],
        flat={},
        ring=[],
        torus3d=[],
        tree=[],
    )

    flat1_expected = data_parser.models.TopoInfo(
        block=[],
        flat=data_parser.models.TopologyFlatConfig(alpha_step_rank=False),
        ring=[],
        torus3d=[],
        tree=[],
    )

    flat2_expected = data_parser.models.TopoInfo(
        block=[],
        flat=data_parser.models.TopologyFlatConfig(alpha_step_rank=True),
        ring=[],
        torus3d=[],
        tree=[],
    )

    ring_expected = data_parser.models.TopoInfo(
        block=[],
        flat={},
        ring=[
            data_parser.models.TopoInfoRingRecord(
                name="ring0", nodes="node[1-4]", ring_index=0, size=4
            ),
            data_parser.models.TopoInfoRingRecord(
                name="ring1", nodes="node[5-8]", ring_index=1, size=4
            ),
        ],
        torus3d=[],
        tree=[],
    )

    torus_expected = data_parser.models.TopoInfo(
        block=[],
        flat={},
        ring=[],
        torus3d=[
            data_parser.models.TopoInfoTorus3dRecord(
                name="pod1",
                nodes="node[1-8]",
                dims=data_parser.models.Torus3dDims(x=2, y=2, z=2),
                placements=[
                    data_parser.models.TopoInfoTorus3dPlacement(
                        dims=data_parser.models.Torus3dDims(x=1, y=1, z=1),
                        placement_size=1,
                        anchors=8,
                    ),
                    data_parser.models.TopoInfoTorus3dPlacement(
                        dims=data_parser.models.Torus3dDims(x=1, y=1, z=2),
                        placement_size=2,
                        anchors=4,
                    ),
                    data_parser.models.TopoInfoTorus3dPlacement(
                        dims=data_parser.models.Torus3dDims(x=2, y=2, z=2),
                        placement_size=8,
                        anchors=1,
                    ),
                ],
            )
        ],
        tree=[],
    )

    return {
        "tree": tree_expected,
        "block": block_expected,
        "flat1": flat1_expected,
        "flat2": flat2_expected,
        "flat_shorthand": flat1_expected,
        "ring": ring_expected,
        "torus": torus_expected,
    }[name]


@pytest.mark.parametrize("name", topology_names)
@pytest.mark.min_data_parser(46, reason="The topology endpoints were added in v0.0.46")
def test_topology_by_name(data_parser, slurm, name):
    """GET /slurm/<data_parser>/topology/{topology_name} returns that topology."""
    r = slurm.get_topology(topology_name=name)
    assert len(r.errors) == 0, f"unexpected errors for {name}: {r.errors}"
    assert len(r.warnings) == 0, f"unexpected warnings for {name}: {r.warnings}"
    assert r.topology == _expected_topo_info(
        data_parser, name
    ), f"GET /slurm/{data_parser.name}/topology/{name} returned the wrong payload"


@pytest.mark.min_data_parser(46, reason="The topology endpoints were added in v0.0.46")
def test_topology_unknown_name(data_parser, slurm):
    """An unconfigured topology name is rejected rather than returning data."""
    from openapi_client.api_response import ApiResponse
    from openapi_client.exceptions import ApiException

    try:
        # This should throw an exception
        slurm.get_topology_with_http_info("non_existent_topology")
        assert (
            False
        ), "slurm_v0046_get_topology_with_http_info should have raised an exception"
    except ApiException as e:
        response = slurm.api_client.deserialize(
            response=ApiResponse(data=e.body),
            response_type=data_parser.model_name("OpenapiTopoInfoResp"),
        )
        # Validate there is an error and no warnings
        assert e.status == 404, f"expected HTTP 404, got {e.status}"
        assert (
            len(response.errors) == 1
        ), f"expected exactly one error, got {response.errors}"
        assert (
            response.errors[0].error == "Requested topology not found"
        ), f"unexpected error text: {response.errors[0].error}"
        assert not response.warnings, f"unexpected warnings: {response.warnings}"
        assert response.meta, "error response carried no meta"


@pytest.mark.parametrize("name", topology_names)
@pytest.mark.min_data_parser(
    46, reason="Dumping topologies as data was added in v0.0.46"
)
def test_topology_cli_matches_slurmrestd(data_parser, name):
    """scontrol --json=<data_parser> and /slurm/<data_parser>/topology/{name} agree."""
    cli = json.loads(
        atf.run_command_output(
            f"scontrol show topology {name} --json={data_parser.name}", fatal=True
        )
    )["topology"]
    rest = atf.request_slurmrestd(f"slurm/{data_parser.name}/topology/{name}").json()[
        "topology"
    ]
    assert cli == rest, f"scontrol and slurmrestd topology payloads differ for {name}"


@pytest.mark.min_data_parser(
    46, reason="Dumping topologies as data was added in v0.0.46"
)
def test_default_topology_cli_matches_slurmrestd(data_parser):
    """scontrol --json=<data_parser> and /slurm/<data_parser>/default/topology agree."""
    cli = json.loads(
        atf.run_command_output(
            f"scontrol show topology --json={data_parser.name}", fatal=True
        )
    )["topology"]
    rest = atf.request_slurmrestd(f"slurm/{data_parser.name}/default/topology").json()[
        "topology"
    ]
    assert cli == rest, "scontrol and slurmrestd default topology payloads differ"


@pytest.mark.parametrize("endpoint", ["default/topology", "topology/tree"])
@pytest.mark.min_data_parser(46, reason="The topology endpoints were added in v0.0.46")
def test_slurmrestd_topology_rejects_non_get(data_parser, endpoint):
    """Only GET is registered for the topology endpoints."""
    path = f"slurm/{data_parser.name}/{endpoint}"
    r = requests.post(
        f"{atf.properties['slurmrestd_url']}/{path}",
        headers=atf.properties["slurmrestd-headers"],
        timeout=30,
    )
    # A non-GET on a GET-only path is not served: slurmrestd's router returns
    # 404 (ESLURM_REST_UNKNOWN_URL) today. Accept 405 too so a future change to
    # the more correct status doesn't break this.
    assert r.status_code in (
        404,
        405,
    ), f"expected 404/405 for POST /{path}, got {r.status_code}: {r.text[:200]}"


def _assert_job_requeue(jobid, expected_state, expected_reason, held):
    for t in atf.timer(fatal=True):
        if int(atf.get_job_parameter(jobid, "Restarts", quiet=True)) > 0:
            break

    atf.wait_for_job_state(
        jobid,
        expected_state,
        desired_reason=expected_reason,
        fatal=True,
    )

    if held:
        assert (
            atf.get_job_parameter(jobid, "Priority", quiet=True) == 0
        ), "Held job should have priority 0"


def _get_running_array_tasks(jobid, task_count):
    atf.wait_for_job_state(jobid, "RUNNING", fatal=True)
    task_ids = list(atf.get_jobs(job_id=jobid, quiet=True))
    assert len(task_ids) == task_count, f"Array job should have {task_count} tasks"
    for task_id in task_ids:
        atf.wait_for_job_state(task_id, "RUNNING", fatal=True)
    return task_ids


@pytest.mark.parametrize(
    "query_params,expected_state,expected_reason",
    [
        pytest.param({}, "PENDING", "BeginTime", id="no_flags"),
        pytest.param({"incomplete": "True"}, "PENDING", "BeginTime", id="incomplete"),
        pytest.param(
            {"hold": "True"}, "PENDING", "job_requeued_in_held_state", id="hold"
        ),
        pytest.param(
            {"hold": "True", "special_exit": "True"},
            "SPECIAL_EXIT",
            "job_requeued_in_held_state",
            id="special_exit",
        ),
    ],
)
@pytest.mark.min_data_parser(45, reason="The requeue endpoints were added in v0.0.45")
def test_job_requeue(
    data_parser, slurm, query_params, expected_state, expected_reason, non_admin
):
    """Test single job requeue endpoint"""

    jobid = atf.submit_job_sbatch("--requeue --wrap='sleep infinity' -a1-2", fatal=True)
    task_ids = _get_running_array_tasks(jobid, 2)

    # Requeue it
    resp = slurm.get_job_requeue(str(jobid), **query_params)
    assert not resp.warnings, "Requeue response should have no warnings"
    assert not resp.errors, "Requeue response should have no errors"
    # Verify that the response has a status since it is an array job
    assert len(resp.status) == 1, "Array job requeue should populate status"
    assert resp.status[0].job_id == jobid, "Status job_id should match requeued job"
    assert resp.status[0].error_code == 0, "Requeue status should have no error"

    # Make sure every task of the array requeued
    for task_id in task_ids:
        _assert_job_requeue(
            task_id, expected_state, expected_reason, "hold" in query_params
        )


@pytest.mark.min_data_parser(45, reason="The requeue endpoints were added in v0.0.45")
def test_job_requeue_incomplete(data_parser, slurm, non_admin):
    """The Incomplete flag skips jobs that have already completed"""

    jobid = atf.submit_job_sbatch("--requeue --wrap='exit 0'", fatal=True)
    atf.wait_for_job_state(jobid, "COMPLETED", fatal=True)

    # With the Incomplete flag the completed job is left untouched
    resp = slurm.get_job_requeue(str(jobid), incomplete="True")
    assert not resp.errors, "Requeue response should have no errors"
    assert (
        atf.get_job_parameter(jobid, "JobState", quiet=True) == "COMPLETED"
    ), "Incomplete flag should not requeue a completed job"
    assert (
        int(atf.get_job_parameter(jobid, "Restarts", quiet=True)) == 0
    ), "Incomplete flag should not requeue a completed job"

    # Without the flag the same completed job is requeued
    resp = slurm.get_job_requeue(str(jobid))
    assert not resp.errors, "Requeue response should have no errors"
    _assert_job_requeue(jobid, "PENDING", "BeginTime", False)


@pytest.mark.parametrize(
    "requeue_flags,expected_state,expected_reason,held",
    [
        pytest.param(None, "PENDING", "BeginTime", False, id="no_flags"),
        pytest.param(
            ["Hold"], "PENDING", "job_requeued_in_held_state", True, id="hold"
        ),
        pytest.param(
            ["Hold", "SpecialExit"],
            "SPECIAL_EXIT",
            "job_requeued_in_held_state",
            True,
            id="special_exit",
        ),
    ],
)
@pytest.mark.min_data_parser(45, reason="The requeue endpoints were added in v0.0.45")
def test_jobs_requeue(
    data_parser, slurm, requeue_flags, expected_state, expected_reason, held, non_admin
):
    """Test batch jobs requeue endpoint"""

    jobids = []
    jobids.append(
        atf.submit_job_sbatch("--requeue --wrap='sleep infinity' -a1-2", fatal=True)
    )
    jobids.append(
        atf.submit_job_sbatch("--requeue --wrap='sleep infinity' -a1-2", fatal=True)
    )

    # Wait for every task of both arrays to go from PENDING to RUNNING
    task_ids = []
    for jobid in jobids:
        task_ids.extend(_get_running_array_tasks(jobid, 2))

    # Batch requeue both jobs
    requeue_params = {
        "jobs": [str(jid) for jid in jobids],
    }
    if requeue_flags:
        requeue_params["flags"] = requeue_flags
    requeue_req = data_parser.models.OpenapiJobsRequeueQuery(**requeue_params)
    resp = slurm.post_jobs_requeue(
        openapi_jobs_requeue_query=requeue_req,
    )
    assert not resp.warnings, "Requeue response should have no warnings"
    assert not resp.errors, "Requeue response should have no errors"
    # Verify that the response has a status since these are array jobs
    assert len(resp.status) == 2, "Each requeued array job should have a status"
    for i in range(len(jobids)):
        assert len(resp.status[i]) == 1, "Array job status should have one entry"
        assert resp.status[i][0].job_id == jobids[i], "Status job_id should match"
        assert resp.status[i][0].error_code == 0, "Requeue status should have no error"

    # Make sure every task of both arrays requeued
    for task_id in task_ids:
        _assert_job_requeue(task_id, expected_state, expected_reason, held)


@pytest.mark.min_data_parser(45, reason="The requeue endpoints were added in v0.0.45")
def test_jobs_requeue_incomplete(data_parser, slurm, non_admin):
    """The batch Incomplete flag skips only the jobs that have completed"""

    done_id = atf.submit_job_sbatch("--requeue --wrap='exit 0'", fatal=True)
    atf.wait_for_job_state(done_id, "COMPLETED", fatal=True)
    running_id = atf.submit_job_sbatch("--requeue --wrap='sleep infinity'", fatal=True)
    atf.wait_for_job_state(running_id, "RUNNING", fatal=True)

    requeue_req = data_parser.models.OpenapiJobsRequeueQuery(
        jobs=[str(done_id), str(running_id)], flags=["Incomplete"]
    )
    resp = slurm.post_jobs_requeue(
        openapi_jobs_requeue_query=requeue_req,
    )
    assert not resp.warnings, "Requeue response should have no warnings"
    assert not resp.errors, "Requeue response should have no errors"

    assert (
        atf.get_job_parameter(done_id, "JobState", quiet=True) == "COMPLETED"
    ), "Incomplete flag should not requeue a completed job"
    assert (
        int(atf.get_job_parameter(done_id, "Restarts", quiet=True)) == 0
    ), "Incomplete flag should not requeue a completed job"
    _assert_job_requeue(running_id, "PENDING", "BeginTime", False)


@pytest.mark.min_data_parser(45, reason="The requeue endpoints were added in v0.0.45")
def test_job_requeue_special_exit_requires_hold(data_parser, slurm, non_admin):
    """SpecialExit without Hold is rejected by both requeue endpoints"""
    from openapi_client.api_response import ApiResponse
    from openapi_client.exceptions import ApiException

    jobid = atf.submit_job_sbatch("--requeue --wrap='sleep infinity'", fatal=True)
    atf.wait_for_job_state(jobid, "RUNNING", fatal=True)

    # GET single job endpoint rejects SpecialExit without Hold
    try:
        slurm.get_job_requeue_with_http_info(str(jobid), special_exit="True")
        assert False, "SpecialExit without Hold should raise an exception"
    except ApiException as e:
        response = slurm.api_client.deserialize(
            response=ApiResponse(data=e.body),
            response_type=data_parser.model_name("OpenapiResp"),
        )
        assert e.status != 200, "Rejected request should not return HTTP 200"
        assert len(response.errors) == 1, "Rejected request should report one error"
        assert not response.warnings, "Rejected request should have no warnings"

    # POST batch endpoint rejects SpecialExit without Hold
    requeue_req = data_parser.models.OpenapiJobsRequeueQuery(
        jobs=[str(jobid)], flags=["SpecialExit"]
    )
    try:
        slurm.post_jobs_requeue_with_http_info(openapi_jobs_requeue_query=requeue_req)
        assert False, "SpecialExit without Hold should raise an exception"
    except ApiException as e:
        response = slurm.api_client.deserialize(
            response=ApiResponse(data=e.body),
            response_type=data_parser.model_name("OpenapiResp"),
        )
        assert e.status != 200, "Rejected request should not return HTTP 200"
        assert len(response.errors) == 1, "Rejected request should report one error"
        assert not response.warnings, "Rejected request should have no warnings"

    # The rejected requests did not requeue or hold the job
    assert (
        atf.get_job_parameter(jobid, "JobState", quiet=True) == "RUNNING"
    ), "Rejected requeue should leave the job running"


@pytest.mark.min_data_parser(45, reason="The requeue endpoints were added in v0.0.45")
def test_job_requeue_invalid_job(data_parser, slurm):
    """Requeuing a nonexistent job reports an error"""
    from openapi_client.api_response import ApiResponse
    from openapi_client.exceptions import ApiException

    # A job id above MaxJobId is never assigned, so it cannot exist
    bad_jobid = int(atf.get_config_parameter("MaxJobId")) + 1
    try:
        slurm.get_job_requeue_with_http_info(str(bad_jobid))
        assert False, "Requeuing a nonexistent job should raise an exception"
    except ApiException as e:
        response = slurm.api_client.deserialize(
            response=ApiResponse(data=e.body),
            response_type=data_parser.model_name("OpenapiResp"),
        )
        assert e.status != 200, "Nonexistent job requeue should not return HTTP 200"
        assert response.errors, "Nonexistent job requeue should report an error"

    requeue_req = data_parser.models.OpenapiJobsRequeueQuery(jobs=[str(bad_jobid)])
    try:
        slurm.post_jobs_requeue_with_http_info(openapi_jobs_requeue_query=requeue_req)
        assert False, "Requeuing a nonexistent job should raise an exception"
    except ApiException as e:
        response = slurm.api_client.deserialize(
            response=ApiResponse(data=e.body),
            response_type=data_parser.model_name("OpenapiResp"),
        )
        assert e.status != 200, "Nonexistent job requeue should not return HTTP 200"
        assert response.errors, "Nonexistent job requeue should report an error"


@pytest.mark.skipif(
    "daemon" not in {p.pw_name for p in pwd.getpwall()},
    reason="Issue 50672: nobody is reserved, so a local daemon user is needed",
)
@pytest.mark.min_data_parser(45, reason="The requeue endpoints were added in v0.0.45")
def test_job_requeue_permission_denied(data_parser, non_admin):
    """A denied requeue reports a per-job error in the status array"""
    import openapi_client

    # Slurm reserves "nobody" and rejects its tokens outright
    non_owner = "daemon"

    jobid = atf.submit_job_sbatch("--requeue --wrap='sleep infinity' -a1-2", fatal=True)
    atf.wait_for_job_state(jobid, "RUNNING", fatal=True)

    # Mint a token for an unprivileged user that does not own the job
    token = atf.get_jwt_token(
        token_user=non_owner,
        user=atf.properties["slurm-user"],
        fatal=True,
        quiet=True,
    )
    config = openapi_client.Configuration()
    config.host = atf.properties["slurmrestd_url"]
    config.access_token = token
    other = atf.openapi_data_parser(
        data_parser.name, openapi_client.ApiClient(config)
    ).slurm

    # A user that does not own the job cannot requeue it, so the denial comes
    # back as a per-job error in the status array, not a top-level error
    resp = other.get_job_requeue(str(jobid))
    assert not resp.errors, "Per-job denial should not report a top-level error"
    assert len(resp.status) == 1, "Denied array requeue should report one status"
    assert (
        resp.status[0].error_code == 2002
    ), "Denied requeue should report ESLURM_ACCESS_DENIED"

    requeue_req = data_parser.models.OpenapiJobsRequeueQuery(jobs=[str(jobid)])
    resp = other.post_jobs_requeue(
        openapi_jobs_requeue_query=requeue_req,
    )
    assert not resp.errors, "Per-job denial should not report a top-level error"
    assert len(resp.status) == 1, "Batch requeue should report one status per job"
    assert len(resp.status[0]) == 1, "Denied array requeue should report one status"
    assert (
        resp.status[0][0].error_code == 2002
    ), "Denied requeue should report ESLURM_ACCESS_DENIED"

    # The job was left running, not requeued
    assert (
        int(atf.get_job_parameter(jobid, "Restarts", quiet=True)) == 0
    ), "Denied requeue should not requeue the job"


@pytest.mark.min_data_parser(45, reason="The requeue endpoints were added in v0.0.45")
def test_job_requeue_single_task(data_parser, slurm, non_admin):
    """Both requeue endpoints requeue a single array task by its #_# id"""

    jobid = atf.submit_job_sbatch("--requeue --wrap='sleep infinity' -a1-3", fatal=True)
    _get_running_array_tasks(jobid, 3)

    # Resolve the raw job ids of every task (stable across the requeue)
    task_1, task_2, task_3 = [
        next(iter(atf.get_jobs(job_id=f"{jobid}_{i}", quiet=True))) for i in (1, 2, 3)
    ]

    # Hold so each requeued task stays PENDING for a deterministic check
    resp = slurm.get_job_requeue(f"{jobid}_1", hold="True")
    assert not resp.errors, "Requeue response should have no errors"
    _assert_job_requeue(task_1, "PENDING", "job_requeued_in_held_state", True)
    for task_id in (task_2, task_3):
        assert (
            atf.get_job_parameter(task_id, "JobState", quiet=True) == "RUNNING"
        ), "The other array tasks should keep running"

    requeue_req = data_parser.models.OpenapiJobsRequeueQuery(
        jobs=[f"{jobid}_2"], flags=["Hold"]
    )
    resp = slurm.post_jobs_requeue(
        openapi_jobs_requeue_query=requeue_req,
    )
    assert not resp.errors, "Requeue response should have no errors"
    _assert_job_requeue(task_2, "PENDING", "job_requeued_in_held_state", True)
    assert (
        atf.get_job_parameter(task_3, "JobState", quiet=True) == "RUNNING"
    ), "The other array task should keep running"


@pytest.mark.min_data_parser(45, reason="The requeue endpoints were added in v0.0.45")
def test_job_requeue_non_array(data_parser, slurm, non_admin):
    """A non-array job requeues with an empty status list"""

    jobid = atf.submit_job_sbatch("--requeue --wrap='sleep infinity'", fatal=True)
    atf.wait_for_job_state(jobid, "RUNNING", fatal=True)

    resp = slurm.get_job_requeue(str(jobid))
    assert not resp.errors, "Requeue response should have no errors"
    # A non-array job does not populate the status list
    assert len(resp.status) == 0, "Non-array requeue should have an empty status"

    _assert_job_requeue(jobid, "PENDING", "BeginTime", False)


@pytest.mark.min_data_parser(45, reason="The requeue endpoints were added in v0.0.45")
def test_job_requeue_not_requeueable(data_parser, slurm, non_admin):
    """Neither requeue endpoint requeues a job submitted with --no-requeue"""

    jobid = atf.submit_job_sbatch(
        "--no-requeue --wrap='sleep infinity' -a1-2", fatal=True
    )
    task_ids = _get_running_array_tasks(jobid, 2)

    resp = slurm.get_job_requeue(str(jobid))
    assert not resp.errors, "Per-job refusal should not report a top-level error"
    assert len(resp.status) == 1, "Refused array requeue should report one status"
    assert (
        resp.status[0].error_code == 2037
    ), "Refused requeue should report ESLURM_DISABLED"

    requeue_req = data_parser.models.OpenapiJobsRequeueQuery(jobs=[str(jobid)])
    resp = slurm.post_jobs_requeue(
        openapi_jobs_requeue_query=requeue_req,
    )
    assert not resp.errors, "Per-job refusal should not report a top-level error"
    assert len(resp.status) == 1, "Batch requeue should report one status per job"
    assert len(resp.status[0]) == 1, "Refused array requeue should report one status"
    assert (
        resp.status[0][0].error_code == 2037
    ), "Refused requeue should report ESLURM_DISABLED"

    for task_id in task_ids:
        assert (
            int(atf.get_job_parameter(task_id, "Restarts", quiet=True)) == 0
        ), "A --no-requeue job should never be requeued"
        assert (
            atf.get_job_parameter(task_id, "JobState", quiet=True) == "RUNNING"
        ), "A --no-requeue job should keep running"


@pytest.mark.parametrize("legal_state", ["CLOUD", "FUTURE", "EXTERNAL"])
@pytest.mark.min_data_parser(44, reason="The new node endpoint was added in v0.0.44")
def test_legal_node_creation(
    data_parser, slurm, admin_level, legal_state, dynamic_node
):

    request_body = data_parser.models.OpenapiCreateNodeReq(
        node_conf=f"nodename={dynamic_node} State={legal_state}"
    )

    response = slurm.post_new_node(openapi_create_node_req=request_body)

    # Validate there are no errors or warnings, and the meta data exits
    assert not response.errors
    assert not response.warnings
    assert response.meta

    # Validate the node exists and is in the correct state
    node_states = atf.get_node_parameter(dynamic_node, "state")
    assert (
        legal_state in node_states
    ), f"Dynamic node should have {legal_state} in its state only has {node_states}"
    assert (
        "DYNAMIC_NORM" in node_states
    ), "Dynamic node should have DYNAMIC_NORM in its state"


@pytest.mark.parametrize(
    "illegal_state", ["DOWN", "DRAIN", "FAIL", "FAILING", "UNKNOWN"]
)
@pytest.mark.min_data_parser(44, reason="The new node endpoint was added in v0.0.44")
def test_illegal_node_creation(
    data_parser, slurm, admin_level, illegal_state, dynamic_node
):
    from openapi_client.api_response import ApiResponse
    from openapi_client.exceptions import ApiException

    request_body = data_parser.models.OpenapiCreateNodeReq(
        node_conf=f"nodename={dynamic_node} State={illegal_state}"
    )

    try:
        # This should throw an exception
        slurm.post_new_node_with_http_info(openapi_create_node_req=request_body)
        assert (
            False
        ), "slurm_v0046_post_new_node_with_http_info should have raised an exception"
    except ApiException as e:
        response = slurm.api_client.deserialize(
            response=ApiResponse(data=e.body),
            response_type=data_parser.model_name("OpenapiResp"),
        )
        # Validate there is an error and no warnings
        assert e.status != 200
        assert len(response.errors) == 1  # error about wrong state
        assert not response.warnings
        assert response.meta

    # Validate the node doesn't exist
    atf.run_command(
        f"scontrol show NodeName={dynamic_node}",
        user="slurm",
        xfail=True,
        fatal=True,
    )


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
