############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""A TRES type is found in the TRES of a reservation only where it is one.

The TRES of a reservation are given as a list of TRES, from which slurmctld
takes the nodes, the cores, the GRES, the licenses and the burst buffer to
hold. It looked for each type anywhere in the list, so a license with a type
in its name was also read as a TRES of that type: a license named "nodelock"
as a count of nodes, one named "bbtool" as a burst buffer.

It also looked for the type in lower case only. A TRES with its type in upper
case was accepted, and then left out of the reservation.
"""

import pytest

import atf

PLAIN_LICENSE = "plain"
# The licenses to reserve, by the TRES type that is in their name
LICENSES = {
    "gres": "progress",
    "node": "nodelock",
    "cpu": "cpulic",
    "bb": "bbtool",
}
RES_NAME = "res1"


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_version(
        (26, 11, 1),
        "sbin/slurmctld",
        reason="MR 5191: Before 26.11.1 a TRES type was found inside the name "
        "of another TRES, and not found in upper case",
    )
    atf.require_accounting()
    licenses = [PLAIN_LICENSE, *LICENSES.values()]
    atf.require_config_parameter("Licenses", ",".join(f"{lic}:2" for lic in licenses))
    # A reservation can only hold a license that is a TRES
    for lic in licenses:
        atf.require_config_parameter_includes("AccountingStorageTRES", f"license/{lic}")
    atf.require_slurm_running()


@pytest.fixture(autouse=True)
def cleanup_resv():
    yield
    delete_resv()


def delete_resv():
    atf.run_command(
        f"scontrol delete reservationname={RES_NAME}",
        user=atf.properties["slurm-user"],
        quiet=True,
    )


def create_resv(request):
    """Creates a reservation, and returns what it holds."""

    atf.run_command(
        f"scontrol create reservationname={RES_NAME} "
        f"user={atf.properties['test-user']} start=now duration=5 {request}",
        user=atf.properties["slurm-user"],
        fatal=True,
    )
    resv = atf.get_reservations(fatal=True)[RES_NAME]

    return {
        field: resv[field]
        for field in ("NodeCnt", "CoreCnt", "TRES", "Licenses", "BurstBuffer")
    }


@pytest.fixture(scope="module", params=["nodes", "nodecnt"])
def nodes(request):
    if request.param == "nodes":
        return f"nodes={next(iter(atf.get_nodes(fatal=True)))}"
    return "nodecnt=1"


@pytest.fixture(scope="module")
def plain_resv(nodes):
    """What a reservation holds with a license that has no type in its name."""

    resv = create_resv(f"{nodes} tres=license/{PLAIN_LICENSE}=1")
    delete_resv()

    # The other reservations are compared with this one, so it has to hold
    # what was asked for.
    assert resv["NodeCnt"] == 1, "The reservation should hold one node"
    assert (
        resv["Licenses"] == f"{PLAIN_LICENSE}:1"
    ), f"The reservation should hold the license, and has: {resv['Licenses']}"
    assert (
        resv["BurstBuffer"] is None
    ), f"The reservation should hold no burst buffer, and has: {resv['BurstBuffer']}"

    return resv


@pytest.mark.parametrize("license_name", LICENSES.values(), ids=LICENSES.keys())
def test_tres_type_in_license_name(nodes, plain_resv, license_name):
    """The reservation must hold the nodes and the license, and nothing else."""

    resv = create_resv(f"{nodes} tres=license/{license_name}=1")

    expected = {
        field: (
            value.replace(PLAIN_LICENSE, license_name)
            if isinstance(value, str)
            else value
        )
        for field, value in plain_resv.items()
    }
    assert resv == expected, (
        f"A reservation with license {license_name} should hold the same as one "
        f"with license {PLAIN_LICENSE}"
    )


def test_license_type_in_upper_case(nodes, plain_resv):
    """A license must be held whatever the case its TRES type is given in."""

    resv = create_resv(f"{nodes} tres=LICENSE/{PLAIN_LICENSE}=1")

    assert (
        resv == plain_resv
    ), "A reservation with TRES=LICENSE/... should hold the same as with license/..."


def test_node_type_in_upper_case():
    """A count of nodes must be taken whatever the case of its TRES type."""

    lower_case_resv = create_resv("tres=node=1")
    delete_resv()
    assert lower_case_resv["NodeCnt"] == 1, "The reservation should hold one node"

    resv = create_resv("tres=NODE=1")

    assert (
        resv == lower_case_resv
    ), "A reservation with TRES=NODE=1 should hold the same as with node=1"
