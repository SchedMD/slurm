############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test that scrontab -l comments out a cancelled entry with #DISABLED."""

import pytest

import atf

# 00:00 on January 1st fires at most once a year, so every job these tests
# submit stays PENDING for the whole run and never needs a working node.
schedule = "0 0 1 1 *"
disabled = "#DISABLED: "


# Setup
@pytest.fixture(scope="module", autouse=True)
def setup():
    # Set the list outright rather than appending to it: a variant that adds
    # explicit_scancel would make the plain scancel below fail.
    atf.require_config_parameter("ScronParameters", "enable")
    atf.require_slurm_running()


@pytest.fixture(autouse=True)
def clean_crontab():
    """Guarantees every test both starts and ends with no crontab.

    Removing the crontab also cancels the jobs it submitted.
    """
    atf.run_command("scrontab -r", quiet=True)
    yield
    atf.run_command("scrontab -r", quiet=True)


def get_cron_job_id(name):
    """Returns the id of the cron job named name, once slurmctld reports it."""
    for _ in atf.timer():
        job_ids = atf.run_command_output(
            f"squeue --me --noheader --format=%A --name={name}", quiet=True
        ).split()
        if len(job_ids) == 1:
            return int(job_ids[0])

    pytest.fail(f"Expected exactly one cron job named {name}, found {job_ids}")


@pytest.mark.parametrize(
    "trailing_newline",
    [
        pytest.param(True, id="trailing_newline"),
        pytest.param(
            False,
            id="no_trailing_newline",
            marks=pytest.mark.xfail(
                atf.get_version("bin/sbatch") < (26, 11, 2),
                reason="scrontab -l dropped the #DISABLED mark of the last entry of a crontab with no trailing newline before 26.11.2",
            ),
        ),
    ],
)
def test_cancelled_entry_disabled(trailing_newline):
    """Verify scancel of a cron job disables only the lines of its entry.

    The cancelled entry is the last one, so its command is the last line of
    the crontab, the line that is left without a newline.
    """

    kept = ["#SCRON --job-name=cron_kept", f"{schedule} sleep 1"]
    cancelled = ["#SCRON --job-name=cron_cancelled", f"{schedule} sleep 2"]
    crontab = "\n".join(kept + cancelled)
    if trailing_newline:
        crontab += "\n"

    assert (
        atf.run_command("scrontab -", input=crontab)["exit_code"] == 0
    ), "scrontab should accept a valid crontab"

    get_cron_job_id("cron_kept")
    atf.run_command(f"scancel {get_cron_job_id('cron_cancelled')}", fatal=True)

    listed = [
        line
        for line in atf.run_command_output("scrontab -l", fatal=True).splitlines()
        if line
    ]
    assert listed == kept + [
        f"{disabled}{line}" for line in cancelled
    ], "scrontab -l should comment out every line of the cancelled entry, and only those"
