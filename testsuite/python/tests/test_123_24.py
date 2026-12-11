############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""A reservation of part of a node is rejected without select/cons_tres.

A reservation created with a GRES in its TRES holds that GRES and a core of
the node, not the whole node, the same as one created with CoreCnt holds only
cores. Only select/cons_tres can pick such resources, so with any other select
plugin the request has to be rejected. slurmctld rejected CoreCnt but took the
GRES request, and crashed on it.

A request for whole nodes must still be accepted, also when a license in it
has "gres" or "cpu" in its name.
"""

import pytest

import atf

GPUS_PER_NODE = 2
LICENSES = ("progress", "cpulic")
RES_NAME = "res1"

GRES_ERROR = "GRES only supported with cons_tres"
CORES_ERROR = "CoreCnt only supported with cons_tres"

requires_gres_rejected = pytest.mark.skipif(
    atf.get_version("sbin/slurmctld") < (26, 11, 1),
    reason="MR 5191: Before 26.11.1 slurmctld crashed on a reservation of GRES "
    "with select/linear",
)
requires_tres_type_found = pytest.mark.skipif(
    atf.get_version("sbin/slurmctld") < (26, 11, 1),
    reason="MR 5191: Before 26.11.1 a TRES type was found inside the name of "
    "another TRES, and not found in upper case",
)


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_accounting()
    atf.require_config_parameter("SelectType", "select/linear")
    # Set rather than include: the CR_* of a select/cons_tres config is not
    # valid with select/linear.
    atf.require_config_parameter("SelectTypeParameters", "CR_Memory")
    for tty in range(GPUS_PER_NODE):
        atf.require_tty(tty)
    atf.require_config_parameter(
        "Name",
        {"gpu": {"File": f"/dev/tty[0-{GPUS_PER_NODE - 1}]"}},
        source="gres",
    )
    atf.require_config_parameter_includes("GresTypes", "gpu")
    atf.require_config_parameter("Licenses", ",".join(f"{lic}:2" for lic in LICENSES))
    # A reservation can only hold a GRES or a license that is a TRES
    for tres in ["gres/gpu"] + [f"license/{lic}" for lic in LICENSES]:
        atf.require_config_parameter_includes("AccountingStorageTRES", tres)
    node = atf.require_nodes(1, [("Gres", f"gpu:{GPUS_PER_NODE}")])[0]
    atf.require_slurm_running()
    return node


@pytest.fixture(autouse=True)
def cleanup_resv():
    yield
    atf.run_command(
        f"scontrol delete reservationname={RES_NAME}",
        user=atf.properties["slurm-user"],
        quiet=True,
    )


def create_resv(request, **run_command_kwargs):
    return atf.run_command(
        f"scontrol create reservationname={RES_NAME} "
        f"user={atf.properties['test-user']} start=now duration=5 {request}",
        user=atf.properties["slurm-user"],
        **run_command_kwargs,
    )


@pytest.mark.parametrize(
    "request_fmt, error",
    [
        pytest.param(
            "tres=gres/gpu=1", GRES_ERROR, marks=requires_gres_rejected, id="gres"
        ),
        pytest.param(
            "nodes={node} tres=gres/gpu=1",
            GRES_ERROR,
            marks=requires_gres_rejected,
            id="gres_on_node",
        ),
        pytest.param(
            "nodecnt=1 trespernode=gres/gpu=1",
            GRES_ERROR,
            marks=requires_gres_rejected,
            id="gres_per_node",
        ),
        pytest.param(
            "nodes={node} tres=GRES/gpu=1",
            GRES_ERROR,
            marks=requires_gres_rejected,
            id="gres_in_upper_case",
        ),
        pytest.param("corecnt=1", CORES_ERROR, id="corecnt"),
        pytest.param("nodes={node} tres=cpu=1", CORES_ERROR, id="cpu_on_node"),
        pytest.param(
            "nodes={node} tres=CPU=1",
            CORES_ERROR,
            marks=requires_tres_type_found,
            id="cpu_in_upper_case",
        ),
    ],
)
def test_partial_node_resv_rejected(setup, request_fmt, error):
    """A request for GRES or cores must be rejected, not crash slurmctld."""

    result = create_resv(request_fmt.format(node=setup), xfail=True)

    assert (
        result["exit_code"] != 0
    ), "A reservation of part of a node should be rejected with select/linear"
    assert (
        error in result["stderr"]
    ), f"The error should say that select/cons_tres is needed: {result['stderr']}"
    assert (
        atf.is_slurmctld_running()
    ), "slurmctld should still be running after it rejects the reservation"
    assert RES_NAME not in atf.get_reservations(
        fatal=True
    ), "The rejected request should not leave a reservation behind"


@pytest.mark.parametrize(
    "request_fmt, licenses",
    [
        pytest.param("tres=node=1", None, id="node"),
        pytest.param(
            "nodes={node} tres=license/progress=1",
            "progress:1",
            marks=requires_tres_type_found,
            id="license_with_gres_in_name",
        ),
        pytest.param(
            "nodes={node} tres=license/cpulic=1",
            "cpulic:1",
            marks=requires_tres_type_found,
            id="license_with_cpu_in_name",
        ),
    ],
)
def test_whole_node_resv_created(setup, request_fmt, licenses):
    """A request that asks for no GRES and no cores is still valid."""

    create_resv(request_fmt.format(node=setup), fatal=True)

    resv = atf.get_reservations(fatal=True)[RES_NAME]
    assert resv["NodeCnt"] == 1, "The reservation should hold the one node requested"
    assert (
        resv["Licenses"] == licenses
    ), f"The reservation should hold the licenses requested, and has: {resv['Licenses']}"
