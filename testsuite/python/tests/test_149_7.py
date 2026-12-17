############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test how acct_gather_profile/hdf5 sets up the user's profile directory.

On a shared ProfileHDF5Dir, the first slurmstepd to create the user's
subdirectory makes it as root mode 0700 and then chowns it to the user. A
slurmstepd that finds the directory already there, still root-owned, must
finish it itself, or that node's profile is lost when the creator is slow or
dies before its chown.

The peer cases stage the directory as a peer leaves it before its chown and
never finish it, so only the job's own slurmstepd can. The job must write its
batch step profile, and leave the directory owned by the user with mode 0700
and the profile owned by the user. The group a peer's mkdir gives the
directory depends on the filesystem (e.g. a setgid ProfileHDF5Dir), so both a
root and a user group are staged.

With no user directory at all, the job's own slurmstepd creates it, and it
must end up the same way.

A root-only directory that already holds a file is not one a peer just made,
so it and the file must stay root's.

A symlink in place of the directory must not be followed, so an empty
root-only target keeps its owner and mode and the link stays a symlink.

Requires a 26.11+ slurmd (issue 51239).
"""

import pytest

import atf
import hdf5_profile


@pytest.fixture(scope="module", autouse=True)
def setup(hdf5_dir):
    atf.require_version(
        (26, 11),
        "sbin/slurmd",
        reason="Issue 51239: slurmstepd finishes a user directory a peer is creating since 26.11",
    )
    atf.require_config_parameter("AcctGatherProfileType", "acct_gather_profile/hdf5")
    atf.require_config_parameter(
        "ProfileHDF5Dir",
        hdf5_dir,
        source="acct_gather",
    )
    # A default profile would make the extern step write its own files
    atf.require_config_parameter(
        "ProfileHDF5Default",
        [None, "None"],
        source="acct_gather",
    )
    atf.require_config_parameter(
        "JobAcctGatherType",
        "jobacct_gather/cgroup",
    )

    atf.require_slurm_running()


@pytest.fixture(scope="module")
def hdf5_dir():
    return hdf5_profile.profile_hdf5_dir()


@pytest.fixture(scope="module")
def user_profile_dir(hdf5_dir):
    return hdf5_profile.profile_user_dir(hdf5_dir)


@pytest.fixture(scope="module")
def node():
    return next(iter(atf.get_nodes(fatal=True)))


@pytest.fixture
def peer_created_dir(request, hdf5_dir, user_profile_dir):
    """Stage the user directory as a peer leaves it between mkdir and chown"""

    atf.run_command(
        f"mkdir -p {hdf5_dir} && chmod 0755 {hdf5_dir} && "
        f"rm -rf {user_profile_dir} && mkdir -m 0700 {user_profile_dir} && "
        f"chown root:{request.param} {user_profile_dir}",
        user="root",
        fatal=True,
    )

    yield user_profile_dir

    atf.run_command(f"rm -rf {user_profile_dir}", user="root", fatal=True, quiet=True)


@pytest.fixture
def absent_user_dir(hdf5_dir, user_profile_dir):
    """Leave no user directory, so the job's step creates it"""

    atf.run_command(
        f"mkdir -p {hdf5_dir} && chmod 0755 {hdf5_dir} && "
        f"rm -rf {user_profile_dir}",
        user="root",
        fatal=True,
    )

    yield user_profile_dir

    atf.run_command(f"rm -rf {user_profile_dir}", user="root", fatal=True, quiet=True)


@pytest.fixture
def root_dir_with_file(hdf5_dir, user_profile_dir):
    """Stage a root-only user directory an admin put a file in"""

    atf.run_command(
        f"mkdir -p {hdf5_dir} && chmod 0755 {hdf5_dir} && "
        f"rm -rf {user_profile_dir} && mkdir -m 0700 {user_profile_dir} && "
        f"touch {user_profile_dir}/admin_file",
        user="root",
        fatal=True,
    )

    yield user_profile_dir

    atf.run_command(f"rm -rf {user_profile_dir}", user="root", fatal=True, quiet=True)


@pytest.fixture
def symlink_decoy(hdf5_dir, user_profile_dir):
    """Stage the user directory as a symlink to an empty root-only decoy"""

    decoy = hdf5_dir / "decoy"
    atf.run_command(
        f"mkdir -p {hdf5_dir} && chmod 0755 {hdf5_dir} && "
        f"rm -rf {user_profile_dir} {decoy} && mkdir -m 0700 {decoy} && "
        f"ln -s {decoy} {user_profile_dir}",
        user="root",
        fatal=True,
    )

    yield decoy

    atf.run_command(
        f"rm -rf {user_profile_dir} {decoy}", user="root", fatal=True, quiet=True
    )


def get_owner_and_mode(path):
    """The owning uid and the permission bits of a path"""

    uid, mode = atf.run_command_output(
        f"stat -c '%u %a' {path}", user="root", fatal=True
    ).split()
    return int(uid), int(mode, 8)


def run_profiled_job(node, end_state="COMPLETED"):
    """Run a profiled batch job on the node and return its id once it ends"""

    job_id = atf.submit_job_sbatch(
        f'-w {node} -N1 --profile=task --acctg-freq=task=1 --wrap "sleep 2"',
        fatal=True,
    )
    atf.wait_for_job_state(job_id, end_state, fatal=True)
    return job_id


def assert_user_owns_profiled_dir(user_dir, node, job_id):
    """The job wrote its batch profile in a user directory the user owns"""

    batch_profile = user_dir / f"{job_id}_batch_{node}.h5"
    profiles = hdf5_profile.get_node_profiles(user_dir, job_id)
    assert profiles == [
        batch_profile
    ], f"Batch step should have written its profile in the user directory, found: {profiles}"

    user_uid = atf.properties["test-user-uid"]
    dir_uid, dir_mode = get_owner_and_mode(user_dir)
    assert (
        dir_uid == user_uid
    ), f"User directory should be owned by uid {user_uid}, not {dir_uid}"
    assert (
        dir_mode == 0o700
    ), f"User directory should have mode 0700, not {dir_mode:04o}"

    profile_uid, _ = get_owner_and_mode(batch_profile)
    assert (
        profile_uid == user_uid
    ), f"Batch profile should be owned by uid {user_uid}, not {profile_uid}"


@pytest.mark.parametrize(
    "peer_created_dir",
    [0, atf.properties["test-user-gid"]],
    ids=["root_group", "user_group"],
    indirect=True,
)
def test_peer_created_user_dir(peer_created_dir, node):
    """A step finishes a user directory a peer left mid-creation and profiles"""

    job_id = run_profiled_job(node)

    assert_user_owns_profiled_dir(peer_created_dir, node, job_id)


def test_absent_user_dir(absent_user_dir, node):
    """A step creates a missing user directory for the user and profiles"""

    job_id = run_profiled_job(node)

    assert_user_owns_profiled_dir(absent_user_dir, node, job_id)


def test_root_dir_with_file_stays_root(root_dir_with_file, node):
    """A step leaves a root-only user directory that holds a file with root"""

    run_profiled_job(node, end_state="DONE")

    dir_uid, dir_mode = get_owner_and_mode(root_dir_with_file)
    assert dir_uid == 0, f"User directory should stay owned by uid 0, not {dir_uid}"
    assert (
        dir_mode == 0o700
    ), f"User directory should keep mode 0700, not {dir_mode:04o}"

    file_uid, _ = get_owner_and_mode(root_dir_with_file / "admin_file")
    assert file_uid == 0, f"The file should stay owned by uid 0, not {file_uid}"


def test_symlinked_user_dir_not_followed(symlink_decoy, user_profile_dir, node):
    """A step does not follow a symlink in place of the user directory"""

    run_profiled_job(node, end_state="DONE")

    decoy_uid, decoy_mode = get_owner_and_mode(symlink_decoy)
    assert decoy_uid == 0, f"Symlink target should stay owned by uid 0, not {decoy_uid}"
    assert (
        decoy_mode == 0o700
    ), f"Symlink target should keep mode 0700, not {decoy_mode:04o}"
    atf.run_command(f"test -L {user_profile_dir}", user="root", fatal=True, quiet=True)
