############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test the OpenAPI specs of all supported data_parser versions."""

import copy
import json
import os

import jsonpatch
import pytest

import atf

pytestmark = pytest.mark.slow

# The data_parser versions to test, all loaded by the same slurmrestd
data_parsers = atf.get_supported_data_parsers()


@pytest.fixture(scope="module", autouse=True)
def setup():
    openapi_plugins = "slurmctld,slurmdbd"
    if atf.get_version("sbin/slurmrestd") >= (25, 11):
        # openapi/util was added in 25.11
        openapi_plugins += ",util"
    atf.require_slurmrestd(openapi_plugins, data_parsers)

    # The slurmdbd plugin needs accounting
    atf.require_accounting()
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt")
    atf.require_config_parameter_includes("AuthAltTypes", "auth/jwt", source="slurmdbd")
    atf.require_slurm_running()

    # To change a saved OpenAPI spec after .0, if we really want to, save the
    # "openapi/v3" response of a slurmrestd that loads only its data_parser in
    # the testsuite_data_dir, as the saved specs are generated with only one.


def test_loaded_versions():
    # Each release adds the next data_parser and keeps the last 4
    release = atf.get_version("sbin/slurmrestd")[:2]
    newest = 40
    while _release_of(newest + 1) <= release:
        newest += 1
    expected = [f"v0.0.{n}" for n in range(newest - 3, newest + 1)]
    assert (
        data_parsers == expected
    ), f"slurmrestd {release} should support {expected}, not {data_parsers}"

    r = atf.request_slurmrestd("openapi/v3")
    assert r.status_code == 200, f"Unable to get the OpenAPI spec: {r.text}"

    paths = r.json()["paths"].keys()

    # verify the supported plugins are loaded
    for data_parser in expected:
        assert f"/slurm/{data_parser}/jobs/" in paths, f"{data_parser} isn't loaded"
        assert f"/slurmdb/{data_parser}/jobs/" in paths, f"{data_parser} isn't loaded"

    # verify older plugins are not loaded
    oldest = int(expected[0].split(".")[-1])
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


def _generated_by(spec):
    """Returns the Slurm release that generated a saved spec."""
    version = spec["info"]["x-slurm"]["version"]
    return (int(version["major"]), int(version["minor"]))


def _patch_spec(spec, number):
    """Patch a saved spec with the changes done between the release that
    generated it and the tested one."""
    version = atf.get_version("sbin/slurmrestd")
    generated_by = _generated_by(spec)
    schemas = f"/components/schemas/v0.0.{number}_"
    ops = []

    if number <= 44 and generated_by == (25, 11):
        # Ticket 24050: We finally decided to revert deprecating job_submit_req
        # script field, after the 25.11 release candidates that generated
        # these specs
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

    if number == 46:
        # NODE.parameters was added to v0.0.46 in 26.11.1, the first release
        # whose v0.0.46 spec is tested. The description is needed, as the
        # comparison only sets descriptions to None.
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
    # one supported. Some specs were generated by a release where their
    # data_parser was already deprecated, e.g. v0.0.41 by 25.11.
    deprecated_in = _release_of(number + 3)
    if generated_by >= deprecated_in and version < deprecated_in:
        patch = atf.get_deprecated_openapi_spec_patch(spec, undeprecate=True)
        patch.apply(spec, in_place=True)
    elif generated_by < deprecated_in and version >= deprecated_in:
        patch = atf.get_deprecated_openapi_spec_patch(spec)
        patch.apply(spec, in_place=True)


def test_specification(data_parser):
    if atf.get_version("sbin/slurmrestd") <= _release_of(data_parser.number) + (0,):
        pytest.skip("Specs may change until .0 is released")

    spec_file = f"{atf.properties['testsuite_data_dir']}/openapi_specs/openapi_spec_v{data_parser.number}.json"
    assert os.path.exists(
        spec_file
    ), f"Save the OpenAPI spec of {data_parser.name} as {spec_file}, see setup()"
    with open(spec_file) as f:
        saved_spec = json.load(f)

    _patch_spec(saved_spec, data_parser.number)

    r = atf.request_slurmrestd("openapi/v3")
    assert r.status_code == 200, f"Unable to get the OpenAPI spec: {r.text}"

    plugins = {path.split("/")[1] for path in saved_spec["paths"]}
    atf.assert_openapi_spec_eq(
        saved_spec, _spec_subset(r.json(), data_parser.name, plugins)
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
