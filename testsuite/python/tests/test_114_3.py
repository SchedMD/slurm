############################################################################
# Copyright (C) SchedMD LLC.
############################################################################
# import re
import json

import pytest
import yaml

import atf


# Setup
@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_slurm_running()


@pytest.mark.parametrize("output_format", ["json", "yaml"])
@pytest.mark.parametrize("options", ["", "--long", "--long --noheader"])
def test_structured_output(output_format, options):
    """Verify formatting options do not add headers to structured output."""

    expected_command = ["squeue", f"--{output_format}", *options.split()]

    output = atf.run_command_output(" ".join(expected_command), fatal=True)
    if output_format == "json":
        data = json.loads(output)
    else:
        data = yaml.safe_load(output)
    assert isinstance(data, dict)
    assert isinstance(data["jobs"], list)
    if atf.get_version("bin/squeue") >= (26, 5):
        assert data["meta"]["command"] == expected_command
