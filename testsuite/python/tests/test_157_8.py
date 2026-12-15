############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test job_submit/lua setting and reading job_desc fields of several types."""

import time

import pytest

import atf

# In the future, so a held job reports it as its StartTime
BEGIN_TIME = int(time.time()) + 86400
BEGIN_STR = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(BEGIN_TIME))

# (case, lua field, lua value, scontrol field, expected value)
SET_CASES = [
    ("string", "name", '"lua157"', "JobName", "lua157"),
    ("uint16", "cpus_per_task", "2", "CPUs/Task", 2),
    ("uint32", "num_tasks", "2", "NumTasks", 2),
    ("uint64", "min_mem_per_node", "100", "MinMemoryNode", "100M"),
    ("uint64_cpu", "min_mem_per_cpu", "50", "MinMemoryCPU", "50M"),
    ("time", "begin_time", str(BEGIN_TIME), "StartTime", BEGIN_STR),
    ("duration", "time_limit", "7", "TimeLimit", "00:07:00"),
    (
        "flags",
        "mail_type",
        "slurm.MAIL_JOB_BEGIN + slurm.MAIL_JOB_END",
        "MailType",
        "BEGIN,END",
    ),
    ("bool_on", "contiguous", "1", "Contiguous", 1),
    ("bool_off", "requeue", "0", "Requeue", 0),
]

# (case, lua field, lua value, sbatch option, scontrol field)
UNSET_CASES = [
    ("uint32", "time_limit", "slurm.NO_VAL", "--time=5", "TimeLimit"),
    ("uint16_bool", "requeue", "slurm.NO_VAL16", "--no-requeue", "Requeue"),
    ("uint16_flags", "mail_type", "slurm.NO_VAL16", "--mail-type=END", "MailType"),
]

# (lua field, sbatch option, value read, value read when unset)
READ_CASES = [
    ("mail_user", "--mail-user=lua157@example.com", '"lua157@example.com"', "nil"),
    ("cpus_per_task", "--cpus-per-task=2", "2", "NO_VAL16"),
    ("requeue", "--no-requeue", "0", "NO_VAL16"),
    ("max_nodes", "--nodes=1-2", "2", "NO_VAL"),
    ("time_limit", "--time=100000", "100000", "NO_VAL"),
    ("pn_min_memory", "--mem=100", "100", "NO_VAL64"),
    ("mail_type", "--mail-type=END", "2", "0"),
    ("begin_time", f"--begin={BEGIN_STR}", str(BEGIN_TIME), "0"),
]

LUA_SETS = "\n".join(
    f'    elseif c == "{action}:{case}" then\n        job_desc.{field} = {value}'
    for action, cases in (("set", SET_CASES), ("unset", UNSET_CASES))
    for case, field, value, _, _ in cases
)

# The job comment selects the action: "read:<field>" logs the field to the
# user, and "set:<case>" or "unset:<case>" assigns it.
JOB_SUBMIT_LUA = f"""
local function show(value)
    if value == nil then
        return "nil"
    elseif value == slurm.NO_VAL then
        return "NO_VAL"
    elseif value == slurm.NO_VAL16 then
        return "NO_VAL16"
    elseif value == slurm.NO_VAL64 then
        return "NO_VAL64"
    elseif type(value) == "number" then
        return string.format("%d", value)
    elseif type(value) == "string" then
        return string.format("%q", value)
    end
    return tostring(value)
end

function slurm_job_submit(job_desc, part_list, submit_uid)
    local c = job_desc.comment or ""
    local field = string.match(c, "^read:(.+)$")

    if field then
        slurm.log_user("%s=%s", field, show(job_desc[field]))
{LUA_SETS}
    end
    return slurm.SUCCESS
end

function slurm_job_modify(job_desc, job_rec, part_list, modify_uid)
    return slurm.SUCCESS
end

return slurm.SUCCESS
"""


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_build_config("HAVE_LUA")
    atf.require_config_parameter_includes("JobSubmitPlugins", "lua")
    atf.require_config_file("job_submit.lua", JOB_SUBMIT_LUA)
    # Default for a job that does not set requeue
    atf.require_config_parameter("JobRequeue", "1")
    # A finite default, so NO_VAL and INFINITE limits differ
    atf.require_config_parameter(
        "PartitionName",
        {"primary": {"Nodes": "ALL", "Default": "YES", "DefaultTime": "10"}},
    )
    atf.require_nodes(1, [("CPUs", 2), ("RealMemory", 200)])
    atf.require_slurm_running()


@pytest.fixture(scope="module")
def default_job():
    """The scontrol record of a job that sets no field."""
    return submit_held(fatal=True)


def submit_held(args="", fatal=False):
    """Submit a held job and return its scontrol record, or {} if refused."""
    job_id = atf.submit_job_sbatch(
        f"--hold --output=/dev/null {args} --wrap=true", fatal=fatal
    )
    return atf.get_job(job_id) if job_id else {}


def read_field(field, args=""):
    """Return the value slurm_job_submit() logged for field, or None."""
    output = atf.run_command_error(
        f"sbatch --hold --output=/dev/null --comment=read:{field} {args} --wrap=true",
        fatal=True,
    )
    for token in output.split():
        if token.startswith(f"{field}="):
            return token.removeprefix(f"{field}=")
    return None


@pytest.mark.parametrize(
    "case, show_field, expected",
    [pytest.param(case, show, exp, id=case) for case, _, _, show, exp in SET_CASES],
)
def test_set_on_submit(case, show_field, expected, default_job):
    """slurm_job_submit() sets a field, and the job takes the value."""
    if default_job.get(show_field) == expected:
        pytest.fail(f"{show_field} is already {expected!r} without Lua")

    job = submit_held(f"--comment=set:{case}")
    assert job, "sbatch should accept the job"
    assert job.get(show_field) == expected, f"Lua should set {show_field}"


@pytest.mark.parametrize(
    "case, option, show_field",
    [pytest.param(case, opt, show, id=case) for case, _, _, opt, show in UNSET_CASES],
)
def test_unset_on_submit(case, option, show_field, default_job):
    """slurm_job_submit() writes NO_VAL, and the job takes the default."""
    default = default_job.get(show_field)
    if submit_held(option, fatal=True).get(show_field) == default:
        pytest.fail(f"{option} does not change {show_field}")

    job = submit_held(f"{option} --comment=unset:{case}")
    assert job, "sbatch should accept the job"
    assert job.get(show_field) == default, f"{show_field} should be the default"


@pytest.mark.parametrize(
    "field, option, value, unset",
    [pytest.param(*case, id=case[0]) for case in READ_CASES],
)
def test_read_on_submit(field, option, value, unset):
    """slurm_job_submit() reads a field set by the user, and its unset value if not."""
    assert read_field(field, option) == value, f"Lua should read the {field} set"
    assert read_field(field) == unset, f"Lua should read an unset {field} as {unset}"
