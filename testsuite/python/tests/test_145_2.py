############################################################################
# Copyright (C) SchedMD LLC.
############################################################################
import re

import pytest

import atf


# Setup
@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_nodes(1, [("CPUs", 1), ("Features", "f1")])
    atf.require_nodes(2, [("CPUs", 1), ("Features", "f2")])
    atf.require_nodes(1, [("CPUs", 1), ("Features", "f1,f2")])
    atf.require_slurm_running()


def nodes_with_feature(feature):
    output = atf.run_command_output('sinfo -h -N -o "%N %f"', fatal=True)
    return {
        node
        for node, features in (line.split() for line in output.splitlines())
        if feature in features.split(",")
    }


@pytest.fixture(params=["drained", "busy"])
def blocked_node_of_both_features(request):
    """The node with both features, drained or running a job, and how to free it."""
    node = sorted(nodes_with_feature("f1") & nodes_with_feature("f2"))[0]
    if request.param == "drained":
        atf.run_command(
            f"scontrol update nodename={node} state=drain reason=test_145_2",
            user=atf.properties["slurm-user"],
            fatal=True,
        )
        free_command = f"scontrol update nodename={node} state=resume"
    else:
        job_id = atf.submit_job_sbatch(
            f"-w {node} --exclusive --wrap='sleep infinity'", fatal=True
        )
        atf.wait_for_job_state(job_id, "RUNNING", fatal=True)
        free_command = f"scancel {job_id}"
    yield node, free_command
    atf.run_command(free_command, user=atf.properties["slurm-user"], quiet=True)


@pytest.mark.parametrize(
    "constraint,xfail",
    [
        ("invalid", True),
        ("f1,invalid", True),
        ("f2,invalid", True),
        ("invalid,f1", True),
        ("invalid,f2", True),
        ("f1", False),
        ("f2", False),
        ("f1,f2", False),
        ("f2,f1", False),
    ],
)
@pytest.mark.parametrize("command", ["srun", "salloc", "sbatch"])
def test_constraint(constraint, xfail, command):
    """Verify --constraint option"""

    job = 'env|egrep -i "SLURM_NNODES|SLURM_JOB_NODELIST"'
    if command == "sbatch":
        result = atf.run_command(
            f"{command} --constraint={constraint} -o job.out --wrap '{job}'",
            xfail=xfail,
        )
    else:
        result = atf.run_command(
            f"{command} --constraint={constraint} {job}", xfail=xfail
        )

    if xfail:
        assert result["exit_code"] != 0, "Verify that job was NOT submitted"
    else:
        assert result["exit_code"] == 0, "Verify that job was submitted"

    stdout = result["stdout"]
    stderr = result["stderr"]
    if command == "sbatch" and not xfail:
        job_id = 0
        if match := re.search(r"Submitted \S+ job (\d+)", stdout):
            job_id = int(match.group(1))
            atf.properties["submitted-jobs"].append(job_id)
            atf.wait_for_job_state(job_id, "DONE")
            atf.wait_for_file("job.out")
            stdout = atf.run_command_output("cat job.out", fatal=True)

    node = ""
    if match := re.search(r"SLURM_JOB_NODELIST=(.*)", stdout):
        node = match.group(1)

    if not xfail:
        node_features = atf.get_node_parameter(node, "features")
        constraints = constraint.split(",")
        for c in constraints:
            assert c in node_features, "Verify {node} has feature {c}"
    else:
        assert (
            "Invalid feature specification" in stderr
        ), "Verify that 'Invalid feature specification' is in stderr"


@pytest.mark.skipif(
    atf.get_version("sbin/slurmctld") < (27, 5),
    reason="Ticket 25850: matching-OR jobs needing a drained or busy node were rejected before 27.05",
)
def test_matching_or_needing_blocked_node(blocked_node_of_both_features):
    """Verify a matching-OR job that needs a drained or busy node waits for it"""

    node, free_command = blocked_node_of_both_features
    f2_nodes = nodes_with_feature("f2")
    job_id = atf.submit_job_sbatch(
        f"-N{len(f2_nodes)} --constraint='[f1|f2]' --wrap='true'", fatal=True
    )
    assert atf.job_stays_pending(job_id), f"Job {job_id} should wait for {node}"

    atf.run_command(free_command, user=atf.properties["slurm-user"], fatal=True)
    assert atf.wait_for_job_state(
        job_id, "COMPLETED"
    ), f"Job {job_id} should run once {node} is free"
    assert (
        set(
            atf.node_range_to_list(
                atf.get_job_parameter(job_id, "NodeList", fatal=True)
            )
        )
        == f2_nodes
    ), f"Job {job_id} should run on the nodes of one alternative only"
