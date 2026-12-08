############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""test_102_32.py - coordinators raising limits are checked against the parent.

A coordinator may not increase job limits above the parent's. The check must
compare the requested value with the parent association's limit, not with the
current value of the association being modified: an unlimited parent never
blocks an increase, and a limited parent blocks anything above it even when the
child has no limit of its own yet.

Max limits are copied down to children that do not set them, so they are only
compared against the nearest parent. Grp limits are enforced by slurmctld at
every level up the tree, so they are compared against every ancestor.
"""

import pytest

import atf

acct = "test_acct_102_32"
child = "test_child_102_32"
sibling = "test_sibling_102_32"
top = "test_top_102_32"
grandchild = "test_grandchild_102_32"

# The name sacctmgr show assoc format= uses, where it differs from the one
# used with set.
SHOW_NAMES = {
    "GrpSubmitJobs": "GrpSubmit",
    "MaxSubmitJobs": "MaxSubmit",
    "MinPrioThresh": "MinPrioThreshold",
}


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_version(
        (26, 11, 1),
        "sbin/slurmdbd",
        reason="Coordinator limit checks against the parent require Slurm 26.11.1",
    )
    atf.require_accounting(modify=True)
    atf.require_slurm_running()
    # root and SlurmUser are not held to the coordinator limits, so as the
    # coordinator they would be allowed everything.
    if atf.is_super_user():
        pytest.skip("root and SlurmUser are not limited as a coordinator")
    # An operator or administrator is not held to the coordinator limits.
    user = atf.get_user_name()
    admin_level = atf.run_command_output(
        f"sacctmgr -n -P show user {user} format=AdminLevel",
        user=atf.properties["slurm-user"],
        fatal=True,
    ).strip()
    if admin_level not in ("", "None"):
        pytest.skip(
            f"{user} has AdminLevel {admin_level}, not limited as a coordinator"
        )


@pytest.fixture(scope="function")
def accts_and_coordinator():
    """Add acct with a sub-account, and make the test user coordinator of acct."""
    user = atf.get_user_name()
    slurm_user = atf.properties["slurm-user"]

    atf.run_command(f"sacctmgr -i add account {acct}", user=slurm_user, fatal=True)
    atf.run_command(
        f"sacctmgr -i add account {child} parent={acct}",
        user=slurm_user,
        fatal=True,
    )
    atf.run_command(
        f"sacctmgr -i add user {user} account={acct}",
        user=slurm_user,
        fatal=True,
    )
    atf.run_command(
        f"sacctmgr -i add coordinator account={acct} names={user}",
        user=slurm_user,
        fatal=True,
    )

    yield user

    atf.run_command(
        f"sacctmgr -i remove coordinator account={acct} names={user}",
        user=slurm_user,
        fatal=True,
    )
    atf.run_command(
        f"sacctmgr -i remove user {user} account={acct}",
        user=slurm_user,
        fatal=True,
    )
    # Remove the sub-account before its parent.
    atf.run_command(
        f"sacctmgr -i remove account {child},{acct}", user=slurm_user, fatal=True
    )


@pytest.fixture(scope="function")
def grandchild_acct(accts_and_coordinator):
    """Add a grandchild account: acct (coordinated) -> child -> grandchild."""
    slurm_user = atf.properties["slurm-user"]
    atf.run_command(
        f"sacctmgr -i add account {grandchild} parent={child}",
        user=slurm_user,
        fatal=True,
    )

    yield grandchild

    atf.run_command(
        f"sacctmgr -i remove account {grandchild}", user=slurm_user, fatal=True
    )


@pytest.fixture(scope="function")
def top_acct(accts_and_coordinator):
    """Add an account above acct, outside what the coordinator controls."""
    slurm_user = atf.properties["slurm-user"]
    atf.run_command(f"sacctmgr -i add account {top}", user=slurm_user, fatal=True)
    atf.run_command(
        f"sacctmgr -i modify account {acct} set parent={top}",
        user=slurm_user,
        fatal=True,
    )

    yield top

    atf.run_command(
        f"sacctmgr -i modify account {acct} set parent=root",
        user=slurm_user,
        fatal=True,
    )
    atf.run_command(f"sacctmgr -i remove account {top}", user=slurm_user, fatal=True)


@pytest.fixture(scope="function")
def sibling_acct(accts_and_coordinator):
    """Add a second account under acct, so an account can be moved to it."""
    slurm_user = atf.properties["slurm-user"]
    atf.run_command(
        f"sacctmgr -i add account {sibling} parent={acct}",
        user=slurm_user,
        fatal=True,
    )

    yield sibling

    atf.run_command(
        f"sacctmgr -i remove account {sibling}", user=slurm_user, fatal=True
    )


@pytest.fixture(scope="function")
def user_assoc(accts_and_coordinator):
    """Add a user association under child, which the coordinator does not own."""
    slurm_user = atf.properties["slurm-user"]

    atf.run_command(
        f"sacctmgr -i add user {slurm_user} account={child}",
        user=slurm_user,
        fatal=True,
    )

    yield slurm_user

    atf.run_command(
        f"sacctmgr -i remove user {slurm_user} account={child}",
        user=slurm_user,
        fatal=True,
    )


def admin_set(name, limits):
    atf.run_command(
        f"sacctmgr -i modify account {name} set {limits}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )


def coord_set(name, limits, coord):
    return atf.run_command(
        f"sacctmgr -i modify account {name} set {limits}", user=coord
    )


def show(name, field, user=None):
    """Return the value of a limit on the association, as sacctmgr shows it."""
    show_field = SHOW_NAMES.get(field, field)
    output = atf.run_command_output(
        f"sacctmgr -n -P show assoc account={name} format=User,{show_field}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    for line in output.splitlines():
        line_user, _, value = line.partition("|")
        if line_user == (user or ""):
            return value.strip()
    pytest.fail(f"No association found for {name} user={user}: {output}")


def assert_refused(result, name, field, before, user=None):
    """The increase was refused because of the limit, and nothing changed."""
    assert result["exit_code"] != 0, f"{field} above the limit was allowed"
    output = (result["stderr"] + result["stdout"]).lower()
    assert "increase" in output, f"Refusal did not mention the increase: {output}"
    assert (
        show(name, field, user) == before
    ), f"{field} on {name} changed even though the update was refused"


def assert_changed(result, name, field, before, user=None):
    """The update was accepted and the stored limit is not what it was."""
    assert result["exit_code"] == 0, f"{field} update refused: {result['stderr']}"
    assert (
        show(name, field, user) != before
    ), f"{field} on {name} was not changed by the accepted update"


def params(rows):
    """Parametrize rows named by their first value, the limit being tested."""
    return [pytest.param(*row, id=row[0]) for row in rows]


@pytest.mark.parametrize(
    "field,low,high",
    params([("GrpTRES", "billing=1000", "billing=2000"), ("MaxJobs", "10", "20")]),
)
def test_unlimited_parent_allows_increase(accts_and_coordinator, field, low, high):
    """An increase on a child whose parent is unlimited is allowed."""
    admin_set(child, f"{field}={low}")

    result = coord_set(child, f"{field}={high}", accts_and_coordinator)

    assert result["exit_code"] == 0, f"Increase refused: {result['stderr']}"
    assert show(child, field) == high, f"{field} was not set to {high}"


@pytest.mark.parametrize(
    "field,parent,low,mid,high",
    params(
        [
            ("GrpTRES", "billing=5000", "billing=1000", "billing=4000", "billing=6000"),
            ("GrpTRESMins", "cpu=5000", "cpu=1000", "cpu=4000", "cpu=6000"),
            ("GrpTRESRunMins", "cpu=5000", "cpu=1000", "cpu=4000", "cpu=6000"),
            ("MaxTRES", "cpu=50", "cpu=10", "cpu=40", "cpu=60"),
            ("MaxTRESMins", "cpu=50", "cpu=10", "cpu=40", "cpu=60"),
            ("MaxTRESPerNode", "cpu=50", "cpu=10", "cpu=40", "cpu=60"),
            ("GrpJobs", "50", "10", "40", "60"),
            ("GrpJobsAccrue", "50", "10", "40", "60"),
            ("GrpSubmitJobs", "50", "10", "40", "60"),
            ("GrpWall", "50", "10", "40", "60"),
            ("MaxJobs", "50", "10", "40", "60"),
            ("MaxJobsAccrue", "50", "10", "40", "60"),
            ("MaxSubmitJobs", "50", "10", "40", "60"),
            ("MaxWall", "50", "10", "40", "60"),
            ("Priority", "50", "10", "40", "60"),
            # A higher threshold is more restrictive, so it is the other way.
            ("MinPrioThresh", "50", "90", "60", "40"),
        ]
    ),
)
def test_limited_parent_bounds_increase(
    accts_and_coordinator, field, parent, low, mid, high
):
    """An increase is allowed up to and including the parent's limit."""
    admin_set(acct, f"{field}={parent}")
    unset = show(child, field)

    # A child that sets no limit of its own is bounded by the parent too.
    result = coord_set(child, f"{field}={high}", accts_and_coordinator)
    assert_refused(result, child, field, unset)

    admin_set(child, f"{field}={low}")
    low_shown = show(child, field)

    result = coord_set(child, f"{field}={mid}", accts_and_coordinator)
    assert_changed(result, child, field, low_shown)
    mid_shown = show(child, field)

    # Equal to the parent is not above it.
    result = coord_set(child, f"{field}={parent}", accts_and_coordinator)
    assert_changed(result, child, field, mid_shown)
    parent_shown = show(child, field)

    result = coord_set(child, f"{field}={high}", accts_and_coordinator)
    assert_refused(result, child, field, parent_shown)


def test_relative_tres_increase_checked_against_parent(accts_and_coordinator):
    """GrpTRES billing+=N is checked against the value it ends up with."""
    atf.require_version(
        (26, 5),
        "bin/sacctmgr",
        reason="Issue 50369: sacctmgr accepts TRES += and -= since 26.05",
    )
    admin_set(acct, "GrpTRES=billing=5000")
    admin_set(child, "GrpTRES=billing=4000")
    before = show(child, "GrpTRES")

    result = coord_set(child, "GrpTRES=billing+=2000", accts_and_coordinator)

    assert_refused(result, child, "GrpTRES", before)


def test_tres_unset_on_parent_does_not_hide_later_tres(accts_and_coordinator):
    """A TRES the parent leaves unlimited must not end the check early."""
    admin_set(acct, "GrpTRES=billing=5000")
    before = show(child, "GrpTRES")

    result = coord_set(child, "GrpTRES=cpu=100,billing=6000", accts_and_coordinator)

    assert_refused(result, child, "GrpTRES", before)


@pytest.mark.parametrize(
    "field,parent,own,unrelated,worse",
    [
        # (limit, parent, child's own, TRES the update changes, TRES it can
        # not make any worse)
        pytest.param(
            "GrpTRES", "cpu=100", "cpu=200,mem=1000", "mem=500", "cpu=250", id="GrpTRES"
        ),
        pytest.param(
            "MaxTRES", "cpu=100", "cpu=200,mem=1000", "mem=500", "cpu=250", id="MaxTRES"
        ),
        # A half-life is checked in the other direction, shorter is worse.
        pytest.param(
            "TresDecayHalfLife",
            "cpu=3600,mem=3600",
            "cpu=1800",
            "mem=7200",
            "cpu=900",
            id="TresDecayHalfLife",
            marks=pytest.mark.skipif(
                atf.get_version("bin/sacctmgr") < (26, 11),
                reason="sacctmgr TresDecayHalfLife requires Slurm 26.11",
            ),
        ),
    ],
)
def test_unchanged_tres_not_compared(
    accts_and_coordinator, field, parent, own, unrelated, worse
):
    """A TRES the request leaves alone does not make the update fail.

    The child already has a cpu limit the coordinator could not set. That can
    only be set by an admin. A coordinator changing another TRES must not be
    refused because of it, but still can not make cpu any worse.
    """
    admin_set(acct, f"{field}={parent}")
    admin_set(child, f"{field}={own}")
    before = show(child, field)

    result = coord_set(child, f"{field}={unrelated}", accts_and_coordinator)
    assert_changed(result, child, field, before)
    assert unrelated in show(child, field), f"{unrelated} was not set in {field}"

    before = show(child, field)
    result = coord_set(child, f"{field}={worse}", accts_and_coordinator)
    assert_refused(result, child, field, before)


@pytest.mark.parametrize(
    "field,parent,over,lower,higher,clear",
    params(
        [
            ("MaxJobs", "50", "100", "80", "120", "-1"),
            ("GrpJobs", "50", "100", "80", "120", "-1"),
            ("GrpTRES", "cpu=50", "cpu=100", "cpu=80", "cpu=120", "cpu=-1"),
        ]
    ),
)
def test_lowering_limit_above_parent_allowed(
    accts_and_coordinator, field, parent, over, lower, higher, clear
):
    """Lowering a limit that is above the parent's is not an increase.

    The child was set above the parent's limit by an admin. A coordinator may
    lower it without going all the way to the parent's value, or clear it, but
    not raise it.
    """
    admin_set(acct, f"{field}={parent}")
    admin_set(child, f"{field}={over}")
    over_shown = show(child, field)

    result = coord_set(child, f"{field}={lower}", accts_and_coordinator)
    assert_changed(result, child, field, over_shown)
    lower_shown = show(child, field)

    result = coord_set(child, f"{field}={higher}", accts_and_coordinator)
    assert_refused(result, child, field, lower_shown)

    result = coord_set(child, f"{field}={clear}", accts_and_coordinator)
    assert_changed(result, child, field, lower_shown)


@pytest.mark.parametrize(
    "field,outer,mid,refused,ok,above_realm",
    [
        # (limit, limit on acct, or on the account above it if above_realm,
        # limit on child or None if unset, values above a limit, a value
        # within every limit, whether the outer limit is above acct)
        pytest.param(
            "GrpJobs", "10", "5", ("8", "20"), "4", False, id="GrpJobs-mid-lower"
        ),
        pytest.param(
            "GrpTRES",
            "cpu=10",
            "cpu=5",
            ("cpu=8", "cpu=20"),
            "cpu=4",
            False,
            id="GrpTRES-mid-lower",
        ),
        pytest.param("GrpJobs", "5", "10", ("8",), "4", False, id="GrpJobs-top-lower"),
        pytest.param(
            "GrpTRES",
            "cpu=5",
            "cpu=10",
            ("cpu=8",),
            "cpu=4",
            False,
            id="GrpTRES-top-lower",
        ),
        pytest.param(
            "GrpJobs", "10", None, ("20",), "4", False, id="GrpJobs-mid-unset"
        ),
        pytest.param(
            "GrpTRES",
            "cpu=10",
            None,
            ("cpu=20",),
            "cpu=4",
            False,
            id="GrpTRES-mid-unset",
        ),
        # Only an account above the one the coordinator controls has a limit.
        pytest.param(
            "GrpJobs", "10", None, ("20",), "4", True, id="GrpJobs-above-realm"
        ),
        pytest.param(
            "GrpTRES",
            "cpu=10",
            None,
            ("cpu=20",),
            "cpu=4",
            True,
            id="GrpTRES-above-realm",
        ),
    ],
)
def test_grp_limit_checked_against_every_ancestor(
    request,
    accts_and_coordinator,
    grandchild_acct,
    field,
    outer,
    mid,
    refused,
    ok,
    above_realm,
):
    """A Grp limit is bounded by the most restrictive ancestor.

    slurmctld enforces every ancestor's Grp limit, whichever of them is the
    strictest, and an ancestor that sets none does not stop the check. That
    includes an ancestor above the account the user coordinates.
    """
    if above_realm:
        admin_set(request.getfixturevalue("top_acct"), f"{field}={outer}")
    else:
        admin_set(acct, f"{field}={outer}")
    if mid:
        admin_set(child, f"{field}={mid}")
    before = show(grandchild_acct, field)

    for value in refused:
        result = coord_set(grandchild_acct, f"{field}={value}", accts_and_coordinator)
        assert_refused(result, grandchild_acct, field, before)

    result = coord_set(grandchild_acct, f"{field}={ok}", accts_and_coordinator)
    assert_changed(result, grandchild_acct, field, before)


@pytest.mark.parametrize(
    "child_limit,ok,refused",
    [
        # (MaxJobs on child or None if unset, value within it, value above it)
        pytest.param(None, "5", "20", id="child-unset"),
        pytest.param("20", "15", "25", id="child-above-top"),
    ],
)
def test_max_limit_bounded_by_parent_value(
    accts_and_coordinator, grandchild_acct, child_limit, ok, refused
):
    """A Max limit is bounded by the parent's value, not by every ancestor.

    The parent's value is its own, or the one it holds from the top account
    when it sets none. slurmctld enforces that value and never looks at the
    higher one, so a coordinator can go up to it.
    """
    admin_set(acct, "MaxJobs=10")
    if child_limit:
        admin_set(child, f"MaxJobs={child_limit}")
    before = show(grandchild_acct, "MaxJobs")

    result = coord_set(grandchild_acct, f"MaxJobs={ok}", accts_and_coordinator)
    assert_changed(result, grandchild_acct, "MaxJobs", before)
    before = show(grandchild_acct, "MaxJobs")

    result = coord_set(grandchild_acct, f"MaxJobs={refused}", accts_and_coordinator)
    assert_refused(result, grandchild_acct, "MaxJobs", before)


@pytest.mark.parametrize(
    "field,old_parent,own,new_parent,refused,ok",
    [
        # (limit, old parent, limit of the account or None if unset, new
        # parent, value to refuse, value allowed)
        pytest.param("MaxJobs", "100", None, "10", "150", "5", id="MaxJobs-tighter"),
        pytest.param("GrpJobs", "100", None, "10", "150", "5", id="GrpJobs-tighter"),
        # Above the old parent's limit but within the new one's, which only
        # holds if the new parent is the one compared.
        pytest.param("MaxJobs", "10", None, "100", "150", "50", id="MaxJobs-looser"),
        pytest.param("GrpJobs", "10", None, "100", "150", "50", id="GrpJobs-looser"),
        # Lowering a limit of its own is allowed, even above the new parent's.
        pytest.param("MaxJobs", "200", "100", "10", "150", "50", id="MaxJobs-own"),
        pytest.param("GrpJobs", "200", "100", "10", "150", "50", id="GrpJobs-own"),
    ],
)
def test_move_checked_against_new_parent(
    accts_and_coordinator,
    grandchild_acct,
    sibling_acct,
    field,
    old_parent,
    own,
    new_parent,
    refused,
    ok,
):
    """A limit set while moving an account is checked against the new parent.

    What the account has now is the baseline for a lowering, so raising it is
    refused, but lowering a limit of its own is not an increase even if it
    stays above the new parent's.
    """
    admin_set(child, f"{field}={old_parent}")
    if own:
        admin_set(grandchild_acct, f"{field}={own}")
    admin_set(sibling_acct, f"{field}={new_parent}")
    before = show(grandchild_acct, field)

    result = coord_set(
        grandchild_acct,
        f"parent={sibling_acct} {field}={refused}",
        accts_and_coordinator,
    )
    assert_refused(result, grandchild_acct, field, before)
    assert (
        show(grandchild_acct, "ParentName") == child
    ), "The account was moved even though the update was refused"

    result = coord_set(
        grandchild_acct, f"parent={sibling_acct} {field}={ok}", accts_and_coordinator
    )
    assert result["exit_code"] == 0, f"Move within the limit refused: {result}"
    assert (
        show(grandchild_acct, "ParentName") == sibling_acct
    ), "The account was not moved to the new parent"
    assert show(grandchild_acct, field) == ok, f"{field} was not set to {ok}"


@pytest.mark.parametrize(
    "field,top,mid,refused,ok",
    params(
        [
            # (limit, top account, user's account, values above, in-range)
            ("MaxJobs", "50", "10", ("20", "60"), "5"),
            # 8 is within the user's account but above acct, further up.
            ("GrpJobs", "5", "10", ("8", "11", "20"), "4"),
        ]
    ),
)
def test_user_association_checked(
    accts_and_coordinator, user_assoc, field, top, mid, refused, ok
):
    """A coordinator changing a user association is bounded the same way."""
    admin_set(acct, f"{field}={top}")
    admin_set(child, f"{field}={mid}")
    before = show(child, field, user_assoc)

    def modify(value):
        return atf.run_command(
            f"sacctmgr -i modify user {user_assoc} where account={child} "
            f"set {field}={value}",
            user=accts_and_coordinator,
        )

    for value in refused:
        assert_refused(modify(value), child, field, before, user_assoc)

    assert_changed(modify(ok), child, field, before, user_assoc)
    assert show(child, field, user_assoc) == ok, f"{field} was not set to {ok}"


def test_zero_parent_priority_does_not_bound(accts_and_coordinator):
    """A parent Priority of 0 is no limit, so it does not bound the child."""
    admin_set(acct, "Priority=0")
    admin_set(child, "Priority=10")
    assert show(acct, "Priority") == "0", "The parent does not hold Priority=0"
    before = show(child, "Priority")

    result = coord_set(child, "Priority=1000", accts_and_coordinator)

    assert_changed(result, child, "Priority", before)


@pytest.mark.parametrize(
    "own_field,own,parent,set_field,set_value",
    [
        # (limit the account has, its value, the new parent's value, limit
        # the update sets, its value)
        pytest.param(
            "GrpTRES", "mem=1000", "mem=500", "GrpTRES", "cpu=4", id="GrpTRES"
        ),
        pytest.param(
            "MaxTRES", "mem=1000", "mem=500", "MaxTRES", "cpu=4", id="MaxTRES"
        ),
        pytest.param("MaxJobs", "100", "10", "GrpJobs", "5", id="MaxJobs"),
    ],
)
def test_move_untouched_limit_not_compared(
    accts_and_coordinator,
    grandchild_acct,
    sibling_acct,
    own_field,
    own,
    parent,
    set_field,
    set_value,
):
    """A limit, or TRES, the update does not set is not checked when moving.

    The account has its own limit above the new parent's. Moving it while
    setting something else must not be refused because of it, and it stays.
    """
    admin_set(grandchild_acct, f"{own_field}={own}")
    admin_set(sibling_acct, f"{own_field}={parent}")

    result = coord_set(
        grandchild_acct,
        f"parent={sibling_acct} {set_field}={set_value}",
        accts_and_coordinator,
    )

    assert result["exit_code"] == 0, f"Untouched limit refused: {result['stderr']}"
    assert (
        show(grandchild_acct, "ParentName") == sibling_acct
    ), "The account was not moved to the new parent"
    assert set_value in show(grandchild_acct, set_field), f"{set_field} was not set"
    assert own in show(grandchild_acct, own_field), f"{own_field} changed"
