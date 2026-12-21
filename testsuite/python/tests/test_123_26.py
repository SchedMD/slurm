############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test jobs that can never run or need nodes other reservations took.

A job that did not request a reservation and can never run is rejected at
submission, or held once released from a hold, even when a reservation
overlaps its partition. A job in a reservation that needs nodes another
reservation took is queued and waits for them, as a job not in a
reservation waits for reserved nodes. A job asking for several
reservations tries the next one when the first lacks a node it needs.
"""

import pytest

import atf

RESV = "test_123_26_resv"
NEXT_RESV = "test_123_26_next"
OTHER_RESV = "test_123_26_other"

test_user = atf.properties["test-user"]
slurm_user = atf.properties["slurm-user"]


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_version(
        (27, 5),
        "sbin/slurmctld",
        reason="Ticket 25850: jobs needing nodes reservations took fixed in 27.05",
    )
    atf.require_config_parameter("SelectType", "select/cons_tres")
    atf.require_config_parameter("SelectTypeParameters", "CR_Core_Memory")
    atf.require_nodes(4, [("CPUs", 2), ("RealMemory", 512)])
    atf.require_slurm_running()


@pytest.fixture(scope="module")
def nodes():
    """Four nodes of the default partition."""
    return atf.run_job_nodes("-N4 true", fatal=True)


@pytest.fixture(autouse=True)
def cleanup():
    yield
    # A reservation cannot be deleted while it still has running jobs
    atf.cancel_all_jobs(fatal=True)
    for name in (RESV, NEXT_RESV, OTHER_RESV):
        atf.run_command(
            f"scontrol delete reservationname={name}", user=slurm_user, quiet=True
        )


def create_resv(name, nodelist, user, flags=None):
    flags_arg = f" flags={flags}" if flags else ""
    atf.run_command(
        f"scontrol create reservation reservationname={name} starttime=now "
        f"duration=infinite nodes={nodelist} users={user}{flags_arg}",
        user=slurm_user,
        fatal=True,
    )


def submit(sbatch_args, held):
    """Submit a job, held and released if held, so submission does not test it."""
    hold_arg = "--hold " if held else ""
    job_id = atf.submit_job_sbatch(
        f"{hold_arg}{sbatch_args} --wrap='sleep infinity'", fatal=True
    )
    if held:
        atf.run_command(f"scontrol release {job_id}", fatal=True)
    return job_id


def delete_other_resv_and_wait_running(job_id):
    atf.run_command(
        f"scontrol delete reservationname={OTHER_RESV}", user=slurm_user, fatal=True
    )
    assert atf.wait_for_job_state(
        job_id, "RUNNING"
    ), f"Job {job_id} should run once {OTHER_RESV} is gone"


def wait_for_reason(job_id):
    """The pending reason of a job once the scheduler has given it one."""
    for _ in atf.timer(fatal=True):
        reason = atf.get_job_parameter(job_id, "Reason", quiet=True)
        if reason not in (None, "None"):
            return reason


def reserved_node_reason(node):
    """The reason of a job not in a reservation that waits for node."""
    job_id = submit(f"-N1 -w {node}", held=False)
    reason = wait_for_reason(job_id)
    assert reason.startswith(
        "ReqNodeNotAvail"
    ), f"Job {job_id} should wait for {node}, which is reserved"
    return reason


@pytest.fixture(params=["taken", "drained"])
def unavailable_node(request, nodes):
    """nodes[1], taken by another reservation or drained."""
    if request.param == "taken":
        create_resv(OTHER_RESV, nodes[1], slurm_user, flags="OVERLAP")
        yield nodes[1]
        return
    atf.run_command(
        f"scontrol update nodename={nodes[1]} state=drain reason=test_123_26",
        user=slurm_user,
        fatal=True,
    )
    yield nodes[1]
    atf.run_command(
        f"scontrol update nodename={nodes[1]} state=resume",
        user=slurm_user,
        quiet=True,
    )


def never_runnable_args():
    """Job arguments asking for more memory than any node with 2 CPUs has."""
    mem = max(
        node["real_memory"]
        for node in atf.get_nodes(quiet=True, fatal=True).values()
        if node["cpus"] >= 2
    )
    return f"-N1 -c2 --mem-per-cpu={mem}"


def test_never_runnable_job_is_rejected(nodes):
    """A job that can never run is rejected, even when a reservation overlaps its partition."""
    create_resv(OTHER_RESV, nodes[0], slurm_user)

    result = atf.run_command(
        f"sbatch {never_runnable_args()} --wrap='sleep infinity'", xfail=True
    )

    assert (
        result["exit_code"] != 0
    ), f"The job should be rejected, not wait for {OTHER_RESV}"
    assert (
        "Requested node configuration is not available" in result["stderr"]
    ), "sbatch should say the job can never run"


def test_never_runnable_job_is_held(nodes):
    """A job that can never run is held, even when a reservation overlaps its partition."""
    create_resv(OTHER_RESV, nodes[0], slurm_user)

    job_id = submit(never_runnable_args(), held=True)

    assert atf.wait_for_job_state(
        job_id, "PENDING", desired_reason="BadConstraints"
    ), f"Job {job_id} should be held as BadConstraints, not wait for {OTHER_RESV}"
    assert (
        atf.get_job_parameter(job_id, "Priority", fatal=True) == 0
    ), f"Job {job_id} should be held"


@pytest.mark.parametrize(
    "resv_flags,other_flags",
    [(None, "OVERLAP"), (None, "MAINT"), ("OVERLAP", "MAINT")],
)
@pytest.mark.parametrize("held", [False, True], ids=["submitted", "released"])
def test_job_needing_taken_node_waits_for_it(nodes, held, resv_flags, other_flags):
    """A job in a reservation that needs the node another one took waits for it."""
    create_resv(RESV, f"{nodes[0]},{nodes[1]}", test_user, flags=resv_flags)
    create_resv(OTHER_RESV, nodes[1], slurm_user, flags=other_flags)
    reason = reserved_node_reason(nodes[1])

    job_id = submit(f"--reservation={RESV} -N2", held)

    assert atf.wait_for_job_state(
        job_id, "PENDING", desired_reason=reason
    ), f"Job {job_id} should wait for the node {OTHER_RESV} took"

    delete_other_resv_and_wait_running(job_id)


@pytest.mark.parametrize(
    "resv_flags,other_flags",
    [
        (None, "OVERLAP"),
        (None, "MAINT"),
        ("FLEX", "OVERLAP"),
        ("FLEX", "MAINT"),
        ("OVERLAP", "MAINT"),
    ],
)
def test_job_requiring_taken_node_waits_for_it(nodes, resv_flags, other_flags):
    """A job in a reservation that requires the node another one took waits for it."""
    create_resv(RESV, f"{nodes[0]},{nodes[1]}", test_user, flags=resv_flags)
    create_resv(OTHER_RESV, nodes[1], slurm_user, flags=other_flags)
    reason = reserved_node_reason(nodes[1])

    job_id = submit(f"--reservation={RESV} -N1 -w {nodes[1]}", held=False)

    assert atf.wait_for_job_state(
        job_id, "PENDING", desired_reason=reason
    ), f"Job {job_id} should wait for {nodes[1]}"

    delete_other_resv_and_wait_running(job_id)


def test_job_fitting_untaken_nodes_runs(nodes):
    """A job in a reservation that fits on the nodes no other one took runs."""
    create_resv(RESV, f"{nodes[0]},{nodes[1]}", test_user)
    create_resv(OTHER_RESV, nodes[0], slurm_user, flags="OVERLAP")

    job_id = submit(f"--reservation={RESV} -N1", held=False)

    assert atf.wait_for_job_state(job_id, "RUNNING"), f"Job {job_id} should run"
    assert (
        atf.get_job_parameter(job_id, "NodeList", fatal=True) == nodes[1]
    ), f"Job {job_id} should not run on {nodes[0]}, which {OTHER_RESV} took"


def test_job_needing_busy_untaken_node_waits_for_resources(nodes):
    """A job in a reservation that fits on a busy node no other one took waits for it."""
    create_resv(RESV, f"{nodes[0]},{nodes[1]}", test_user)
    create_resv(OTHER_RESV, nodes[1], slurm_user, flags="OVERLAP")
    busy_id = submit(f"--reservation={RESV} -w {nodes[0]} --exclusive", held=False)
    atf.wait_for_job_state(busy_id, "RUNNING", fatal=True)

    job_id = submit(f"--reservation={RESV} -N1", held=False)

    assert atf.wait_for_job_state(
        job_id, "PENDING", desired_reason="Resources"
    ), f"Job {job_id} should wait for {nodes[0]}, not for {OTHER_RESV}"


def test_immediate_job_runs_in_next_reservation(nodes, unavailable_node):
    """An immediate job runs in the next reservation when the first lacks a node."""
    create_resv(RESV, f"{nodes[0]},{nodes[1]}", test_user)
    create_resv(NEXT_RESV, f"{nodes[2]},{nodes[3]}", test_user)

    job_nodes = atf.run_job_nodes(f"-I --reservation={RESV},{NEXT_RESV} -N2 true")

    assert sorted(job_nodes) == sorted(
        nodes[2:4]
    ), f"The job should run in {NEXT_RESV}, not wait for {unavailable_node}"
