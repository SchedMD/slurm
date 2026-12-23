############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test the hres field of the slurmrestd node endpoints.

POST /slurm/<data_parser>/node/{node_name} with hres replaces the HRES layers
of the node like scontrol update nodename HRES=: an empty array removes the
node from every layer.
GET /slurm/<data_parser>/node/{node_name} lists the layers in hres, without
the parents of a MODE_3 leaf, and hres is an empty array when the node is in
no layer.
"""

import pytest
import requests

import atf

node = "node1"

resources_yaml = """
- resource: power
  mode: MODE_3
  layers:
    - layer_name: "root"
      count: 100000
    - layer_name: "leaf1"
      parent_name: "root"
      nodes:
        - "node1"
      count: 1000
    - layer_name: "leaf2"
      parent_name: "root"
      nodes:
        - "node2"
      count: 1000
"""

pytestmark = pytest.mark.min_data_parser(
    46,
    reason="Issue #51190, #51415: the hres field of the node endpoints was added in v0.0.46",
)

# The data_parser versions to test, all loaded by the same slurmrestd
data_parsers = atf.get_supported_data_parsers()


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt")
    atf.require_nodes(2)
    atf.require_config_file("resources.yaml", resources_yaml)
    atf.require_slurmrestd("slurmctld", data_parsers)
    atf.require_slurm_running()


@pytest.fixture
def headers(setup):
    """Authenticate as SlurmUser, which may update nodes.

    Get a new token for each test, as testing all the data_parsers may take
    longer than its lifespan.
    """
    slurm_user = atf.properties["slurm-user"]
    token = atf.get_jwt_token(
        token_user=slurm_user,
        lifespan=600,
        user=slurm_user,
        fatal=True,
    )
    return {"X-SLURM-USER-NAME": slurm_user, "X-SLURM-USER-TOKEN": token}


@pytest.fixture(autouse=True)
def reset_node(data_parser, headers):
    """Start every test with the node in the layers of resources.yaml"""
    yield
    resp = post_hres(
        data_parser, headers, [{"hres_name": "power", "layer_name": "leaf1"}]
    )
    if resp.status_code != 200:
        pytest.fail(f"Resetting the HRES of {node} failed: {resp.text}")


def node_url(data_parser):
    return (
        f"{atf.properties['slurmrestd_url'].rstrip('/')}"
        f"/slurm/{data_parser.name}/node/{node}"
    )


def post_hres(data_parser, headers, value):
    return requests.post(node_url(data_parser), headers=headers, json={"hres": value})


def get_hres(data_parser, headers):
    url = node_url(data_parser)
    resp = requests.get(url, headers=headers)
    assert resp.status_code == 200, f"GET {url} should succeed: {resp.text}"
    return resp.json()["nodes"][0]["hres"]


def get_shown_hres_layers(data_parser, headers):
    """Return the (resource, layer) pairs in hres of GET node."""
    return {
        (lay["hres_name"], lay["layer_name"]) for lay in get_hres(data_parser, headers)
    }


def test_get(data_parser, headers):
    """GET node lists the leaf of a node, without its parent"""

    assert get_shown_hres_layers(data_parser, headers) == {
        ("power", "leaf1")
    }, f"GET node should list leaf1 for {node}"


def test_post_replace(data_parser, headers):
    """POST node with hres replaces the layers"""

    resp = post_hres(
        data_parser, headers, [{"hres_name": "power", "layer_name": "leaf2"}]
    )
    assert resp.status_code == 200, f"POST hres should succeed: {resp.text}"
    assert atf.get_node_hres_layers(node) == {
        ("power", "root"),
        ("power", "leaf2"),
    }, f"{node} should be moved to leaf2"
    assert get_shown_hres_layers(data_parser, headers) == {
        ("power", "leaf2")
    }, f"GET node should list leaf2 for {node}"


def test_post_no_layers(data_parser, headers):
    """POST node with an empty array removes the node from every layer"""

    resp = post_hres(data_parser, headers, [])
    assert resp.status_code == 200, f"POST hres [] should succeed: {resp.text}"
    assert atf.get_node_hres_layers(node) == set(), f"{node} should be in no layer"
    assert (
        get_hres(data_parser, headers) == []
    ), f"GET node should have an empty hres for {node}"


@pytest.mark.parametrize(
    "layers",
    [[{"hres_name": "power", "layer_name": "leaf2"}], []],
    ids=["leaf2", "no_layers"],
)
def test_post_get_value(data_parser, headers, layers):
    """POST node with the hres of GET node keeps the layers of the node"""

    resp = post_hres(data_parser, headers, layers)
    assert resp.status_code == 200, f"POST hres should succeed: {resp.text}"
    expected = atf.get_node_hres_layers(node)

    resp = post_hres(data_parser, headers, get_hres(data_parser, headers))
    assert resp.status_code == 200, f"POST hres of GET should succeed: {resp.text}"
    assert (
        atf.get_node_hres_layers(node) == expected
    ), f"{node} should keep its layers when the hres of GET node is posted"


@pytest.mark.parametrize(
    "value",
    [
        [{"hres_name": "power", "layer_name": "root"}],
        '[{"hres_name":"power","layer_name":"leaf2"}]',
    ],
    ids=["parent_layer", "json_string"],
)
def test_post_invalid(data_parser, headers, value):
    """POST node with an invalid hres is rejected and changes nothing"""

    resp = post_hres(data_parser, headers, value)
    assert resp.status_code != 200, f"POST hres {value!r} should be rejected"
    assert atf.get_node_hres_layers(node) == {
        ("power", "root"),
        ("power", "leaf1"),
    }, f"{node} should keep the layers of resources.yaml"
