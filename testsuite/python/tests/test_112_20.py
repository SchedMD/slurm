############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test slurmrestd ping, diag, licenses and util requests."""

import pytest

import atf

pytestmark = pytest.mark.slow

req_node_count = 10

# The data_parser versions to test, all loaded by the same slurmrestd
data_parsers = atf.get_supported_data_parsers()


@pytest.fixture(scope="module", autouse=True)
def setup():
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


@pytest.fixture(scope="function")
def slurm(data_parser):
    yield data_parser.slurm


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
