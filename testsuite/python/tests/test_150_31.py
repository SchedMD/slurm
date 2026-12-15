############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test slurmd survives a forwarded request whose handler sends no reply.

A slurmd forwards a request to the nodes listed in its header and adds their
answers to its own. When the handler returns without a reply while the
forward is still in progress, the slurmd must wait for the forward threads
before freeing the request, or their answers land in freed memory.

The Slurm clients never send such a request, so this test sends it with a
small libslurm client.
"""

import os

import pytest

import atf


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_version(
        (27, 5),
        component="sbin/slurmd",
        reason="slurmd waits for forwards before freeing a request since 27.05",
    )
    atf.require_version(
        (26, 5),
        component="config.h",
        reason="Issue 50737: The client needs conn_t, which libslurm has since 26.05",
    )
    atf.require_auto_config()
    atf.require_nodes(2)
    atf.require_slurm_running()


@pytest.fixture(scope="module")
def send():
    """Build the client that sends a request with a forward list."""

    source = os.path.splitext(__file__)[0] + ".c"
    client = str(atf.module_tmp_path / "test_150_31")
    atf.compile_against_libslurm(source, client, full=True, fatal=True)

    def _send(mode, node_name, forward_nodes=()):
        return atf.run_command_output(
            f"{client} {mode} {node_name} {','.join(forward_nodes)}", fatal=True
        )

    return _send


@pytest.fixture(scope="module")
def nodes():
    """The node that gets the requests, and one for it to forward to."""

    return list(atf.get_nodes(quiet=True))[:2]


def assert_forwards(send, nodes):
    """Ping the first node through to the second one."""

    output = send("ping", nodes[0], nodes[1:])
    assert "REPLY RC=" in output, f"The slurmd of {nodes[0]} should answer a ping"
    assert (
        f"FORWARDED NODE={nodes[1]} " in output
    ), f"The slurmd of {nodes[0]} should forward a ping to {nodes[1]}"


def test_forward_without_reply(send, nodes):
    """The slurmd survives a forward that outlives a handler with no reply

    The handler returns at once and the forward ends later, with nothing the
    test can wait on, so the request is sent a few times. A slurmd built
    without assertions may survive the freed memory it then uses.
    """

    for _ in range(5):
        send("notify", nodes[0], nodes[1:])
    assert_forwards(send, nodes)
