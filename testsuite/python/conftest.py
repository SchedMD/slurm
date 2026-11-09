############################################################################
# Copyright (C) SchedMD LLC.
############################################################################
import json

# import inspect
import logging
import os
import re
import shutil
import signal
import sys
import time
from pathlib import Path

import _pytest

# import pwd
import pytest

sys.path.append(sys.path[0] + "/lib")
import known_issues

import atf


def pytest_collection_modifyitems(session, config, items):
    """
    Create a json file from --collect-file with filenames and marks.
    It can be used to order/filter/run tests in different ways based on
    the custom marks we may create, like "slow".
    """
    if not config.option.collectonly:
        return

    collect_file = config.getoption("--collect-file")
    if collect_file is None:
        logging.info("Not saving collect info")
        return

    files = {}
    for item in items:
        file_path = item.nodeid.split("::")[0]

        # Initialize entry if not present
        if file_path not in files:
            files[file_path] = {
                "file": file_path,
                "marks": [m.name for m in item.iter_markers()],
            }
        else:
            files[file_path]["marks"].extend([m.name for m in item.iter_markers()])

    logging.info(f"Saving callected info to {collect_file}")
    with open(collect_file, "w") as f:
        json.dump(list(files.values()), f, indent=2)


def pytest_terminal_summary(terminalreporter):
    """Callback/hook required to avoid duplicates and ensure that files are printed."""
    terminalreporter.write_sep("=", "summary", cyan=True, bold=True)

    passed = terminalreporter.stats.get("passed", [])
    failed = terminalreporter.stats.get("failed", [])
    errors = terminalreporter.stats.get("error", [])
    skipped = terminalreporter.stats.get("skipped", [])
    xfailed = terminalreporter.stats.get("xfailed", [])
    xpassed = terminalreporter.stats.get("xpassed", [])

    for rep in passed:
        terminalreporter.write("PASSED", green=True, bold=True)
        terminalreporter.write_line(f" {rep.nodeid}")

    for rep in skipped:
        terminalreporter.write("SKIPPED", yellow=True, bold=True)
        terminalreporter.write(f" {rep.nodeid}")
        terminalreporter.write_line(
            f" - {rep.longrepr[2].removeprefix('Skipped: ')}", bold=True
        )

    for rep in xfailed:
        terminalreporter.write("XFAIL", yellow=True, bold=True)
        terminalreporter.write(f" {rep.nodeid}")
        reason = getattr(rep, "wasxfail", "")
        terminalreporter.write_line(f" - {reason}" if reason else "", bold=True)

    for rep in xpassed:
        terminalreporter.write("XPASS", yellow=True, bold=True)
        terminalreporter.write(f" {rep.nodeid}")
        reason = getattr(rep, "wasxfail", "")
        terminalreporter.write_line(f" - {reason}" if reason else "", bold=True)

    for rep in errors:
        # In some corner cases there's no reprcrash
        if hasattr(rep.longrepr, "reprcrash"):
            reason = rep.longrepr.reprcrash.message
        else:
            reason = str(rep.longrepr)

        terminalreporter.write("ERROR", red=True, bold=True)
        terminalreporter.write(f" {rep.nodeid}")
        terminalreporter.write_line(f" - {reason}", bold=True)

    for rep in failed:
        # In some corner cases there's no reprcrash
        if hasattr(rep.longrepr, "reprcrash"):
            reason = rep.longrepr.reprcrash.message
        else:
            reason = str(rep.longrepr)

        terminalreporter.write("FAILED", red=True, bold=True)
        terminalreporter.write(f" {rep.nodeid}")
        terminalreporter.write_line(f" - {reason.removeprefix('Failed: ')}", bold=True)


#
# Hook to force printing separators between setup - test call (- teardown)
#
@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_setup(item):
    terminalreporter = item.config.pluginmanager.getplugin("terminalreporter")
    terminalreporter.write_sep("-", "test fixture - setup", bold=True)
    yield


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_call(item):
    terminalreporter = item.config.pluginmanager.getplugin("terminalreporter")
    terminalreporter.write_sep("-", "test function", bold=True)
    yield


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_teardown(item):
    terminalreporter = item.config.pluginmanager.getplugin("terminalreporter")
    terminalreporter.write_sep("-", "test fixture - teardown", bold=True)
    yield


#
# This hook is called after the setup, the call and the teardown of each
# test function, and it allows us to convert failures into xfailures using
# known_issues.classify_failures().
#
# It also runs the final_cleanup() once the module teardown report is done.
#
@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()

    module_teardown_done = report.when == "teardown" and atf.properties.get(
        "final-cleanup-pending"
    )

    # The module timeout is checked once each test is torn down
    module_timeout = None
    plugin = item.config.pluginmanager.get_plugin(MODULE_TIMEOUT_PLUGIN)
    if plugin and report.when == "teardown":
        module_timeout = plugin.teardown_failure()

    try:
        failures = []
        # Only real failures, not a strict XPASS (no exception)
        if report.failed and call.excinfo is not None:
            # module_teardown() fails with one failure per line
            if module_teardown_done:
                failures = str(call.excinfo.value).splitlines()
            else:
                failures = [call.excinfo.exconly(tryshort=True)]

        if module_timeout:
            logging.warning(module_timeout)
            failures.append(module_timeout)
            if not report.failed:
                report.outcome = "failed"
                report.longrepr = module_timeout

        for failure in failures:
            if known_issues.MODULE_TIMEOUT in failure:
                item.user_properties.append(("module_timeout", failure))
                if report.when == "teardown":
                    report.user_properties.append(("module_timeout", failure))
                break

        if not failures:
            # Go to finally
            return

        known = known_issues.classify_failures(failures, report)
        if not known:
            # Go to finally
            return

        xfail, reason = known
        if xfail:
            logging.warning(f"Converting a fail into an xfail: {reason}")
            report.outcome = "skipped"
            report.wasxfail = reason
        elif getattr(report.longrepr, "reprcrash", None):
            report.longrepr.reprcrash.message = reason
        else:
            report.longrepr = reason
    finally:
        # If we are after the module teardown, run the final_cleanup()
        if module_teardown_done:
            cleanup_failures = final_cleanup()
            if cleanup_failures:
                # Something very bad happened and the environment is corrupted
                reason = f"Final cleanup failed: {'; '.join(cleanup_failures)}"
                logging.error(f"{reason}. Stopping the session.")
                item.session.shouldstop = reason

                # Keep the original failure, if any
                if not report.failed:
                    report.outcome = "failed"
                    report.longrepr = reason
                    if hasattr(report, "wasxfail"):
                        del report.wasxfail


# Add test description (docstring) as a junit property
def pytest_itemcollected(item):
    node = item.obj
    desc = node.__doc__.strip() if node.__doc__ else node.__name__
    if desc:
        item.user_properties.append(("description", desc))


def pytest_addoption(parser):
    config_group = parser.getgroup("config mode")
    config_group.addoption(
        "--auto-config",
        action="store_true",
        help="the slurm configuration will be altered as needed by the test",
    )
    config_group.addoption(
        "--local-config",
        action="store_false",
        dest="auto_config",
        help="the slurm configuration will not be altered",
    )
    parser.addoption(
        "--no-color",
        action="store_true",
        dest="no_color",
        help="the pytest logs won't include colors",
    )
    parser.addoption(
        "--allow-slurmdbd-modify",
        action="store_true",
        dest="allow_slurmdbd_modify",
        help="allow running in local-config even if require_accounting(modify=True)",
    )
    parser.addoption(
        "--collect-file",
        action="store",
        default=None,
        help="Path to write collected test metadata",
    )
    parser.addoption(
        "--sqa-module-timeout",
        action="store",
        type=float,
        default=None,
        dest="sqa_module_timeout",
        help="seconds that each test module can run, see ModuleTimeout",
    )


def color_log_level(level: int, **color_kwargs):
    # Adapted from deprecated py.io TerminalWriter source
    # https://py.readthedocs.io/en/latest/_modules/py/_io/terminalwriter.html
    _esctable = dict(
        black=30,
        red=31,
        green=32,
        yellow=33,
        blue=34,
        purple=35,
        cyan=36,
        white=37,
        Black=40,
        Red=41,
        Green=42,
        Yellow=43,
        Blue=44,
        Purple=45,
        Cyan=46,
        White=47,
        bold=1,
        light=2,
        blink=5,
        invert=7,
    )

    for handler in logging.getLogger().handlers:
        if isinstance(handler, _pytest.logging.LogCaptureHandler):
            formatter = handler.formatter
            # Avoid errors if --color=no is used:
            if hasattr(formatter, "LEVELNAME_FMT_REGEX"):
                if match := formatter.LEVELNAME_FMT_REGEX.search(formatter._fmt):
                    levelname_fmt = match.group()
                    formatted_levelname = levelname_fmt % {
                        "levelname": logging.getLevelName(level)
                    }

                    esc = []
                    for option in color_kwargs:
                        esc.append(_esctable[option])

                    colorized_formatted_levelname = (
                        "".join(["\x1b[%sm" % cod for cod in esc])
                        + formatted_levelname
                        + "\x1b[0m"
                    )

                    formatter._level_to_fmt_mapping[level] = (
                        formatter.LEVELNAME_FMT_REGEX.sub(
                            colorized_formatted_levelname, formatter._fmt
                        )
                    )


@pytest.fixture(scope="session", autouse=True)
def session_setup(request):
    # Set the auto-config and other properties from the options
    atf.properties["auto-config"] = request.config.getoption("--auto-config")
    atf.properties["allow-slurmdbd-modify"] = request.config.getoption(
        "--allow-slurmdbd-modify"
    )
    if request.config.getoption("--no-color"):
        atf.properties["no-color"] = True
    else:
        atf.properties["no-color"] = False

        # Customize logging level colors
        color_log_level(logging.CRITICAL, red=True, bold=True)
        color_log_level(logging.ERROR, red=True)
        color_log_level(logging.WARNING, yellow=True)
        color_log_level(logging.INFO, green=True)
        color_log_level(logging.NOTE, cyan=True)
        color_log_level(logging.DEBUG, blue=True, bold=True)
        color_log_level(logging.TRACE, purple=True, bold=True)


def update_tmp_path_exec_permissions(path):
    """
    For pytest versions 6+  the tmp path it uses no longer has
    public exec permissions for dynamically created directories by default.

    This causes problems when trying to read temp files during tests as
    users other than atf (ie slurm).  The tests will fail with permission denied.

    To fix this we check and add the x bit to the public group on tmp
    directories so the files inside can be read. Adding just 'read' is
    not enough

    Bug 16568
    """

    if os.path.isdir(path):
        os.chmod(path, 0o777)
        for root, dirs, files in os.walk(path):
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o777)

        # Ensure access for parent dirs too
        path = path.resolve()
        if not path.is_relative_to("/tmp"):
            pytest.fail(f"Unexpected tmp path outside /tmp: {path}")

        subdir = Path("/tmp")
        for part in path.relative_to("/tmp").parts:
            subdir = subdir / part
            os.chmod(subdir, 0o777)


def log_load_avg():
    """Print the system normalized load average"""
    cpu_count = os.cpu_count()
    load1, load5, load15 = tuple(x / cpu_count for x in os.getloadavg())
    logging.debug(
        f"Load Average: {(load1*100):.0f}% / {(load5*100):.0f}% / {(load15*100):.0f}%"
    )
    if load1 > 1.0:
        atf.run_command("ps aux --sort=-pcpu | head -n 10")


@pytest.fixture(scope="module", autouse=True)
def module_setup(request, tmp_path_factory):
    atf.properties["slurm-started"] = False
    atf.properties["slurmrestd-started"] = False
    atf.properties["influxdb-started"] = False
    atf.properties["db-saved"] = False
    atf.properties["configurations-modified"] = set()
    atf.properties["slurmds-started"] = set()
    atf.properties["slurmd-dirs-created"] = []
    atf.properties["orig-environment"] = dict(os.environ)
    atf.properties["orig-pypath"] = list(sys.path)
    atf.properties["forced_upgrade_setup"] = False
    atf.properties["coredumps"] = {}
    # The daemons coredumps since then may explain a failure of any test of the
    # module, see known_issues._related_coredumps()
    atf.properties["module-start-time"] = time.time()
    atf.properties.pop("cls-modulefiles-dir", None)
    if "old-slurm-prefix" in atf.properties.keys():
        del atf.properties["old-slurm-prefix"]
    if "new-slurm-prefix" in atf.properties.keys():
        del atf.properties["new-slurm-prefix"]

    # Ensure that the cluster (with its spool dir, tmpfs...) and nodes are set.
    atf.init_clusters()
    atf.properties["nodes"] = []

    # Creating a module level tmp_path mimicking what tmp_path does
    name = request.node.name
    name = re.sub(r"[\W]", "_", name)
    name = name[:30]
    atf.properties["test_name"] = name
    atf.module_tmp_path = tmp_path_factory.mktemp(name, numbered=True)
    update_tmp_path_exec_permissions(atf.module_tmp_path)
    atf.properties["sql-db-backup"] = str(
        atf.module_tmp_path / "../../slurm_acct_db.sql.gz"
    )

    # Module-level fixtures should run from within the module_tmp_path
    os.chdir(atf.module_tmp_path)

    # Stop Slurm if using auto-config and Slurm is already running
    if atf.properties["auto-config"] and atf.is_slurmctld_running(quiet=True):
        logging.warning(
            "Auto-config requires Slurm to be initially stopped but Slurm was found running. Stopping Slurm"
        )
        atf.stop_slurm(quiet=True)

    if atf.properties["auto-config"]:
        # Cleanup StateSaveLocation for auto-config
        if os.path.exists(atf.properties["cluster"].statesaveloc):
            if os.path.exists(atf.properties["cluster"].statesaveloc + name):
                logging.warning(
                    f"Backup for StateSaveLocation already exists ({atf.properties['cluster'].statesaveloc+name}). Removing it."
                )
                atf.run_command(
                    f"rm -rf {atf.properties['cluster'].statesaveloc+name}",
                    user="root",
                    quiet=True,
                )
            atf.run_command(
                f"mv {atf.properties['cluster'].statesaveloc} {atf.properties['cluster'].statesaveloc+name}",
                user="root",
                quiet=True,
            )

        # Cleanup logs directory for auto-config
        atf.properties["slurm-logs-dir"] = os.path.dirname(
            atf.get_config_parameter("SlurmctldLogFile", live=False, quiet=True)
        )
        bkp_logs_dir = f"{atf.properties['slurm-logs-dir']}.orig"
        if os.path.exists(bkp_logs_dir):
            logging.warning(
                f"Backup of Slurm Logs directory already exists ({bkp_logs_dir}), it will be replaced."
            )
        atf.run_command(
            f"rsync -a --sparse --delete {atf.properties['slurm-logs-dir']}/ {bkp_logs_dir}/",
            user="root",
            quiet=True,
        )
        atf.run_command(
            f"rm -rf {atf.properties['slurm-logs-dir']}/*",
            user="root",
            quiet=True,
        )

        # Backup current SysConfigDir
        if os.path.exists(atf.properties["cluster"].config_dir):
            if os.path.exists(atf.properties["cluster"].config_dir + name):
                logging.warning(
                    f"Backup for SysConfigDir already exists ({atf.properties['cluster'].config_dir+name}). Removing it."
                )
                atf.run_command(
                    f"rm -rf {atf.properties['cluster'].config_dir+name}",
                    user="root",
                    quiet=True,
                )
            atf.run_command(
                f"rsync -a --delete {atf.properties['cluster'].config_dir}/ {atf.properties['cluster'].config_dir+name}/",
                user="root",
                quiet=True,
            )
        # Setup a fresh SysConfDir based on slurm-config-orig-dir
        if os.path.exists(atf.properties["slurm-config-orig-dir"]):
            atf.run_command(
                f"sudo rsync -a --delete {atf.properties['slurm-config-orig-dir']}/ {atf.properties['cluster'].config_dir}/",
                quiet=True,
                fatal=True,
            )
        else:
            logging.warning(
                f"Base SysConfDir ({atf.properties['slurm-config-orig-dir']}) doesn't exists. Using current SysConfDir as the Base one."
            )

        # Create the required node directories for node0
        node_name = "node0"
        spool_dir = atf.properties["cluster"].spool_dir.replace("%n", node_name)
        tmpfs_dir = atf.properties["cluster"].tmpfs.replace("%n", node_name)
        atf.properties["nodes"].append(node_name)
        atf.run_command(f"sudo mkdir -p {spool_dir}", fatal=True, quiet=True)
        atf.run_command(f"sudo mkdir -p {tmpfs_dir}", fatal=True, quiet=True)

    # Print the normalized load average before starting the test
    log_load_avg()

    yield

    # Return to the folder from which pytest was executed
    os.chdir(request.config.invocation_dir)

    # Teardown
    module_teardown()


def module_teardown():
    # One line for each failure, with the minimal info to classify it in
    # pytest_runtest_makereport (see known_issues.classify_failures()).
    teardown_failures = []

    if atf.properties["auto-config"]:
        # Run the final cleanup in pytest_runtest_makereport.
        atf.properties["final-cleanup-pending"] = True

        if atf.properties["slurm-started"] is True:
            # Cancel all jobs
            for _ in atf.foreach_cluster():
                if not atf.cancel_all_jobs(quiet=True):
                    teardown_failures.append(known_issues.JOBS_NOT_CANCELLED)

            # TODO: Remove once t23622 and t24793 are fixed
            if atf.is_slurmctld_running(quiet=True):
                job_states = {}
                jobs = atf.get_jobs(
                    quiet=True, use_json=True, user=atf.properties["slurm-user"]
                )
                for job_id in jobs.keys():
                    job_states[job_id] = jobs[job_id]["job_state"]
                logging.debug(
                    f"Ticket 23622+24793: All the job states in the system before stopping Slurm: {job_states}"
                )

            # Stop Slurm if we started it
            if not atf.stop_slurm(fatal=False, quiet=True):
                teardown_failures.append(known_issues.DAEMONS_NOT_STOPPED)

        if atf.properties["slurmds-started"]:
            atf.stop_slurmd(quiet=True)

        logging.debug("Save kernel/system logs")
        if "--since" not in atf.run_command_output("dmesg --help", quiet=True):
            logging.debug("Skip kernel logs, dmesg --since requires util-linux 2.37+")
        else:
            # Give 60s margin because dmesg times are not NTP compensated
            since = time.strftime(
                "%Y-%m-%d %H:%M:%S",
                time.localtime(atf.properties["module-start-time"] - 60),
            )
            atf.run_command(
                f"dmesg --since '{since}' --time-format=iso > {atf.properties['slurm-logs-dir']}/kernel.log",
                user="root",
                quiet=True,
            )

        # Restore the Slurm database, only if the module saved it.
        # In multi-cluster setups the slurmdbd is the one of cluster 1.
        if atf.properties["db-saved"]:
            with atf.first_cluster():
                teardown_failures += atf.restore_accounting_database(
                    atf.properties["sql-db-backup"]
                )

        # Check for coredumps in the logs dir (daemons) and in the pytest tmp
        # dir (clients). Their bt files are generated when classified.
        # Skip the ones already reported explaining another failure.
        for coredump in atf.get_coredumps():
            if atf.properties["coredumps"].get(coredump, {}).get("reported"):
                logging.info(f"Coredump already reported: {coredump}")
                continue
            logging.warning(f"Coredump detected: {coredump}")
            teardown_failures.append(f"{known_issues.COREDUMP_DETECTED}{coredump}")

        # Clean influxdb
        if atf.properties["influxdb-started"]:
            atf.request_influxdb(f"DROP DATABASE {atf.properties['influxdb_db']}")
    else:
        atf.cancel_jobs(atf.properties["submitted-jobs"])

    # Restore the prior environment
    os.environ.clear()
    os.environ.update(atf.properties["orig-environment"])
    sys.path = atf.properties["orig-pypath"]

    # Print the normalized load average once the test is over
    log_load_avg()

    if teardown_failures:
        pytest.fail("\n".join(teardown_failures))


def final_cleanup():
    """
    Restore the filesystem changed by the test module (auto-config only):
    StateSaveLocation, logs dir, SysConfDir, node dirs and upgrade setup.

    It's not part of module_teardown() because those are also the evidence to
    classify the failures of the module, so it's run by the
    pytest_runtest_makereport hook once the module teardown report is done.

    Return the list of failures. Any failure means that the next test modules
    would run on a dirty setup.
    """
    failures = []

    if not atf.properties.get("final-cleanup-pending"):
        return failures
    atf.properties["final-cleanup-pending"] = False

    # Restore StateSaveLocation for auto-config
    for _ in atf.foreach_cluster():
        atf.run_command(
            f"rm -rf {atf.properties['cluster'].statesaveloc}", user="root", quiet=True
        )
        if os.path.exists(
            atf.properties["cluster"].statesaveloc + atf.properties["test_name"]
        ):
            atf.run_command(
                f"mv {atf.properties['cluster'].statesaveloc+atf.properties['test_name']} {atf.properties['cluster'].statesaveloc}",
                user="root",
                quiet=True,
            )

    # Save logs dir for the test and restore the original
    atf.run_command(
        f"rsync -a --sparse --delete {atf.properties['slurm-logs-dir']}/ {atf.properties['slurm-logs-dir']}_{atf.properties['test_name']}/",
        user="root",
        quiet=True,
    )
    atf.run_command(
        f"rsync -a --sparse --delete {atf.properties['slurm-logs-dir']}.orig/ {atf.properties['slurm-logs-dir']}/",
        user="root",
        quiet=True,
    )
    atf.run_command(
        f"rm -rf {atf.properties['slurm-logs-dir']}.orig",
        user="root",
        quiet=True,
    )

    # Save also the logs of the other clusters of a multi-cluster setup, as
    # their var-dir clones are removed below
    for cluster in atf.properties["all-clusters"][1:]:
        atf.run_command(
            f"rsync -a --sparse {cluster.var_dir}/log/ {atf.properties['slurm-logs-dir']}_{atf.properties['test_name']}/cls{cluster.number}/",
            user="root",
            quiet=True,
        )

    # Restore SysConfigDir
    for _ in atf.foreach_cluster():
        atf.run_command(
            f"rm -rf {atf.properties['cluster'].config_dir}", user="root", quiet=True
        )
        if os.path.exists(
            atf.properties["cluster"].config_dir + atf.properties["test_name"]
        ):
            atf.run_command(
                f"mv {atf.properties['cluster'].config_dir+atf.properties['test_name']} {atf.properties['cluster'].config_dir}",
                user="root",
                quiet=True,
            )
        elif atf.properties["cluster"].number == 1:
            # The other clusters of a multi-cluster setup have no backup, as
            # they are cloned from the first one by the test module
            logging.warning(
                "SysConfDir backup doesn't exists, but it should be created in the module_setup fixture."
            )

    # Remove Nodes directories:
    if "nodes" not in atf.properties:
        atf.properties["nodes"] = ["node0"]
    for _ in atf.foreach_cluster():
        for node_name in atf.properties["nodes"]:
            spool_dir = atf.properties["cluster"].spool_dir.replace("%n", node_name)
            tmpfs_dir = atf.properties["cluster"].tmpfs.replace("%n", node_name)
            atf.run_command(f"sudo rm -rf {spool_dir}", quiet=True)
            atf.run_command(f"sudo rm -rf {tmpfs_dir}", quiet=True)

    # Remove the multi-cluster clones of the prefix and the var-dir
    for cluster in atf.properties["all-clusters"][1:]:
        atf.run_command(f"sudo rm -rf {cluster.prefix} {cluster.var_dir}", quiet=True)

    # Only the directories atf.start_slurmd() itself created
    for path in atf.properties["slurmd-dirs-created"]:
        atf.run_command(f"sudo rm -rf {path}", quiet=True)

    # Restore upgrade setup
    if atf.properties.get("forced_upgrade_setup"):
        logging.debug("Restoring upgrade setup...")
        upgrade_sbin = f"{atf.module_tmp_path}/upgrade-sbin"
        upgrade_bin = f"{atf.module_tmp_path}/upgrade-bin"
        if not os.path.exists(upgrade_sbin) or not os.path.exists(upgrade_bin):
            failures.append(
                f"Can't restore upgrade setup, {upgrade_sbin} or "
                f"{upgrade_bin} doesn't exist."
            )
        else:
            for cmd in (
                f"sudo rm -rf {atf.properties['cluster'].sbin_dir} {atf.properties['cluster'].bin_dir}",
                f"sudo mv {upgrade_sbin} {atf.properties['cluster'].sbin_dir}",
                f"sudo mv {upgrade_bin} {atf.properties['cluster'].bin_dir}",
            ):
                result = atf.run_command(cmd, quiet=True)
                if result["exit_code"] != 0:
                    failures.append(
                        f"Failed to restore upgrade setup with '{cmd}': "
                        f"{result['stderr'] or result['stdout']}"
                    )

    # Remove the environment modules of the multi-cluster clones
    if atf.properties.get("cls-modulefiles-dir"):
        shutil.rmtree(atf.properties.pop("cls-modulefiles-dir"), ignore_errors=True)

    # Leave the properties and SLURM_CONF pointing to cluster 1, as the
    # multi-cluster loops above leave them pointing to deleted dirs.
    atf.select_cluster(1)
    os.environ.clear()
    os.environ.update(atf.properties["orig-environment"])

    return failures


@pytest.fixture(scope="function", autouse=True)
def function_setup(request, monkeypatch, tmp_path):
    # Log function docstring (test description) if present
    if request.function.__doc__ is not None:
        logging.info(request.function.__doc__)

    # Start each test inside the tmp_path
    update_tmp_path_exec_permissions(tmp_path)
    monkeypatch.chdir(tmp_path)

    yield

    # Every test starts and ends on cluster 1, whatever it did to the selection
    atf.select_cluster(1)

    if atf.properties["auto-config"]:
        if atf.properties["slurm-started"] is True:
            for _ in atf.foreach_cluster():
                atf.cancel_all_jobs(quiet=True)
    else:
        atf.cancel_jobs(atf.properties["submitted-jobs"])


@pytest.fixture(scope="class", autouse=True)
def class_setup(request):
    # Log class docstring (test description) if present
    if request.cls.__doc__ is not None:
        logging.info(request.cls.__doc__)


#
# Module timeout (--sqa-module-timeout, used by SQA).
#
# Each test module must run within the timeout. It's checked once each test is
# torn down (see pytest_runtest_makereport): if the module already took longer,
# that teardown fails with known_issues.MODULE_TIMEOUT, so known_issues can
# explain why the module was too slow with the evidence in the logs. The rest of
# the tests of the module are skipped without running any fixture, so the
# module is still torn down as usual, with its report. The next modules run
# normally, each one with its own timeout.
#
# The SIGINT that SQA sends when a test runs for too long is handled as a module
# timeout too: the setup or the call of the test running fails with it, or else
# the next test does, and the rest are skipped. A teardown running is not
# interrupted, so the module can still be cleaned up. Then pytest ends with all
# the reports. A second SIGINT interrupts pytest as usual.
#
MODULE_TIMEOUT_PLUGIN = "atf-module-timeout"


class ModuleTimeout:
    def __init__(self, timeout):
        self.timeout = timeout
        self.module = None
        self.deadline = None
        # Of the current module
        self.timed_out = False
        self.reported = False
        # A SIGINT was received: no more tests will be run
        self.interrupted = False
        # The setup or the call of a test is running
        self.interruptible = False
        signal.signal(signal.SIGINT, self._on_sigint)

    def _reason(self):
        if self.interrupted:
            return f"{known_issues.MODULE_TIMEOUT}SIGINT received"
        return f"{known_issues.MODULE_TIMEOUT}{self.timeout}s"

    def _on_sigint(self, signum, frame):
        if self.interrupted:
            signal.signal(signal.SIGINT, signal.default_int_handler)
            raise KeyboardInterrupt
        logging.warning("SIGINT received, handling it as a module timeout")
        self.interrupted = True
        self.timed_out = True
        if self.interruptible:
            self.reported = True
            pytest.fail(self._reason())

    def teardown_failure(self):
        """Return the module timeout failure for the teardown just done, if it
        hasn't been reported yet."""
        if self.reported or (not self.timed_out and time.time() < self.deadline):
            return None
        self.timed_out = True
        self.reported = True
        return self._reason()

    # Before any other setup, mainly the fixtures one of pytest runner
    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item):
        module = item.nodeid.split("::")[0]
        if module != self.module:
            self.module = module
            self.deadline = time.time() + self.timeout
            # After a SIGINT the next modules are not run, but didn't time out
            self.timed_out = self.interrupted
            self.reported = self.interrupted
        if self.timed_out:
            if not self.reported:
                self.reported = True
                pytest.fail(f"{self._reason()}, {item.nodeid} not started")
            pytest.skip(f"Not run, {self._reason()}")
        self.interruptible = True

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_call(self, item):
        self.interruptible = True

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_teardown(self, item):
        self.interruptible = False

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_makereport(self, item, call):
        self.interruptible = False


def pytest_configure(config):
    timeout = config.getoption("sqa_module_timeout")
    if timeout:
        config.pluginmanager.register(ModuleTimeout(timeout), MODULE_TIMEOUT_PLUGIN)


#
# If the session is stopped before the end of the module, e.g. by a keyboard
# interrupt (SIGINT) or by a final cleanup failure, the module is torn down at
# the end of the session (in the pytest_sessionfinish of pytest runner), without
# any teardown report, so pytest_runtest_makereport
# doesn't run the final_cleanup(). Run it here to not leave a dirty setup for
# the next test modules.
#
@pytest.hookimpl(hookwrapper=True)
def pytest_sessionfinish(session):
    yield
    cleanup_failures = final_cleanup()
    if cleanup_failures:
        logging.error(f"Final cleanup failed: {'; '.join(cleanup_failures)}")


@pytest.fixture
def dynamic_slurmds():
    """Start dynamic-normal slurmds (``slurmd -Z``) and stop them at teardown.

    Yields a callable ``(node_name, extra_conf, wait_usable)`` that starts one
    dynamic slurmd and returns its node name, for convenient assignment. Every
    node started through it is stopped and deleted from the controller when the
    test ends, so the next test starts from a cluster without them. Jobs are
    cancelled first, so tests need not cancel their own.
    """

    started = []

    def _start(node_name, extra_conf="", wait_usable=True):
        # Record the node first, so a start that fails is still cleaned up.
        if node_name not in started:
            started.append(node_name)
        atf.start_dynamic_slurmd(
            node_name,
            extra_conf=extra_conf,
            wait_for_usable=wait_usable,
        )
        return node_name

    yield _start

    # A node with a job still on it cannot be deleted, and stopping its
    # slurmd first would leave the job stuck completing. Not fatal, so the
    # slurmds are still stopped and the test's own failure is not masked.
    if started:
        atf.cancel_all_jobs(quiet=True)
    for node_name in started:
        atf.stop_slurmd(node_name)
        atf.delete_node(node_name)


@pytest.fixture(scope="module")
def taskget(module_setup):
    """
    Create the taskget program from the taskget.c in scripts directory.
    Returns its bin path.
    """

    atf.require_tool("gcc")

    src_path = atf.properties["testsuite_scripts_dir"] + "/taskget.c"
    bin_path = os.getcwd() + "/taskget"

    atf.run_command(f"gcc -o {bin_path} {src_path}", fatal=True)

    yield bin_path

    atf.run_command(f"rm -f {bin_path}", fatal=True)


@pytest.fixture(scope="module")
def numaget(module_setup):
    """
    Create the numaget program from the numaget.c in scripts directory.
    Returns its bin path, or skips if libnuma is unavailable.
    """

    atf.require_tool("gcc")

    probe = (
        "#include <numa.h>\n"
        "#if !defined(LIBNUMA_API_VERSION) || (LIBNUMA_API_VERSION < 2)\n"
        '#error "libnuma API version 2 or higher is required."\n'
        "#endif\n"
        "int main(void) { return 0; }\n"
    )
    exit_status = atf.run_command_exit(
        f"printf '%s' '{probe}' | gcc -x c - -lnuma -o /dev/null",
        quiet=True,
    )
    if exit_status != 0:
        pytest.skip("libnuma unavailable, cannot test with numaget")

    src_path = atf.properties["testsuite_scripts_dir"] + "/numaget.c"
    bin_path = os.getcwd() + "/numaget"
    atf.run_command(f"gcc {src_path} -lnuma -o {bin_path}", fatal=True)

    yield bin_path

    atf.run_command(f"rm -f {bin_path}", fatal=True)


@pytest.fixture(scope="module")
def mpi_program(request, module_setup):
    """Create an MPI program from a .c file in the scripts directory.
    Returns the bin path of the compiled program.

    By default compiles mpi_program.c. Use indirect parametrize to select
    a different source file:
        @pytest.mark.parametrize("mpi_program", ["mpi_signal_test"], indirect=True)
    """

    # Check for MPI setup
    atf.require_mpi("pmix", "mpicc")

    name = getattr(request, "param", "mpi_program")
    src_path = atf.properties["testsuite_scripts_dir"] + f"/{name}.c"
    bin_path = os.getcwd() + f"/{name}"

    # Compile the MPI program
    atf.run_command(f"mpicc -g -o {bin_path} {src_path}", fatal=True)

    yield bin_path

    # TODO: Issue 51381: mpi_program may crash and we want the bt.
    #       Uncomment the rm command once it's fixed.
    # atf.run_command(f"rm -f {bin_path}", fatal=True)


@pytest.fixture(scope="module")
def use_memory_program(module_setup):
    """
    Returns the bin path of a program that allocates a certain amount of MB for some seconds.
    """

    atf.require_tool("python3")

    src_path = atf.properties["testsuite_scripts_dir"] + "/use_memory_program.py"
    bin_path = os.getcwd() + "/use_memory_program.py"

    # Ensure x permissions
    atf.run_command(f"cp {src_path} {bin_path}")
    atf.run_command(f"chmod a+x {bin_path}")

    yield bin_path

    atf.run_command(f"rm -f {bin_path}", fatal=True)


@pytest.fixture(scope="module")
def printenv(module_setup):
    """
    Returns the bin path of a program that emulates printenv in a JSON format.
    """

    atf.require_tool("python3")

    src_path = atf.properties["testsuite_scripts_dir"] + "/printenv.py"
    bin_path = os.getcwd() + "/printenv.py"

    # Ensure x permissions
    atf.run_command(f"cp {src_path} {bin_path}")
    atf.run_command(f"chmod a+x {bin_path}")

    yield bin_path

    atf.run_command(f"rm -f {bin_path}", fatal=True)


@pytest.fixture(scope="module")
def adopt_pid(module_setup):
    """
    Builds the client that asks the extern step of a job to adopt a pid, as
    pam_slurm_adopt does, and returns its path.

    Usage: adopt_pid <job_id> <node_name> <pid>. It must run as root and prints
    "RC=<n>" with the reply of slurmstepd.
    """

    src_path = atf.properties["testsuite_scripts_dir"] + "/adopt_pid.c"
    bin_path = os.getcwd() + "/adopt_pid"
    atf.compile_against_libslurm(src_path, bin_path, full=True, fatal=True)

    yield bin_path

    atf.run_command(f"rm -f {bin_path}", fatal=True)


@pytest.fixture(scope="module")
def spank_tmp(module_setup):
    """
    Creates the temporary directory used by SPANK_HOOK_CREATE_FILE and returns
    its path. Tests that need the path request this fixture directly; tests
    that don't care get the directory as a side effect of spank_plugin.
    """

    tmp_spank = "/tmp/spank"
    atf.run_command(f"mkdir -p {tmp_spank}", fatal=True)

    yield tmp_spank

    atf.run_command(f"rm -rf {tmp_spank}", fatal=True)


@pytest.fixture(scope="module")
def spank_plugin(module_setup, spank_tmp):
    """
    Compiles spank_plugin.so — a generic SPANK plugin for testing.

    Capabilities are activated by environment variables:
      SPANK_FAIL_TEST_FUNC / SPANK_FAIL_TEST_CTXT / SPANK_FAIL_TEST_MODE
        -- failure injection (see test_147_2, test_147_3)
      SPANK_HOOK_CREATE_FILE
        -- append "job_id=<id> rc=<rc>" to {SPANK_TMP_DIR}/{hookname}_{context}_log
           for each hook that runs (see test_147_1, test_147_3)
      SPANK_HOOK_LOG_JOB_INFO
        -- boolean; slurm_spank_task_init logs spank_get_item() and
           slurm_load_job() output to SPANK_TMP_DIR/spank_job_info.log (see test_147_4)
      SPANK_HOOK_LOG_RESTART_COUNT
        -- boolean; slurm_spank_task_init logs S_SLURM_RESTART_COUNT to
           SPANK_TMP_DIR/spank_restart_count.log (see test_147_6)

    Returns the bin path of the compiled .so.
    """

    # The plugin uses ESPANK_NODE_FAILURE, so it needs to compile against 25.05+.
    # It also needs to be built against the same version of slurmd and submit
    # clients like sbatch.
    new_prefixes = False
    if not atf.is_upgrade_setup():
        atf.require_version((25, 5), "config.h")
    else:
        slurmd_version = atf.get_version("sbin/slurmd")
        sbatch_version = atf.get_version("bin/sbatch")

        if slurmd_version != sbatch_version:
            pytest.skip(
                f"We need to build SPANK against Slurm version of submit clients as "
                f"sbatch {sbatch_version} and slurmd {slurmd_version}, but they differ."
            )

        if slurmd_version < (25, 5):
            pytest.skip(
                f"This SPANK plugin needs a Slurm 25.05+, but slurmd version is {slurmd_version}"
            )

        if (
            atf.get_version("config.h", slurm_prefix=atf.properties["new-build-prefix"])
            == slurmd_version
        ):
            new_prefixes = True
        elif (
            not atf.get_version(
                "config.h", slurm_prefix=atf.properties["old-build-prefix"]
            )
            == slurmd_version
        ):
            # This should never happen, slurmd should be one of those versions
            pytest.fail(
                f"Unable to find build dir to match slurmd version {slurmd_version}"
            )

    src_path = atf.properties["testsuite_scripts_dir"] + "/spank_plugin.c"
    bin_path = os.getcwd() + "/spank_plugin.so"

    atf.compile_against_libslurm(
        src_path,
        bin_path,
        build_args=f"-DSPANK_TMP_DIR='\"{spank_tmp}\"'",
        full=True,
        shared=True,
        new_prefixes=new_prefixes,
    )

    yield bin_path

    atf.run_command(f"rm -f {bin_path}", fatal=True)


@pytest.fixture(autouse=True)
def spank_tmp_clean(request):
    """Clear SPANK_TMP_DIR contents before/after each test that uses spank_tmp.

    Autouse guard: no-op when spank_tmp is not active, so tests that don't use
    the SPANK plugin don't pay the cost and don't need to opt in explicitly.
    """
    if "spank_tmp" not in request.fixturenames:
        yield
        return
    spank_tmp = request.getfixturevalue("spank_tmp")
    atf.run_command(f"rm -rf {spank_tmp}/*", fatal=False)
    yield
    atf.run_command(f"rm -rf {spank_tmp}/*", fatal=False)


@pytest.fixture(scope="module")
def sql_statement_repeat(module_setup):
    """Loads statement_repeat sql procedure.

    This function may only be used in auto-config mode and only needs to be
    called once to load the statement_repeat() sql procedure that may be called
    as part of an sql query. See usage and examples below.

    Args:
        None

    Returns:
        mysql_command_base - string filled in with mysql command basic options
                             to be used when running the mysql command
    """

    if not atf.properties["auto-config"]:
        return

    mysql_path = shutil.which("mysql")
    if mysql_path is None:
        pytest.fail(
            "Unable to load statement_repeat sql procedure. mysql was not found in your path"
        )

    """
    Usage:

    statement_repeat(stmt_str, seq_start, seq_end, step, use_trans)

    Execute statement(s) in stmt_str repeatedly at the sql server level to avoid
    repeatedly sending statements from the client.

    Arguments:

    stmt_str  - A single sql statement or multiple ones separated by a semicolon
                to be repeatedly executed.

                Content of each statement in stmt_str is limited to what is
                allowed by the "prepare" statement.

                Note that a simple split on this character is done so care must
                be taken when using it to avoid inadvertently
                splitting the string. One
                way would be to create a procedure containing the desired
                statements and then call statement_repeat() with a single
                statement calling that procedure. See Performance Considerations
                (below).

    seq_start - Starting sequence value. If specified as NULL, 1 will be used.

                The sequence value is accessible to statements in the user
                variable @seq. stmt_str will be repeated N times where
                N=floor(abs(seq_start-seq_end)/step)+1. If nstart > nstop,
                sequence will be decreasing.

    seq_end   - Ending sequence value. If specified as NULL, 1 will be used.

                Actual ending sequence value may be less than seq_end if
                step > 1.

    step      - Sequence step value. If specified as NULL, 1 will be used.
                If step < 0, it will be set to its absolute value to avoid
                an infinite loop.

    use_trans - Execute statement(s) in stmt_str within a single transaction.
                Use NULL or non-zero for true, 0 for false. Generally, a single
                transaction will be faster but may not be desired when bench-
                marking statements (and autocommit is ON).


    User variables visible to statements in stmt_str as set in the procedure:

    @now      - Current timestamp (seconds since epoch) at start of procedure.
    @seq      - Sequence number (between seq_start and seq_end).
    @stmt     - Statement string being executed.

    Note that any user variables set outside the procedure are visible to the
    statements.

    This procedure was inspired my MariaDB's sequence engine which is not
    available in MySQL.


    Performance Considerations:

    When one statement is given in stmt_str, "prepare" is run once then the
    prepared statement is executed N times.

    When multiple statements are given, "prepare" and "execute" are each run once
    per statement and this is repeated N times.


    Examples:

    Decreasing sequence from 5 down to 1 using step 2 in a single transaction:
     call statement_repeat('select @seq+5', 5, 1, 2, 1);

    Run statement 10 times in a single transaction:
     call statement_repeat('select unix_timestamp()', 10, null, null, null);

    Increasing sequence from 1 up to 3 using step 1 not grouped in a
    transaction:
     call statement_repeat('select @seq as \'sequence number\',@now as timestamp,@stmt as statement', 1, 3, 1, 0);

    Populate Slurm user table with 500 users named user1..user500 in a single transaction:
     call statement_repeat('insert into user_table (creation_time,name) values (@now, concat(\'user\', @seq))', 1, 500, 1, 1)

    Populate Slurm job table with 10000 jobs in a single transaction:
     call statement_repeat('insert into mycluster_job_table (cpus_req,job_name,id_assoc,id_job,id_resv,id_wckey,id_user,id_group,het_job_id,het_job_offset,state_reason_prev,nodes_alloc,`partition`,priority,state,time_end,env_hash_inx,script_hash_inx) values (0,concat(\'job\', @seq),0,@seq,0,0,0,0,0,0,0,0,\'\',0,0,@now,@seq,@seq)', 1, 10000, 1, 1)
    """

    statement_repeat_sql = """
        delimiter //
        drop procedure if exists statement_repeat //
        create procedure statement_repeat(stmt_str text, seq_start bigint, seq_end bigint, step bigint, use_trans int)
        begin
          declare counter bigint;
          declare incr bigint;
          declare max bigint;
          declare multi int default 0;
          declare pos int;
          declare rem_str text;

          -- ensure sane values
          set seq_start = ifnull(seq_start, 1);
          set counter = seq_start;
          set seq_end = ifnull(seq_end, 1);
          set max = seq_end;
          set step = abs(ifnull(step, 1));
          set incr = step;

          -- user variables visible to statement(s) in stmt_str
          set @now = unix_timestamp();
          set @seq = seq_start;
          set @stmt = stmt_str;

          -- adjust for descending sequence
          if seq_start > seq_end then
            set counter = seq_end;
            set max = seq_start;
            set step = -step;
          end if;

          -- see if we were given multiple statements
          --  they will be tokenized and prepared later
          set multi = locate(';', @stmt);
          if not multi then
            -- have single statement so prepare it once
            prepare tmp_stmt from @stmt;
          end if;

          if use_trans is NULL or use_trans then
            start transaction;
          end if;
          while counter <= max do
            if multi then
              -- tokenize multi-statement string
              set rem_str = stmt_str;
              repeat
                set pos = locate(';', rem_str);
                if pos then
                  set @stmt = substring(rem_str, 1, pos - 1);
                  set rem_str = substring(rem_str, pos + 1);
                else
                  -- last token
                  set @stmt = rem_str;
                  set rem_str = '';
                end if;

                prepare tmp_stmt from @stmt;
                execute tmp_stmt;
              until rem_str = '' end repeat;
            else
              execute tmp_stmt;
            end if;

            set @seq = @seq + step;
            set counter = counter + incr;
          end while;
          if use_trans is NULL or use_trans then
            commit;
          end if;

          deallocate prepare tmp_stmt;
        end //
    """

    slurmdbd_dict = atf.get_config(live=False, source="slurmdbd", quiet=True)
    database_host, database_port, database_name, database_user, database_password = (
        slurmdbd_dict.get(key)
        for key in [
            "StorageHost",
            "StoragePort",
            "StorageLoc",
            "StorageUser",
            "StoragePass",
        ]
    )

    mysql_options = ""
    if database_host:
        mysql_options += f" -h {database_host}"
    if database_port:
        mysql_options += f" -P {database_port}"
    if database_user:
        mysql_options += f" -u {database_user}"
    else:
        mysql_options += f" -u {atf.properties['slurm-user']}"
    if database_password:
        mysql_options += f" -p {database_password}"
    if not database_name:
        database_name = "slurm_acct_db"
    mysql_options += f" -D {database_name}"

    mysql_command_base = f"{mysql_path}{mysql_options}"
    mysql_command = f'{mysql_command_base} -e "{statement_repeat_sql}"'
    if atf.run_command_exit(mysql_command, quiet=True) != 0:
        logging.debug(f"Slurm accounting database ({database_name}) is not present")

    return mysql_command_base


def pytest_generate_tests(metafunc):
    """Parametrizes the data_parser fixture, see data_parser().

    The data_parsers that are older than the min_data_parser mark of the test
    get a skip mark. So they skip before any fixture is set up, e.g. without
    the job cleanup of function_setup().
    """
    if "data_parser" not in metafunc.fixturenames:
        return

    marker = metafunc.definition.get_closest_marker("min_data_parser")
    params = []
    for name in atf.get_supported_data_parsers():
        marks = []
        if marker and int(name.split(".")[-1]) < marker.args[0]:
            reason = marker.kwargs.get("reason", marker.args[-1])
            marks.append(pytest.mark.skip(reason=reason))
        params.append(pytest.param(name, marks=marks, id=name))
    metafunc.parametrize("data_parser", params, indirect=True)


@pytest.fixture
def data_parser(request):
    """Returns the atf.OpenapiDataParser of one data_parser version.

    A test that requests it runs once for each data_parser that slurmrestd
    supports, see atf.get_supported_data_parsers(), with the data_parser name
    as its test id. The module setup must start slurmrestd with all of them,
    and run atf.require_openapi_generator() to use the generated OpenAPI
    client.

    Mark a test with min_data_parser(number, reason) to skip it for the
    data_parsers older than v0.0.<number>. These skip before any fixture is
    set up, see pytest_generate_tests().

    The OpenAPI client is generated for all the data_parsers at once, and the
    generator reuses the models of identical nested objects that the specs
    don't name (e.g. the "partition" of a partition_info) across data_parsers.
    So pass these nested objects as dicts, and only use the named schemas
    through data_parser.models. Pass the NO_VAL structs as dicts too to test
    v0.0.40, as it names them without the "Struct" suffix.
    """
    parser = atf.openapi_data_parser(request.param)

    # Testing all the data_parsers takes longer than the lifespan of the
    # auth/jwt token, so get a new one for each test
    atf.setup_slurmrestd_headers()
    if "openapi_config" in atf.properties:
        atf.properties["openapi_config"].access_token = atf.properties[
            "slurmrestd-headers"
        ]["X-SLURM-USER-TOKEN"]

    return parser


@pytest.fixture(scope="module")
def openapi_spec(request, module_setup):
    """
    Returns the given version of the OpenAPI specs saved in testsuite_data_dir
    """
    openapi_specs = None
    version = request.param
    json_file = f"{atf.properties['testsuite_data_dir']}/openapi_specs/openapi_spec_v{version}.json"
    with open(json_file, "r") as f:
        openapi_specs = json.load(f)
        f.close()
    if openapi_specs is None:
        pytest.fail(f"Error parsing OpenAPI specs from: {json_file}")

    yield openapi_specs


@pytest.fixture(scope="module")
def prio_multifactor(module_setup):
    """
    Compiles the prio_multifactor.c in scripts directory.
    Returns the bin path of it.
    """

    # Check for compiler
    atf.require_tool("gcc")

    # Use the external C source file
    src_path = atf.properties["testsuite_scripts_dir"] + "/prio_multifactor.c"
    bin_path = os.getcwd() + "/prio_multifactor"

    # Compile the program
    atf.compile_against_libslurm(
        src_path,
        bin_path,
        full=True,
        build_args=f"-ldl -lm -export-dynamic {atf.properties['slurm-build-dir']}/src/slurmctld/locks.o {atf.properties['slurm-build-dir']}/src/sshare/process.o",
        fatal=True,
    )

    yield bin_path

    atf.run_command(f"rm -f {bin_path}", fatal=True)
