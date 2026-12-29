## Changes in 25.11.10

* Fix slurmctld deadlock when a user who is not an operator runs "scancel --ctld" on another user's job with no accounting storage. CVE-2026-147771.
* Reject --mail-user values that the mail program could treat as an option, a file, or a command.
* Make smail pass the mail recipient to the mail program without shell word splitting or file name expansion. CVE-2026-142536.
* Prevent users who are not operators from renaming themselves. CVE-2026-142539.
* Fix possible crash on corrupt association or QOS usage data. CVE-2026-137133.
* Fix possible slurmdbd crash on a malformed persistent connection request. CVE-2026-147770.
* Fix slurmd accepting a task launch credential from a user other than the user the credential was issued to.
* Fix any user being able to get another user's job requeued or killed, and its node drained, with a task launch request. CVE-2026-137132.
* Fix any user being able to clear the slurmctld host and port that a cluster has registered in the database. CVE-2026-147766.
* Fix slurmdbd unpacking a message from a client that has not sent persist init.
* Reject a request whose header carries a response list before unpacking it.
* Fix slurmd forwarding an RPC to other nodes before checking its credential.
* Fix slurmctld, slurmdbd, slurmd and client commands unpacking a request sent without a credential.
* slurmdbd - Fix SQL injection through the WCKey name of a job submitted by a user with no default WCKey. CVE-2026-142537.
* slurmdbd - Fix SQL injection through a WCKey name when it is set as a user's default WCKey, which any user can do for their own. CVE-2026-142538.
* slurmdbd - Refuse account, user and partition names that contain quotes or backslashes when adding accounts and associations. Existing names with these characters can't be used in new associations. CVE-2026-137134.
* slurmctld - Fix a possible out-of-bounds write when a job's requested QOS list is changed. CVE-2026-147767.
* Fix PrivateData job visibility under mcs/account to follow the new account after a pending job account change. CVE-2026-142530.
* Fix privilege escalation in OCI containers via TOCTOU in creating and cleaning up user directories or via running query commands as root instead of as the job user. Each OCI query, kill, and delete command run during cleanup is now killed after 10 seconds. CVE-2026-137130.
* Fix srun failing to launch steps on nodes running an older Slurm version during a rolling upgrade.
* Fix jobs submitted or resized on 24.05 while slurmdbd was down becoming runaway jobs after an upgrade.

## Changes in 25.11.9

* slurmrestd - Fix out of bounds read when two `-d` arguments name the same data_parser version, such as `-d latest,v0.0.46`.
* runtime/oci - Fix commands failing or being mis-parsed by the shell when an argument contains a single quote.
* slurmd - Fix heap corruption and possible crash when a forwarded RPC fails to unpack while forwarding to unresponsive nodes.
* slurmctld - Avoid sending redundant accounting updates for requeued array tasks waiting on the array task limit, which could flood slurmdbd with DBD_JOB_START messages.
* Fix slurmstepd crash on a job step create in an array task when stepmgr is enabled.

## Changes in 25.11.8

* Allow FLEX+MAGNETIC reservations to pick up jobs that extend beyond the reservation's end time.
* Fix slurmctld segfault when QOS-based SUSPEND preemption occurs on a partition with OverSubscribe=YES.
* slurmctld - Fix double-free when a job partition, QOS, or account update request fails for a job in a reservation.
* Fix memory leak in slurmd and slurmstepd when unpacking a job credential.
* Fix possible slurmstepd crash on invalid step socket requests. CVE-2026-65168.
* Fix sbcast shared objects skipping credential verification. CVE-2026-65107.
* Fix possible slurmd crash on invalid sbcast filenames. CVE-2026-65107.
* Fix a slurmstepd stack overflow when a job environment contains an oversized SPANK option variable. CVE-2026-65108.
* Fix slurmstepd removing files outside the container spool directory when cleaning up an OCI container. CVE-2026-65109.
* Fix slurmstepd leaving OCI container spool directories behind when ContainerPath contains a task id pattern. CVE-2026-65109.
* Fix heap over-read when unpacking a malformed forward data RPC in slurmd. CVE-2026-65138.
* Fix a slurmd crash when handling a malformed forward data RPC with a missing socket address. CVE-2026-65138.
* Reject cluster names containing characters that are unsafe to use in an accounting database query. CVE-2026-65139.
* Reject unsafe cluster names on the accounting usage, add and runaway job paths. CVE-2026-65139.
* Reject unsafe cluster names when opening a connection to the slurmdbd. CVE-2026-65139.
* Reject non-numeric id values in accounting database queries. CVE-2026-65139.
* Fix a privilege escalation where an operator could alter Administrator accounts through the accounting database. CVE-2026-65140.
* Fix node count of a job step using arbitrary distribution. CVE-2026-65165.
* Reject a hostlist function in the node list of a job step using arbitrary distribution. CVE-2026-65165.
* Reject a job step whose arbitrary node list disagrees with its node count. CVE-2026-65165.

## Changes in 25.11.7

* slurmctld - return 303 See Other from GET /metrics/* when in backup standby, pointing to the configured primary controller
* Prevent the slurmctld's background thread from waiting on the purge files thread while holding the job and node write locks.
* Prevent slurmctld crash when a HetJob component fails to start.
* Requeue --no-requeue jobs when powering-up nodes are drained and requeue_on_resume_failure SchedulerParameter is set.
* Fix JobAccountGather failing on glibc 2.43+ due to a sscanf() %Nc behavior change.
* Fix sdiag RPC-by-user and RPC-by-type output for a full user stats table.
* Fix a regression in slurm 25.05 that caused requeued jobs to lose their license/HRES requests, which results in Slurm allowing the job to run without having sufficient licenses/HRES.
* Fix slurmctld crash and shutdown/reconfigure deadlock caused by accounting_storage callers racing the plugin teardown.
* Fixed a crash caused by a race condition in the mysql code caused by checking the connection before it was safely locked.
* accounting_storage/slurmdbd - Fix slurmctld performance regression caused by unnecessary lock contention when packing a message to the slurmdbd agent.
* Fix warning in shtml2html.py when using Python 3.14+
* Fix runtime-added assoc/wckey uid NO_VAL under use_client_ids.
* Fix potential crash when reconfiguring with auth/slurm.
* slurmctld - Prevent segfaulting from dereferencing stale QOS, association, or user pointers after updating the assoc_mgr.
* Fix memory leak in slurmstepd's PMIx startup.
* Fix pmix jobs failing on startup when requesting a large number of tasks.
* Make --test-only evaluate multi-partition jobs against the candidate partition being tested.
* Prevent slurmctld from crashing with a divide-by-zero when --test-only uses an empty partition before a usable one.
* Fix slurmctld crashing when using job arrays that request mode 3 HRES.

## Changes in 25.11.6

* scontrol - Allow updating InstanceId for batches of nodes as is possible for updating NodeAddr and NodeHosts.
* scontrol - Allow updating InstanceType for batches of nodes as is possible for updating NodeAddr and NodeHosts.
* Fix problem when using sacctmgr to remove a default account for a user when more than one is set.
* Fix sacctmgr silently ignoring trailing characters in numeric options.
* Fix sbcast with auth/slurm when user doesn't exist on slurmctld.
* Fix stepmgr crash with using sbcast with auth/slurm.
* Fix memory leak in stepmgr stepd.
* Reject untrusted REQUEST_COMPLETE_PROLOG.
* Fix jobs getting stuck in COMPLETING state when PrologFlags=RunInJob is configured by passing EpilogMsgTime to slurmstepd.
* Fix external nodes incorrectly marked as not responding after state transitions such as drain/undrain or resume.
* slurmstepd - Prevent crash when UnkillableStepTimeout is reached and Slurm is configured with --enable-memory-leak-debug.
* slurmctld - Fix possible hang during reconfigure due to slow client I/O due to timeout not being enforced.
* slurmctld - Fix possible hang during shutdown due to slow client I/O due to timeout not being enforced.
* slurmctld - Avoid race condition during shutdown that could cause a crash while attempting to read from a connection.
* Fix parsing issue for GRES resources that contain a hyphen ("-") in their name when using sacctmgr.
* Ensure that a request for zero licenses does not prevent a job from running when all licenses are in-use or reserved.
* slurmctld - Fix crash on startup due to race condition when I/O is processed before the connection (conn) plugin finishes initialization.
* slurmdbd - Fix crash from race condition during shutdown when a persistent connection closes its database connection after the accounting_storage plugin has already unloaded.
* slurmrestd - Fixed memory leak resulting from specifying an empty node_list in the request body of the following endpoints: 'POST /slurm/v0.0.4[3-5]/reservation' 'POST /slurm/v0.0.4[3-5]/reservations'
* Prevent deadlock when replacing nodes in reservations.
* Fix slow scheduling for multi-segment jobs with topology/block when blocks have fewer available nodes than the requested segment size.
* serializer/url-encoded - Allow non-NULL terminated strings to be passed to serialize_p_string_to_data().
* serializer/yaml - Prevent fataling if the size of a yaml configuration file is a multiple of 4096 bytes.
* Fix archive dump jobs "No records archived...but some found"
* Fix gcc-16 build errors.
* Fix slurmstepd crash in jobacctinfo_aggregate() handling when SlurmctldParameters=enable_stepmgr and JobAcctGatherType=jobacct_gather/none are set.
* Fix slurmd >= 25.05 crash on HetJob step launches from srun <= 24.11.
* Set the in-memory QOS priority to 0 after INFINITY is handled by slurmdbd.
* Do not allocate maintenance nodes to new reservations.
* slurmd - fix a potential crash during message forwarding
* Fix out-of-bounds array errors by resizing leaf_usage when tres_cnt changes.
* All features will be tested before jobs are preempted.
* slurmstepd - when a node fails on which the batch step is running, don't deallocate the batch step until after the job completes or is requeued.

## Changes in 25.11.5

* slurmctld - Prevent crash when deleting the only node in the cluster which also belongs to an inactive reservation.
* Fix assoc corruption on account add race condition.
* slurmctld - Re-enforce accounting policy limits when updating a job's QOS/assoc/partition.
* Prevent double call to requeue logic when PrologSlurmctld fails leading to extra records in database.
* Fix backfill to honor partition OverSubscribe=EXCLUSIVE
* stepmgr - Avoid leaking MPI ports when jobs that use the stepmgr are allocated nonconsecutive ports.
* Fix always showing 0 for slurm_cpus_alloc, slurm_nodes_alloc and slurm_memory_alloc in the metrics/jobs endpoint.
* Fix BPF token support compilation on systems with glibc >= 2.36 by using <sys/mount.h> where available instead of <linux/mount.h>.
* Fix a regression in 25.11.0 that could cause bounded hang after hitting conmgr_max_connections.
* Fix Insufficient Size error in NVML library call for long gpu names.
* slurmctld - Correct race condition during reconfigure and creating new cluster in slurmdbd that could cause both daemons to deadlock.
* slurmctld - Reject all job submissions as reserved user or group nobody(99).
* sbatch,srun,salloc - Reject arg --uid=99.
* sbatch,srun,salloc - Reject arg --gid=99.
* Jobs that complete quickly will not be marked as runaway.
* Correctly identify whether a job is in the DB.
* slurmctld - Avoid possible race condition during shutdown that could cause a crash in the HTTP handling logic.
* slurmctld - Avoid race condition during shutdown that could cause a crash due to tree forwarding.
* slurmd - Avoid race condition during shutdown that could cause a crash due to tree forwarding.
* slurmstepd - Avoid race condition during shutdown that could cause a crash due to tree forwarding.
* srun - Avoid race condition during shutdown that could cause a crash due to tree forwarding.
* slurmdbd - Avoid race condition during shutdown that could cause a crash due to tree forwarding.
* Fix race condition with cgroups not migrating slurmd process quickly, which caused EBUSY errors on startup.
* Fix slurmd reconfigure failure with cgroup/v2.
* Fix a regression added in 25.05.0 concerning how the slurmctld inherits /run/slurmctld/sack.socket when using AuthType=auth/slurm to prevent clients that connected during a reconfigure from hanging indefinitely.
* slurmctld - Wait for forwarding threads to complete before shutdown to avoid crashing due to NULL dereferences or using unloaded plugins.
* Avoid failure for spank options that do not require arguments.
* Allow archive load of qos_usage tables
* namespace/linux - fix memory leak in slurmstepd  when namespace_p_recv_stepd() fails.
* namespace/linux - Fix potential crash on failure if mmap() or sem_init() fails during namespace construction.
* namespace/linux - fix unlikely error that could cause sigkill to be sent to a job during shutdown.
* namespace/linux - fix failure to detect namespace setup problems when launching a job.
* Fix slurmctld crash when querying the metrics endpoint after a partition is deleted with finished jobs still present.
* reservations - Fix creation with NodeCnt and Flags=IGNORE_JOBS failing when partition nodes are occupied.
* cons_tres - Prevent slurmctld SIGFPE during node selection.

## Changes in 25.11.4

* slurmrestd - Remove ExecReload from unit file since the daemon does not handle SIGHUP (reload would terminate the process).
* Prevent "period_start should already be set" errors when purging slurmdbd data and fix file names for archives of purged slurmdbd data.
* Skip x11 shutdown when x11 functionality was not requested.
* Fix build errors with recent versions of libcurl (8.16+).
* Fix scrun segfault with step_mgr and if environment is set.
* Fix two memory leaks located in the job info struct.
* Fix sacct not accepting -R flag.
* switch/nvidia_imex - Fix parsing of --network=unique-channel-per-segment option.
* topology/block - Fix parsing of --network=unique-channel-per-segment option.
* Fix compile errors building against glibc-2.43
* Prevent potential race that could cause process/script completion to go undetected. In the case of prolog/epilog, this would leave jobs stuck in CG state on nodes running many concurrent jobs. In the case of --get-user-env, it may time out resulting in jobs being requeued and held.
* switch/nvidia_imex - fix use-after-free when switch plugin debug logging is enabled.
* Fix bad umask() if switch/nvidia_imex fails to initialize.
* switch/nvidia_imex - fix memory leak if imex_dev_major is set.
* switch/nvidia_imex - fix potential memory leaks when unpacking the jobinfo structure.
* switch/nvidia_imex - prevent job from starting when imex channel allocation fails.
* When bf_continue is set, prevent backfill from potentially ending its cycle early due to the reason "System state changed" because of a node state change.
* Fix underflow in GRES selection when RestrictedCoresPerGPU is configured and the job is exclusive.
* Fix race on reconfigure that caused slurmctld to crash.
* Docs - Update the version constraints for libjwt to reflect the fact that only 1.x may be used with Slurm.
* Fix case when using sacctmgr where user assoc failed to be removed when removing an account with parent specified.
* cgroup/v2 - Fix issue which caused memory.peak to be inconsistently used.
* Prevent flex reservations from taking nodes from other reservations if those reservations do not request full nodes.
* Fix slurmctld crash situation with srun --overcommit.
* Adding log message to notify user of queries which are too large

## Changes in 25.11.3

* Fix regression from af2c0bd which caused usercpu and systemcpu to be missing for job steps.
* Fixed issue where RestrictedCoresPerGPU with shared gres are limited to using restricted cores on one job per sharing gres.
* slurmd - Fix regression that could cause thread limits to not be enforced for handling incoming RPCs.
* Fix "sacctmgr show conf" to properly display CommitDelay in seconds instead of as a boolean.
* Fix cron/requeued jobs being incorrectly reported as runaway
* slurmctld - Prevent the double-removal of accounting usage for jobs being requeued that are in the COMPLETED or COMPLETING state.
* When deleting a QOS from the DB, also remove it from partition QOS, AllowQOS and DenyQOS fields.
* Fixed bug that could cause the detected CPU count to be lower than actual available CPU count. This bug could have resulted in the default value for conmgr_threads being lower than the number of available CPUs in sackd, scrun, slurmctld, slurmscriptd, slurmd, slurmstepd, slurmdbd, and slurmrestd when the assigned CPUs are not sequential.
* slurmdbd - Prevent the following slurmdbd.conf options from overriding the default values of any in the list not specified: AllowNoDefAcct, AllResourcesAbsolute, DisableCoordDBD, DisableArchiveCommands.
* salloc/sbatch - Nesting a non-stepmgr salloc or sbatch inside an existing job allocation that enabled the stepmgr will no longer result in the inner job’s steps failing to launch.
* Prevent slurmd -G from initializing sack processing thread.
* Added SLURM_CLUSTER_NAME, SLURM_JOB_ACCOUNT and SLURM_JOB_GROUP environment variables when a step is launched.
* slurmctld - Prevent marking external nodes as being unresponsive when reconfiguring if SlurmctldParameters=enable_configless is used.
* Fix potential segfault when attempting to look up the controller address via DNS in configless mode.
* Fix "undefined symbol: gpu_common_underscorify_tolower" when gpu/nrt plugin in use.
* slurmrestd - Avoid memory leak on authentication failures with invalid bearer tokens.
* Fix potential deadlock in _x11_signal_handler() during stepd_cleanup().
* slurmctld - Fix reservations AllowedPartitions logic leading to incorrect purge of valid reservations in some use-cases.
* slurmcltd - Avoid persistent connections hangs when enable_async_reply is configured.
* Prevent potential controller segfault when reconfiguring after gres file updates.
* Reparent slurmd to a subcgroup to avoid conflicting with systemd.
* Fix sprio regression not handling comma separated list of jobids.
* slurmctld,slurmd - Fix memory leak when container ID is populated.
* slurmd - Fix P-core detection on processors with varying P-core frequencies and in cpuset-restricted environments.
* namespace/linux - add disable_bpf_token option.
* slurmctld - Avoid expedited requeue triggering a job to requeue when job exit code was zero.
* slurmctld - Avoid expedited requeue of jobs while waiting for job epilog script to complete.
* slurmctld - Prevent removing cloud nodes from the topology when putting them in the POWERED_DOWN state if they are present in topology.conf or topology.yaml and their node configuration did not specify the Topology option.
* interfaces/topology - When modifying a nodes topology with the Topology option in slurm.conf or the slurmd --conf Topology, change the topology to fully match the new topology.
* slurmctld - Allow changes to topology.conf or topology.yaml, and slurm.conf node configuration Topology option to take effect on a reconfigure or restart when power saving is enabled.
* slurmctld - Prevent backfill from combining future timeslots if they have different license reservations.
* Fix CLOUD nodes infrequently becoming FUTURE on slurmctld restart.
* slurmdbd - Avoid race condition that could cause a hang during shutdown when incoming connection fails.
* slurmdbd - Avoid crash during shutdown due to `sacctmgr shutdown` request.
* Fix slurmctld assertion when using "enable_async_reply" and certmgr is used for a TLS enabled cluster.
* Fix potential slurmd process leak when handling --get-user-env.
* slurmcltd - Avoid race condition that could cause the StateSaveLocation updates to be missed during shutdown.
* slurmcltd - Avoid race condition that could cause slurmctld to hang during shutdown before updating StateSaveLocation.
* slurmctld - Avoid race condition that could cause shutdown to wait on the wrong thread.
* Fix handling of 0 node test allocations in topology/block.
* slurmctld - In backfill, prevent unnecessarily testing jobs at future times using the select plugin if it is guaranteed to fail.

## Changes in 25.11.2

* slurmstepd - Revert regression that would apply job environment to container runtime invocation.
* Fix issue where reservations may start while required GRES resources are still being used by jobs.
* Fix slurmctld segfault when using --consolidate-segments.
* Expose slurm.CONSOLIDATE_SEGMENTS flag in lua.
* Expose the job record's segment_size in lua.
* job_submit/lua - Expose the job_desc's segment_size in lua.
* Prevent PMIx 5.0.8 and 5.0.9 clients from hanging when connecting to the PMIx server.
* Clarify warning when BPF tokens are not supported.
* slurmctld - Ensure we close already accepted conn before RPC flush check
* slurmctld - Fix rpc_queue feature causing statesave corruption while shutdown
* slurmctld - Ensure backfill has finished before saving state.
* slurmctld - Ensure main scheduler has finished before saving state.
* slurmctld - Fix error message while shutting down and state cannot be saved.
* Fix slurmctld double free that occurs when purging array jobs from memory only when using the topology/block plugin.
* Fix steps being rejected inside a batch job when using --cpus-per-task and --mem-per-cpu, and the job was submitted to multiple partitions, but not all of them had the same MaxMemPerCPU limit in place.
* slurmctld - Fix crash after failed reconfiguration while running jobs and priority/multifactor enabled.
* slurmctld - Fix jobs' QOS/association usage leading to potential underflow errors after a failed reconfiguration attempt.
* Guess NodeName with gethostname instead of gethostname_short
* Fix allowing job submissions when EnforcePartLimits=NO and the requested minimum number of nodes exceeds the total nodes in the specified partition(s).
* Fix double unlock issue in _slurm_rpc_job_sbcast_cred()
* srun - fix bug where some input/output/error filename format identifiers were not expanded.
* Fix detecting restricted cores with SlurmdSpecOverride in nodes with more than one socket.
* slurmctld/slurmdbd - Prevent segfaulting if a persistent connection closes right before reconfiguring or shutting down.
* Fix average calculation in latency timers to show more accurate timing logs.

## Changes in 25.11.1

* data_parser/v0.0.41 - Prevent memory leaks when freeing parsed lists.
* data_parser/v0.0.42 - Prevent memory leaks when freeing parsed lists.
* data_parser/v0.0.43 - Prevent memory leaks when freeing parsed lists.
* data_parser/v0.0.44 - Prevent memory leaks when freeing parsed lists.
* slurmctld - Prevent a fatal when min_exempt_priority is not the last option listed in PreemptParameters.
* Updating a job's qos will always replace the previous timelimit with the new qos' timelimit, unless another time limit is explicitly specified in the update command.
* When debugflags=script is set in slurm.conf, Lua runtime error message will be logged with backtrace.
* slurmctld - Prevent memory corruption when fanning out messages to the slurmds if TreeWidth is more then or equal to 46341 and the number of nodes in the cluster is more then or equal to (TreeWidth + 1).
* When GrpTRES and MaxTRESPU are set on different QOSes and both QOSes are applied to a job, ensure that both limits are honored.
* Fix issue where a cli command or process could get stuck indefinitely when trying to retrieve a slurm.conf from slurmctld.
* Fix slurmctld potential deadlock when trying to schedule jobs starting many years in the future. Slurm only supports one year time limits.
* Fix pam_slurm_adopt when using namespace/linux plugin.
* topology/tree - Prevent overflow error when calculating fanout depth.
* The state string for nodes in the MIXED+FAIL state will now appear as "FAILING" rather than just "FAIL", similar to what is already done for nodes in the ALLOCATED+FAIL state.
* slurmctld - Prevent a divide by zero crash by fataling if the following SlurmctldParameters have a value of less than or equal to 0: rl_table_size, rl_bucket_size, rl_refill_rate, and rl_refill_period.
* Fix missing updates to reservation TRES and accounting when node(s) replaced due to REPLACE or REPLACE_DOWN flags.
* slurmctld - Cancel interactive job if prolog RPC never reaches its receiver.
* slurmctld - Cancel interactive jobs that never ran the prolog in the purge jobs logic.
* Fix accounting for memory on steps without pids, like the extern step, which caused them to be killed if OvermemoryKill was set.
* NO_NORMAL_ALL will only be printed if all NO_NORMAL_* flags are set.
* slurmctld - Prevent the controller from believing it has a job's federation cluster lock when it does not.
* Fix jobs incorrectly stuck waiting for resources when launched with specific client flag combinations containing "--hint=nomultithread".
* Fix allocated licenses still showing after removing all allocated licenses.
* accounting_storage/mysql - Disallow creating users if requested user list is empty or usernames are empty strings.
* slurmrestd - Revert tagging `.script` field as deprecated in 'POST /slurm/v0.0.42/job/submit'.
* slurmrestd - Revert tagging `.script` field as deprecated in 'POST /slurm/v0.0.43/job/submit'.
* slurmrestd - Revert tagging `.script` field as deprecated in 'POST /slurm/v0.0.44/job/submit'.
* slurmrestd - Revert regression that changed the error from "Authentication failure" to "Authentication does not apply to request" when a HTTP request lacks any authentication credentials.
* When a job requests multiple partitions and cannot run in one of them due to topology, allow the main scheduler to evaluate jobs in the other requested partitions.
* slurmctld - Acquire the node write lock instead of the node read lock when querying 'GET /metrics/nodes' and 'GET /metrics/partitions' endpoints.
* slurmctld - Fixed segfault when running configless and a malformed REQUEST_CONFIG RPC is received.
* Remove error output for missing optional spank plugin.
* slurmctld - when unable to schedule a job with preferred node features, don't exclude the partition from further scheduling attempts in the same iteration.
* Fix issue with RestrictedCoresPerGPU with shared gres.
* Fix rpmbuild --with libcurl option.
* Add new JobAcctGatherParams=no_file_cache to change how memory usage (RSS) is reported when using cgroup/v2. With this flag set we will subtract active_file and inactive_file from the value reported in memory.current to avoid counting the file cache. memory.peak will then not be used to get the MaxRSS and getting memory spikes will depend on the JobAcctGatherFrequency parameter.
* namespace/linux - fix bug that could leave defunct processes in the jobs namespace.
* namespace/linux - kill and reap the namespace process during job teardown.
* namespace/linux - Fix issue with user_ns_script that may result in STDIN closing, which may result in 'Unable to receive "ok ack"' error on slurmstepd or other undefined behavior.
* Fix error reading /proc/0/* when calling the api outside the step namespace.
* slurmctld - Fixed segfault when using newly added remote licenses.
* Fix SIGCHLD not being sent to tasks.
* bitmap2node_name() is not cleaned up properly when reservation logging is enabled.
* Fix issue with jobs running on slurmd's with version 25.05.x or older getting aborted when slurmd re-registers with slurmctld.
* Fix memory leak on slurmctld for jobs that use --exclusive=topo
* Prevent jobs that cannot fit in the reservation's time limit from being attracted to a magnetic reservation.
* Fix slurmstepd segfault for older versioned batch jobs (25.05 and older) submitted without using -o/--output on submission.

## Changes in 25.11.0

* namespace/linux - move directory creation for bind mounts to before the init script is called.
* namespace/linux - add SLURM_JOB_MEM to script environments when able.
* Fix an error when printing sdiag rpc stats in json format when hostlists strings are too long.
* Add --no-trunc argument to sdiag. That will output long hostlists that default to being truncated to 80 characters.
* Add infinite (-1) layer support to HRes mode 3.
* Fix ESLURM_RETRY_EVAL handling in common_topo_choose_nodes().
* Fix HRes MODE_3 when using with --gpus.
* Fix enforcing of MODE_3 with --distribution=arbitrary.
* slurmrestd - Fix regression that caused rejected HTTP requests to not include an descriptive error message.
* slurmrestd - Fix regression that caused requests for unknown or unsupported URL paths to not include a descriptive error.

## Changes in 25.11.0rc2

* Avoid deadlock that occurs on a failed reconfigure when there are issues with slurmdbd connections and AccountingStoreFlags is set with job_script or job_env.
* Use rename() to atomically replace the heartbeat state file.
* scrun - Fix memory leak from invalid incoming messages.
* scrun - Avoid regressoion that would cause shutdown to hang.
* scrun - Fix race condition that could cause scrun to crash during shutdown.
* Set SLURM_JOB_SELINUX_CONTEXT in Prolog, Epilog, PrologSlurmctld, and EpilogSlurmctld with the selinux_context.
* Avoid printing "JobID=Invalid" or "SLUID=Invalid" to the logs. Print both when both are set, otherwise print whichever is set.
* slurmctld - Avoid regression that caused POSIX signals to be ignored after quiesce timeout triggers.
* Fix potential file descriptor leak to child processes.
* Add expediting state to job metrics.
* Fix federated jobs not getting SLUID set.
* Fix memory corruption on federated sibling submissions.
* Add SLURM_JOB_QOS to PrologSlurmctld/EpilogSlurmctld environment.
* namespace/linux - fix potential error with chown at job startup.
* Fix use after free in namespace/linux on an error condition.
* namespace/linux - fix potential invalid close() of file descriptors.
* slurmctld,slurmd - Reject incoming RPC connections with TLS required error to help misconfigured clients.
* Add requeue_delay option to SchedulerParameters.
* RPCs that are keyed by SLUID no longer fall-back to looking up the job by JobId. This should avoid (rare) edge cases where a node reconnects to the cluster and attempts to cancel requeued jobs.
* Add %S as a filename replacement pattern for SLUID.
* Add %r as a filename replacement pattern for restart count for batch jobs.
* Add topology.yaml manpage to debian packages.
* Add GET /metrics endpoint to list all metric-related endpoints.
* Export SLURM_JOB_SLUID in the environment for Prolog/Epilog. Remove the undocumented SLURM_SLUID environment variable.
* Export SLURM_JOB_SLUID in the environment for PrologSlurmctld/EpilogSlurmctld.
* namespace/linux - Default to 10 seconds for clone_ns_script_wait and clone_ns_epilog_wait if their values are not configured.
* namespace/linux - The namespace/linux plugin no longer reads job_container.conf. Instead it parses namespace.yaml.
* Prevent potential segfault when providing hostlist_push() with an incorrectly formatted hostlist string.

## Changes in 25.11.0rc1

* slurmd - Avoid segfault during startup when /sys/ is not mounted correctly and gpu/nvidia plugin is configured.
* Fix compilation when building with SLURMSTEPD_MEMCHECK == 1.
* slurmresd - Catch use-after-free bugs for closed connections.
* Fix building with libyaml in a non-standard location.
* Suppress false error messages when system.slice cgroup is not present and EnableControllers is set.
* Adjust the OOM score of slurmstepd processes from -1000 to -999 to make them killable. This change addresses cases where slurmstepd consumes more memory than what is allocated to the job's cgroup. Previously, being unkillable could cause the process to get stuck during memory allocation, fully occupy a CPU core, and flood the kernel logs.
* slurmrestd - Prevent crash when an empty request is submitted to 'POST slurm/*/job/submit' endpoints.
* Allow tres-bind on steps with only one task.
* Fix INVALID nodes going DRAIN after a slurmd restart without any gres.conf modification.
* slurmrestd - Prevent potential crash when using the 'POST /slurmdb/*/accounts_association' endpoints.
* data_parser/v0.0.44 - Make field 'association_condition' required to prevent a slurmrestd crash when the field is not provided. This affects the following endpoints: 'POST /slurmdb/v0.0.44/accounts_association/'
* Add no_tag as a possible parameter to environment SLURMRESTD_YAML or environment SLURM_YAML to disable dumping YAML datatype !!tags for CLI commands supporting --yaml output.
* Fix non-fatal "No such file or directory" build errors when building on *EL systems.
* Slurmd will now unload gpu plugin after configuration is over, unless acct_gather_energy/gpu is set.
* Improve stepd termination messages for non-zero return codes.
* Fix double-deducting licenses when recovering COMPLETING jobs from state.
* Remove AccountingStorageUser option from slurm.conf.
* data_parser/v0.0.44 - Add five reservation flags that were missing from the RESERVATION_FLAGS array. This affects scontrol show reservation --{json|yaml} and the following REST API endpoints:
  * 'GET /slurm/v0.0.44/reservation/{reservation_name}'
  * 'GET /slurm/v0.0.44/reservations'
  * 'POST /slurm/v0.0.44/reservation'
  * 'POST /slurm/v0.0.44/reservations'
* Fix Slurm components that depend on libjson-c not setting RUNPATH when requested, which could cause them to fail at runtime.
* Fix Slurm components that depend on libyaml not setting RUNPATH when requested, which could cause them to fail at runtime.
* slurm.spec - Remove duplicated --with-freeipmi
* slurmrestd - Fix crash for /reservations endpoint when a valid reservation_desc_msg body with a specified partition but no node_list string array is submitted.
* Fix memory leak in configless mode when resolving the slurmctld address.
* slurmrestd - Avoid segfault with `-d list` args when no data_parser plugins can be read by process which requires removal of plugins from LD_LIBRARY_PATH or RPATH or some other administrative action as they are always installed with Slurm.
* Change pam_slurm_adopt install location for the Debian package to the multiarch location.
* Support conversion of JSON/YAML dictionary/object to list/array where automatic type inferencing is supported.
* slurmrestd - Avoid giving database connection hex address in warnings when a slurmdbd query "found nothing". All `GET /slurmdb/v0.0.*/*` endpoints are affected by this change.
* slurmrestd - Avoid giving database connection hex address in warnings when a slurmdbd query "reports nothing changed". All `GET /slurmdb/v0.0.*/*` endpoints are affected by this change.
* slurmrestd - Avoid giving database connection hex address in warnings when a slurmdbd query "failed". All `GET /slurmdb/v0.0.*/*` endpoints are affected by this change.
* slurmrestd - Avoid giving database connection hex address in errors when a slurmdbd query "failed". All `GET /slurmdb/v0.0.*/*` endpoints are affected by this change.
* slurmrestd - Avoid giving database connection hex address in errors when a slurmdbd query "failed". All `POST /slurmdb/v0.0.*/*` endpoints are affected by this change.
* slurmrestd - Avoid giving database connection hex address in errors when a slurmdbd query "failed" to commit changes. All `POST /slurmdb/v0.0.*/*` endpoints are affected by this change.
* Add log_user() to be callable by all Lua scripts.
* slurmctld - Relock the controller's pidfile on a reconfigure.
* Add --with cgroupv2 option to slurm.spec to assist building rpms on systems that require cgroupv2 support.
* Pass existing cluster id from slurmctld to slurmdbd when registering the cluster with accounting for the first time
* scontrol - Improve error message when attempting to perform an invalid state update on a node, e.g. RESUME a node that is currently in a state from which resuming is not possible.
* Set exit_code when "scontrol listjobs/liststeps" does not find jobs/steps.
* Fix rejecting some valid jobs that requested --sockets-per-node > 1 and --gres-flags=enforce-binding.
* For some jobs that use --gres-flags=enforce-binding, allocate the lowest numbered socket first. The previous behavior allocated the highest numbered socket first.
* Fix some situations where --gres-flags=enforce-binding was not respected for jobs that request --gpus-per-task and multiple nodes.
* sacctmgr - Catch and reject attempts to pass invalid account flags= arguments.
* Avoid returning an "INVALID" Accounting flag in JSON or YAML output which was never valid flag.
* sacctmgr - Catch and reject attempts to pass invalid Cluster flags= arguments.
* Avoid returning an "INVALID" Cluster flag in JSON or YAML output which was never a valid flag.
* Avoid returning an "INVALID" Association flag in JSON or YAML output which was never a valid flag.
* sacctmgr - Catch and reject attempts to pass invalid QOS flags.
* Avoid returning an "INVALID" QOS flag in JSON or YAML output which was never a valid flag.
* slurmdbd.conf can have permissions of 640 or 600.
* Avoid possible race condition that could cause a hang if process should shutdown before all conmgr worker threads have started.
* Add HttpParserType parameter to slurm.conf
* Add UrlParserType parameter to slurm.conf
* Add http_parser/libhttp_parser plugin.
* slurmrestd - Switch to using http_parser/libhttp_parser plugin for http processing.
* topology/block - Add new TopologyParam=BlockAsNodeRank option to reorder nodes based on block layout. This can be useful if the naming convention for the nodes does not natually map to the network topology.
* Fix memory leak in acct_gather_profile_influxdb.c.
* Allow --segment to be bigger than base block size.
* sacctmgr - Allow an operator to alter the allocated TRES of a job.
* sacctmgr - add new option to set fixed runaway jobs as FAILED or COMPLETED.
* Job option --hint is now mutually exclusive with both --cores-per-socket and --sockets-per-node.
* Add HealthCheckNodeState=START_ONLY option.
* Add a new CliFilterParameters=cli_filter_lua_path=<path> to slurm.conf, enabling the configuration of an absolute path to the cli_filter.lua script when cli_filter/lua is configured.
* Allow removing a user's default association when AllowNoDefAcct=yes.
* scontrol - Fix "KillOnInvalidDependent" typo in show jobs output.
* scontrol - Use whitespace to separate all key-value pairs in show jobs output. Previously, commas were used between job flags.
* scontrol - Fix GresAllowTaskSharing not always appearing in show jobs output.
* slurmrestd - Log URLs that fail to parse under the debugflag=data instead as errors or debug5 as invalid user provided is not directly an error of the slurmrestd daemon itself.
* Fix use-cases incorrectly rejecting job requests when MaxCPUsPer[Socket|Node] applied and CPUSpecList/CoreSpecCount configured.
* slurmrestd - Specify listening on UNIX socket by giving the "unix://" prefix instead of "unix:" prefix for the URL scheme.
* Don't subtract 128 from sacct returned exit codes for the codes above 128.
* Fix issue resolving socket max segment size (MSS) via kernel to more accurately size buffered communications.
* mpi/pmix - Restore the ability to follow symlinks on PMIx cli/lib temporal directory creation when considered trusted (i.e. SlurmdSpoolDir, TmpFS, PMIxCliTmpDirBase). This ability was lost in Slurm 23.02.6.
* Invalid use of -= or += aborts sacctmgr commands with an error.
* Add SLURM_JOB_SEGMENT_SIZE environment variable to salloc and srun job environments when --segment is set.
* Remove the trailing space after AdminComment, SystemComment, Comment, and Extra fields in scontrol show jobs output.
* slurmdbd - Make sure locks are appropriate when modifying or removing associations while filtering by QOS.
* defaultqos is not set when loaded from dump file
* Add display for default qos when listing users and not specifying "withassoc"
* slurmctld - Always close rejected incoming RPC connections to avoid reading another incoming RPC request.
* slurmctld - Log runtime errors from global section of Lua scripts during loading.
* Allow gpu shared gres to use RestrictedCoresPerGPU.
* slurmrestd - Fix memory leak that happened when submitting a request body containing the "warnings", "errors", or "meta" field. This affects the following endpoints: 'POST /slurmdb/v0.0.4*/qos'
* slurmrestd - Prevent triggering a fatal abort when parsing a non-empty group id string. This affects all endpoints with request bodies containing openapi_meta_client group field. It also affects the following endpoints:
  * 'GET /slurmdb/v0.0.4*/jobs'
  * 'POST /slurm/v0.0.4*/job/submit'
  * 'POST /slurm/v0.0.4*/job/{job_id}'
  * 'POST /slurm/v0.0.4*/job/allocate'
* Add the ability to gate access to a reservation by QOS.
* Add the ability to gate access to a reservation by Partition.
* scontrol - Add "SubmitLine" field to show job subcommand's output.
* slurmctld - Prevent an invalid read and a possible crash by rejecting any arbitrary distribution jobs that do not specify a task count equal to the number of node names in their node list. This does not affect srun, salloc, or sbatch if -n is not used since they set the default task count.
* slurmrestd - Load slurmctld and slurmdbd OpenAPI plugins by default when slurmdbd accounting is configured or only the slurmctld OpenAPI plugin otherwise.
* slurmrestd - Improve error response message when URL is not found or not supported.
* Fix race condition that could result in a syslog message being lost right immediately before executing a script.
* Fix race condition that could result in log or scheduling log message being lost or misdirected immediately before executing a script.
* Add support for "+=" and "-=" syntax when modifying TRES options via "sacctmgr modify". Supported for QoS, User, Account and Cluster entities.
* slurmctld - Avoid falsely setting partially closed sockets as stale.
* slurmctld - Check if persistent connections have gone stale before attempting to respond to RPC requests.
* slurmctld - Enforce stale connection check on RPCs with asynchronous I/O.
* TaskProlog and TaskEpilog no longer have to be fully qualified pathnames.
* When configless is enabled, TaskProlog and TaskEpilog scripts can now be pushed to slurmds if the script files are in the same directory as slurm.conf.
* When replacing nodes due to REPLACE flag, do not pull nodes from MAINT reservations.
* Add a new --spread-segments option to salloc/sbatch/srun.
* tls/s2n - Fix PMIx server not working.
* slurmrestd - Add several more verbose errors for rejected requests in slurmrestd's logs instead of "Unspecified error".
* slurmrestd - Add specific error when Content-Length header is too large for any HTTP request.
* slurmrestd - Fix a bug in the "GET /slurm/v0.0.4*/node/{node_name}" endpoint where the node's `partitions` field would be incorrectly populated.
* Log Lua backtrace on Lua script failures while loading scripts when debugflags=script and at at least log level debug when Slurm is linked to all Lua releases after version 5.4.6.
* Add 'MaxPurgeLimit' to 'slurmdbd.conf', replacing constant 50,000 limit.
* slurmrestd - Avoid logging redundant "Unspecified error" after failing to load TLS certificates during startup.
* Fix gres enforce-binding not allowing multi-socket tasks with gres-per-task requests.
* Add limited support for the conjunction of "--segment" and "--nodelist" ("-w") for topology/block.
* squeue - Add new --running-over and --running-under options, used to filter jobs based on their runtime.
* Fix the 'is-busy' check for a node shared between partitions.
* Fix incorrect use of bind() on BSD platforms.
* Fix handling of strigger --fail/-F event.
* slurmctld - Check connections can read and write when testing if connection has gone stale for incoming RPCs.
* Fix power save scripts that close stderr and stdout from being killed at shutdown after 10 second timeout.
* slurmctld - Avoid edge cases causing file descriptors to never close when an incoming RPC connection fails.
* slurmctld - Prevent the gang scheduler from hitting a segfault on restart, reconfigure, or when using 'scontrol delete partition' if all partitions are removed.
* data_parser/v0.0.44 - Added missing node state flag BLOCKED to parsable node states. This affects 'scontrol show nodes --{json|yaml}', 'sinfo --{json|yaml}', and the following REST API endpoints:
  * 'GET /slurm/v0.0.44/nodes'
  * 'GET /slurm/v0.0.44/node/{node_name}'
* scontrol - Fix ping showing the wrong hostname when using the --cluster option. The correct cluster name will now be displayed in the output when using --cluster.
* Job stderr string will be blank in data_parser output, scontrol and sview unless it has been explicitly set in the job. Users must assume that stderr will default to the stdout path in that case.
* Use the node_name instead of hostname in file name creation.
* Set CgroupPlugin=disabled by default when built without cgroup support.
* CgroupPlugin=Autodetect will always return "disabled" when Slurm is built without cgroup support.
* Do not build cgroup plugins on OpenBSD.
* mpi/pmix - The PMIx server will no longer store the node's HWLOC topology in the job-level information under the PMIX_LOCAL_TOPO key by default. The new PMIxShareServerTopology mpi.conf option can be used to share the topology in PMIx v4+.
* slurmctld/slurmd - Fatal instead of crashing if no blocks or switches are defined in topology.conf when using topology/tree or topology/block.
* slurmrestd - Honor HTTP "Connection: Keep-Alive" header to enable persistent connections for HTTP/1.1 connections.
* slurmrestd - Reject HTTP Keep-Alive headers to enable persistent connections for HTTP/0.9 connections.
* slurmrestd - Ignore HTTP "Connection: Keep-Alive" headers for HTTP/1.1 connections as they are persistent connections without "Connection: Close" headers by default.
* slurmrestd - Ignore HTTP "Keep-Alive: *" headers as no valid parameters were ever defined instead of logging a warning.
* slurmrestd - Replies to unparsable or unsupported requests will be HTTP/1.1 formatted.
* Reimplement fs/lustre stats gathering to ensure it only accounts for usage since the beginning of the job, as it was previously incorrectly reporting usage since last stats reset. Also add the ability to gracefully handle reset/overflow of the Lustre counters.
* Remove node_features/knl_generic plugin.
* Limit conmgr_threads to 256 for all configuration parameters.
* slurmctld - Avoid potentially logging invalid address for info level logging of "slurmctld_req: received opcode %s from %pA uid %u".
* slurmrestd - Allow externally signed TLS certificates to be used for https:// sockets. Certificate no longer needs to be signed by the ca_cert_file that is used for internal Slurm TLS communications.
* Add a new 'reconfig_on_restart' to 'SlurmctldParameters' making a restart of slurmctld (a process restart that was not triggered by "scontrol reconfigure") trigger a reconfigure of all slurmd and sackd daemons.
* Skip attempting to resolve reserved user "nobody" (uid:99) using getpwduid_r().
* Skip attempting to resolve reserved group "nobody" (uid:99) using getgrgid_r().
* Always resolve group id 99 as group "nobody".
* Always resolve user id 99 as user "nobody".
* slurmctld,slurmd,slurmstepd,slurmdbd,slurmrestd,scrun: Avoid SEGFAULT during shutdown due to race condition with receiving POSIX signal when debugflags=conmgr.
* Avoid race condition when handling a TLS wrapped connection when the TLS plugin is not loaded.
* switch/nvidia_imex - Fix channel count being one less than the actual imex_channel_count configuration.
* switch/nvidia_imex - Add --network=unique-channel-per-segment option to allocate a unique IMEX channel per segment inside a job when using the topology/block plugin.
* switch/nvidia_imex - When the allocated number of IMEX channels hits imex_channel_count, new jobs will start pending instead of running without creating any IMEX channels.
* slurmrestd - Add environment variables SLURMRESTD_DEBUG_SYSLOG and SLURMRESTD_DEBUG_STDERR to allow control of logging targets.
* slurmrestd - Add support for the SLURM_DEBUG environment variable.
* Add a new --consolidate-segments option to salloc/sbatch/srun.
* openapi/util - Add openapi/util plugin for request not requiring a connection to the slurmctld or slurmdbd.
* slurmrestd - Load the openapi/util plugin by default.
* slurmctld,sackd,slurmdbd,slurmrestd: Limit the automatically detected conmgr thread count to 32. Avoid having too many threads on higher core count hosts.
* slurmd - Change default to SlurmdParameters=conmgr_threads=6.
* scrun - Change default conmgr thread count to 3.
* slurmstepd - Change default conmgr_threads=4 when SlurmdParameters=conmgr_threads=# is not defined.
* slurmctld,slurmd,slurmstepd,sackd,slurmdbd,slurmrestd: Log warnings when configured conmgr thread counts are outside of suggested range based on detected CPU counts.
* slurmd - Add --parameters option to append additional options to the SlurmdParameters option from slurm.conf. Can also be used with 'slurmd -C' to print alternate cpu topologies. (E.g., 'slurmd -C --parameters l3cache_as_socket'.)
* Add per-node Parameters option, allowing node-specific SlurmdParameters.
* Manually updating a node's state to IDLE with 'scontrol update nodename' is no longer allowed if the node is in state REBOOT_ISSUED. This is to prevent the REBBOOT_ISSUED state from not automatically clearing once the reboot finishes.
* openapi/util - Add endpoints to convert hostlist expressions to an array of hostnames and vice versa:
  * 'POST /util/v0.0.44/hostnames'
  * 'POST /util/v0.0.44/hostlist'
* slurmrestd - Return HTTP_STATUS_CODE_ERROR_UNPROCESSABLE_CONTENT if querying an endpoint results in ESLURM_DATA_PATH_NOT_FOUND error.
* data_parser/v0.0.44 - Avoid hitting an xassert by return a DATA_TYPE_LIST on error when dumping a HOSTLIST_STRING without complex mode instead of returning DATA_TYPE_NULL.
* slurmdbd - Allow slurmdbd.conf to be owned by either SlurmUser or root instead of just SlurmUser.
* Add new DisableArchiveCommands parameter to slurmdbd.conf to disable "sacctmgr archive" commands.
* Prevent jobs submitted to multiple partitions from being killed when removing a partition from slurm.conf and restarting or reconfiguring the slurmctld. Pending jobs will remain pending with the remaining partitions. If a job's running partition, or all its partitions, are removed, the job will get killed with JobState=NODE_FAIL and Reason=PartitionDown. Jobs killed due to removing partitions from slurm.conf cannot be requeued.
* slurmctld - Debug Log connection manager diagnostics on receiving POSIX signal SIGPROF.
* slurmscriptd - Debug Log connection manager diagnostics on receiving POSIX signal SIGPROF.
* slurmstepd - Debug Log connection manager diagnostics on receiving POSIX signal SIGPROF.
* slurmrestd - Debug Log connection manager diagnostics on receiving POSIX signal SIGPROF.
* Allow external jobs to be submitted without requiring the current working directory be set.
* Fix srun ntasks calculation when nodes are requested using a min-max range and --ntasks is not used.
* Add CgroupSlice option to cgroup.conf to allow changing the default "system.slice" slice when starting slurmd and slurmstepd. If slurmd is started with a unit file, modifying the unit and adding Slice= into the [Service] section is needed. After making this change in cgroup.conf, the old slurmstepd scopes need to be terminated before starting slurmd again.
* Reject invalid dependencies with more than one dependency separator type.
* Reject dependency specifications with trailing garbage as invalid syntax.
* Mark afterok/afternotok dependencies on a non-existent remote job id as failed. Previously the dependency would remain unfulfilled indefinitely.
* Federated clusters update every registered remote dependency, including duplicates. This prevents jobs from pending forever due to some dependencies never being fulfilled.
* Fix aftercorr dependency on remote jobs in a federation.
* srun - Fix not accepting incoming TTY connection from slurmstepd due to race condition with POSIX signals during step startup.
* Add MetricsType option to slurm.conf.
* Add slurmdb endpoints to update job database:
  * 'POST /slurmdb/v0.0.44/job/{jobid}'
  * 'POST /slurmdb/v0.0.44/jobs'
* Add CommunicationParameters=disable_http to slurm.conf.
* slurmctld - Load http_parser, url_parser and TLS plugins by default when CommunicationParameters=disable_http is not set in slurm.conf.
* slurmctld,slurmd - Add the following HTTP endpoints:
  * GET /
  * GET /livez
  * GET /readyz
  * GET /healthz
* acct_gather_profile/influxdb - Add new acct_gather.conf option of ProfileInfluxDBFrequency to configure the frequency at which data is sent to InfluxDB (or disable buffering entirely if set to 0). Defaults to 30s.
* Fix slurmdbd error triggered by "sreport user topusage" when trying to get data from monthly usage tables.
* Fix systemd potentially losing track of the daemon PIDs.
* Fix fs_factor being 0 in the rest API when using PriorityFalgs=NO_FAIR_TREE.
* slurmctld - Enforce stale connection checks for rpc_queue enabled messages.
* switch/nvidia_imex - IMEX channels are now accessible in the batch step and interactive step.
* Validate QOS configuration even if AccountingStorageEnforce QOS is not set.
* Validate AllowQOS, DenyQOS have valid QOS's listed.
* Change schedule_cycle_sum to uint64_t to prevent overflows which will otherwise occur after 2^32 microseconds (71.6 minutes).
* scontrol - Fix regression where "scontrol update jobid=<id> qos=" was not considered a valid command.
* When using CR_CPU, prevent counting more cpus against a step then was allocated.
* slurmd - Load http_parser, url_parser and TLS plugins by default when CommunicationParameters=disable_http is not set in slurm.conf.
* sackd - Add --jwks-file and --key-file options to specify a non-default absolute path to .jwks and .key authentication key(s) file.
* sinfo --state/-t flag now outputs a more helpful error message when passed an invalid node state.
* When using CR_CPU, prevent counting more cpus against a step then was allocated.
* Fix CPU over-allocation with enforce-binding when ntasks is specified.
* data_parser/v0.0.44 - Add nodes field to slurm_license_info_t parser.
* Add a new mode of operation to HRes (MODE_3). In this mode, resources are allocated on a per-node basis, with the total consumption being calculated from the most granular layer and summed up into the successively higher layers.
* scontrol - return error when attempting to add node to a non-existent topology block.
* Allow cloud nodes to dynamically set topology at registration with slurmd --conf="topology=...".
* Add HTTP endpoints to expose Slurm metrics:
  * GET /metrics/jobs
  * GET /metrics/nodes
  * GET /metrics/partitions
  * GET /metrics/scheduler
  * GET /metrics/user-accts
* switch/hpe_slingshot - Reduce sharing of RGIDs on multi-NIC connected systems. Default to distributing RGIDs evenly across all available NICs.
* switch/hpe_slingshot - Add nic_distribution_count option to SwitchParameters.
* switch/hpe_slingshot - Add nic_distribution_count parameter to the --network job and step option.
* slurmstepd - Prevent the slurmstepd from segfaulting if the switch/hpe_slingshot plugin is enabled and SwitchParameters is not specified.
* openapi/slurmctld - Fix 'DELETE /slurm/v0.0.XX/node/{node_name}' error message so that it says an issue occurred while deleting instead of updating.
* Fix segfault with multi-node gres with PrologFlags=RunInJob.
* accounting_storage/mysql - Improve performance for 'sacct -T/--truncate' by skipping suspend table queries for unsuspended jobs.
* Change job_container/tmpfs plugin to be named namespace/tmpfs.
* Rename DebugFlags=JobContainer to DebugFlags=Namespace
* Add new namespace/linux plugin.
* slurmctld - Close connection earlier when reply on RPC enqueuing fails.
* Add SlurmctldParameters=enable_async_reply to slurm.conf.
* Add new "scancel --admin-comment" to allow admins to set the AdminComment while canceling jobs.
* Add support for database password rotation in slurmdbd through new StoragePassScript option.
* Add support for database password rotation for jobcomp/mysql through new JobCompPassScript option.
* Add interactive_step_set_cpu_freq parameter to the list of LaunchParameters in slurm.conf. This allows for the default cpu freq governor to be set on interactive steps.
* Removed testsuite from the release branch. The testsuite is available on master, and can be used against different releases now.
