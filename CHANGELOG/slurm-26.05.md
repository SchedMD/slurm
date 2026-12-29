## Changes in 26.05.7

* gpu/nvml - Fix out-of-bounds write when only one of gres/gpumem or gres/gpuutil is in AccountingStorageTRES.
* gpu/nvml - --gpu-freq and GpuFreqDef cap GPU clocks at the requested frequency instead of holding them there, so idle GPUs can clock down again. This better matches the behavior of the deprecated "Applications clocks" used before 26.05.0.
* slurmctld - Fix heap corruption and abort when a job's bracketed constraint has more than 64 alternatives.
* slurmctld,slurmd,slurmdbd,slurmrestd - Accept an HTTP request whose URL is split across reads.
* slurmctld,slurmd,slurmdbd,slurmrestd - Accept an HTTP request whose header is split across reads.
* stepmgr - Prevent a crash caused by setting an unneeded environment variable while another thread read environ.
* srun - Fix minor memory leak on step launch failure.
* slurmctld - Fix accounting records not being sent to slurmdbd after a backup slurmctld takes control, a regression in 26.05.0.
* slurmctld - Fix possible crash in the main scheduler when the federation is updated or a sibling cluster disconnects.
* Fix possible crash when a node information response fails to unpack.
* Fix a partition update that sets both Exclusive=USER and Exclusive=TOPO also turning on every other partition flag, such as Hidden and RootOnly.
* Lua - Fix slurm.to_json() and slurm.to_yaml() failing with "invalid key to 'next'" and leaking memory instead of reporting a conversion error for a table holding a value that cannot be converted.
* Lua - Fix slurm.to_json() and slurm.to_yaml() failing with "invalid key to 'next'" for a table with a float key or a key with __tostring, and on Lua 5.1 and 5.2 for every table holding a list.
* Lua - Fix slurm.to_json() and slurm.to_yaml() turning a table whose string keys read as numbers, such as {["1"] = "x"}, into a list.
* Lua - Fix Lua script errors being logged as "Lua function execution failed due to runtime error" instead of the script's error message when DebugFlags=Script is set.
* Lua - Fix slurm.to_json() and slurm.to_yaml() truncating integer table keys outside of the int range.
* Lua - Fix undefined behavior in slurm.to_json() and slurm.to_yaml() for a table whose __len metafield is not a finite number in the int range.
* slurmrestd - Fix crash when a QOS preempt list or association QOS list in a request contains an empty string or null. A list containing only empty strings or null now clears the list, matching sacctmgr.
* Fix slurmdbd crash when a coordinator adds associations without a list.
* Fix building the acct_gather_profile/hdf5 plugin on systems whose h5cc names the HDF5 libraries itself, such as Ubuntu 26.10.
* Fix select/linear leaking memory on each scheduling attempt for a job with preemption candidates while it is still trying other feature sets.
* Fix possible crash on malformed identity data.
* Fix slurmctld hang when a non-operator cancels another user's job with scancel --ctld or slurmrestd without accounting storage.
* Fix slurmctld assertion when a non-operator runs sprio with PrivateData=jobs.
* Fix possible slurmctld deadlock when a non-operator runs sprio with PrivateData=jobs and MCSParameters=privatedata.
* Fix users removed by a coordinator keeping coordinator records.
* Fix any user being able to view, delete or skip a reservation with no users. CVE-2026-147765.
* Reject --mail-user values that the mail program could treat as an option, a file, or a command.
* Make smail pass the mail recipient to the mail program without shell word splitting or file name expansion. CVE-2026-142536.
* Prevent users who are not operators from renaming themselves. CVE-2026-142539.
* Fix possible crash on corrupt association or QOS usage data. CVE-2026-137133.
* Fix possible slurmdbd crash on a malformed persistent connection request. CVE-2026-147770.
* Fix any user being able to get another user's job requeued or killed, and its node drained, with a task launch request. CVE-2026-137132.
* Fix any user being able to clear the slurmctld host and port that a cluster has registered in the database. CVE-2026-147766.
* Fix slurmdbd unpacking a message from a client that has not sent persist init.
* Reject a request whose header carries a response list before unpacking it.
* Fix possible daemon crash on a forwarded RPC with a tree depth of zero.
* Fix slurmd forwarding an RPC to other nodes before checking its credential.
* Fix slurmctld, slurmdbd, slurmd and client commands unpacking a request sent without a credential.
* slurmdbd - Fix SQL injection through the WCKey name of a job submitted by a user with no default WCKey. CVE-2026-142537.
* slurmdbd - Fix SQL injection through a WCKey name when it is set as a user's default WCKey, which any user can do for their own. CVE-2026-142538.
* slurmdbd - Refuse account, user and partition names that contain quotes or backslashes when adding accounts and associations. Existing names with these characters can't be used in new associations. CVE-2026-137134.
* Fix PrivateData job visibility under mcs/account to follow the new account after a pending job account change. CVE-2026-142530.
* Fix privilege escalation in OCI containers via TOCTOU in creating and cleaning up user directories or via running query commands as root instead of as the job user. Each OCI query, kill, and delete command run during cleanup is now killed after 10 seconds. CVE-2026-137130.
* Lua - Fix slurm.to_json(), slurm.to_yaml(), slurm.from_json() and slurm.from_yaml() writing past the end of the Lua stack for deeply nested values. CVE-2026-147769.
* Lua - Report an error instead of overrunning the Lua stack when building a job's string array or spank_job_env field.
* Fix srun failing to launch steps on nodes running an older Slurm version during a rolling upgrade.
* Fix jobs submitted or resized on 24.05 while slurmdbd was down becoming runaway jobs after an upgrade.

## Changes in 26.05.6

* Fix a heterogeneous step started with --jobid=<array_job_id>_<task_id> failing with "Invalid job id specified" when the array task runs under its own job id.
* slurmctld - With ignore_prefer_validation, fix issue when too few nodes satisfy a job's '--prefer' features where the job is held and not retried.
* Fix slurmstepd crash on a job step create in an array task when stepmgr is enabled.
* Fix slurmctld losing track of the nodes still completing a requeued job when a node in its allocation is removed from the configuration and slurmctld restarts, showing nodes as idle while they are still completing.
* Fix a slurmd memory leak that occurred each time a task launch was rejected by the task plugin, such as for an invalid cpu bind.
* mpi/pmix - Fix heterogeneous job steps intermittently hanging in a collective when a later component's nodes sort by name before an earlier component's nodes.
* mpi/pmix - Fix heterogeneous job steps aborting with "Can't find address for host" or hanging when a dynamic, cloud or future node is allocated to a different component than other nodes in the step.
* slurmctld - Fix Extra, InstanceId, InstanceType, and Topology not being applied from the registering slurmd when a node powers up.
* Fixed node reboot/fail/drain Reason being erroneously cleared when a new job was allocated to a node with a pending reboot, drain, or fail request.
* A node feature declared with Flags=rebootless in helpers.conf can now be activated without RebootProgram being configured.
* slurmd - Fix forwarded RPCs hanging forever when an invalid message header values are sent, or when the slurmd is unable to start forwarding the RPC.
* Fix bug that can reject a partition or account update on a job when AccountingStorageEnforce does not enforce associations and the job's user has no association.
* acct_gather_interconnect/sysfs - Fix interconnect accounting reporting packet counts as bytes, network profiling InMB/OutMB values being sixteen times too large, and traffic being counted twice.
* slurmctld - Fix crash on a malformed REQUEST_KILL_JOB RPC that carries no job id.
* Fix SLURM_JOB_NODELIST and GRES environment variables being unset in the Epilog when slurmctld resends a job termination request, and naming the wrong node when it kills a job on a single node.
* Fix GRES environment variables naming another node's devices in the Epilog when slurmctld aborts a job on a node.
* slurmctld - Fix heterogeneous job components after the first not counting against QOS and association submit job limits (GrpSubmitJobs, MaxSubmitJobsPerUser, MaxSubmitJobsPerAccount and MaxSubmitJobs). The limits could be exceeded, and cancelling the job then dropped the count by every component. Regression in 26.05.0.
* slurmctld - Fix a heterogeneous job submit of two or more components subtracting other jobs from QOS and association running job and TRES usage (GrpJobs, MaxJobsPerUser, GrpTRES), which allowed those limits to be exceeded. Regression in 26.05.0.
* slurmctld - Fix a heterogeneous job rejected at submit by a QOS or association limit leaving the over-limit component pending as its own job, still holding a submit slot. Regression in 26.05.0.
* slurmctld - Fix a heterogeneous job component submitted to several partitions losing its submit job count in the QOS of the partitions it does not run in. QOS submit job limits (GrpSubmitJobs, MaxSubmitJobsPerUser and MaxSubmitJobsPerAccount) could be exceeded. Regression in 26.05.0.
* slurmctld - Fix a heterogeneous job submit leaving QOS running job and TRES usage (GrpJobs, MaxJobsPerUser, GrpTRES) charged when a component's job QOS is the partition QOS of another component, which could block jobs of that QOS until slurmctld restarted. Regression in 26.05.0.
* slurmctld - Fix heterogeneous job submission not checking the sum of all components against the limits of parent associations. Regression in 26.05.0.
* Fix jobs being allocated fewer GPUs than requested when RestrictedCoresPerGPU is configured.
* sched/backfill - Emit the backfill "Started JobId=" log at debug level info again. This reverts a change added in 26.05.0rc1 that made the log guarded behind the Hetjob DebugFlag.
* sacctmgr - Avoid possible crash due to malformed RPC statistics response from slurmdbd.
* slurmrestd - Avoid possible crash due to malformed RPC statistics response from slurmdbd.
* slurmctld - Prevent job owners from suspending and resuming their own jobs.
* slurmctld - Fix a possible out-of-bounds write when a job's requested QOS list is changed.
* Fix slurmd and slurmctld terminating when they parse a node list with more than 256K comma-separated ranges inside one pair of brackets.
* pam_slurm_adopt - Fix action_unknown=newest sometimes adopting ssh sessions into a job other than the newest one when the user has multiple jobs on the node.
* slurmctld - Fix a non-cloud node that was powering up during a slurmctld restart never being downed by ResumeTimeout if it failed to boot.
* slurmctld - Fix a powering up node losing its InstanceId, InstanceType, Extra and Topology when scontrol update ran on it before slurmd registered.
* mpi/pmix - Fix MPI_Abort() exit code not being reported by srun when TLS is enabled.
* sched/backfill - Fix race in backfill that prevented the slurmctld from saving state on shutdown.
* sched/backfill - Fix planning a preemptor job on different nodes than it will start on, which let lower priority jobs take its nodes and delay it.
* slurmctld - Fix the jobs_wait_part_node_limit metric (partition_jobs_wait_part_node_limit in the openmetrics plugin) overcounting jobs pending for reasons other than a partition node limit, and counting jobs that are no longer pending.
* Fix heterogeneous jobs not being requeued when the Prolog fails on one of their nodes.
* slurmctld - Prevent a crash caused by a NULL pointer dereference if a running exclusive topology job's partition is removed during a restart or reconfigure.
* slurmctld - Fix possible crash when a federation sibling connection closes right after it opens.
* slurmctld - Fix crash when a federation sibling is removed while one of its job submissions is still queued.
* slurmdbd - Fix slurmdbd hanging at startup, or when listing, adding, or modifying associations, when an account's parent account has no association on that cluster.
* slurmdbd - Reject adding an account or association whose account, user, or partition name matches an existing one in its first 42 characters. Previously the add renamed the existing association.
* Fix possible crash when encoding a large auth/slurm payload.
* tls/s2n - Fix slurmd/sackd crash when a connection is closed while the node certificate is being renewed.

## Changes in 26.05.5

* qstat - Fix "-f" option aborting early and printing only part of the job record.
* perlapi - Remove documentation for job_cpus_allocated_on_node() and job_cpus_allocated_on_node_id(), which no longer exist.
* slurmd - Fix double free when packing an error response to slurmstepd fails.
* slurmctld - Fix regression from 26.05 where powered down nodes configured with the default State=UNKNOWN would be placed into UNKNOWN+POWERED_DOWN or UNKNOWN+POWERING_DOWN on reconfigure or restart, where they would need to be manually powered back up.
* Fix slurmd accepting a task launch credential from a user other than the user the credential was issued to.
* Fix srun and sattach aborting when a connection to the step I/O port sends an invalid message length.
* Fix srun and sattach using an uninitialized length when a TLS read fails while setting up step I/O.
* Fix possible heap overflow in srun, sattach and slurmstepd from an invalid step I/O message length.
* Fix a regression from 26.05.0 that would reject or hold task-count jobs against a partition's MaxNodes when they would fit within it.
* slurmrestd - Fix out of bounds read when two `-d` arguments name the same data_parser version, such as `-d latest,v0.0.46`.
* Fix invalid NodeAddr on dynamic future nodes.
* slurmstepd - Fix a memory leak of job accounting data for each process that exits under a job step.
* srun,slurmctld,slurmstepd - Fix a memory leak of the step launch state.
* Fix scheduler starvation while repeatedly re-evaluating a --contiguous job that cannot fit.
* Add alignment attribute to objcopy symbols to indicate potentially non-ABI compliant alignment of these symbols to the compiler.
* slurmctld - Fix a memory leak when responding to job step info requests for jobs using stepmgr.
* Fix a memory leak in Slurm clients when unpacking a job step info response for jobs using stepmgr fails.
* Fix a memory leak in Slurm clients each time job step info is queried for a job using stepmgr.
* slurmctld - Fix cloud nodes becoming permanently unschedulable after being resumed while powered down.
* slurmctld - Fix issue where "scontrol create node" could delete a pre-existing dynamic node on failure.
* slurmctld - Fix `scontrol create` leaving orphaned, partition-less nodes behind on a partial batch failure.
* slurmctld - Fix "scontrol create node" leaking a configuration record when it could not create any of the requested nodes.
* Fix --bcast (no specified path) for HetJobs fixing a regression starting with 25.11.0rc1.
* Fix use-after-free causing srun --bcast-exclude to be applied incorrectly for all but the last component of a HetJob.
* sbatch - Fix a regression added in 26.05.0rc1 so that sbatch waits for all array tasks to finish instead of just the last one.
* metrics/openmetrics - Fix truncated values reported for the slurm_user_jobs_memory_alloc and slurm_account_jobs_memory_alloc metrics and for slurm_schedule_cycle_tot.
* metrics/openmetrics - Fix slurm_jobs_cpus_alloc and slurm_jobs_nodes_alloc, and their per-user and per-account variants, wrapping on clusters with more than 65535 allocated CPUs or nodes.
* metrics/openmetrics - Fix slurm_nodes and the slurm_nodes_* node state metrics wrapping on clusters with more than 65535 nodes.
* metrics/openmetrics - Fix the slurm_partition_* CPU and node metrics wrapping on partitions with more than 65535 CPUs or nodes.
* Fix job-scoped GPU requests (e.g. --gpus) combined with --segment never getting scheduled properly with topology/block and topology/torus3d. Requests where the GPU count is not divisible by the segment count are now rejected.
* Fix TRESRunMins usage not being given back when the backfill scheduler lowers the time limit of a job submitted with --time-min.
* Fix TRESRunMins usage skew when the QOS UsageFactor is modified while a job is running.
* Fix TRESRunMins usage not given back correctly with PriorityType=priority/basic and a QOS UsageFactor other than 1.
* slurmdbd - Fix association and wckey usage being permanently lost after fixing runaway jobs, or after a late job or cluster record or a manual sacctmgr rollup triggered a rerollup, which left per-account sreport totals short while cluster totals stayed correct.
* slurmdbd - Refuse to fix runaway jobs while a usage rollup or archive is running instead of racing with it and losing usage. sacctmgr fails with "Usage rollup or archive in progress, retry later" and exits 1, so scripts that fix runaway jobs automatically must retry.
* Fix sacctmgr WithSubAccounts selecting associations whose partition is named like the requested account.
* Fix sreport cluster reports dropping the usage of users whose associations all have a partition.
* OVERLAP+FLEX reservations will not take resources from reservations that are not overlapped by the first reservation.
* Avoid printing error message about maintenance reservations when no maintenance reservations exist.
* Fix an extra requeue after GraceTime with PreemptMode=REQUEUE where a restarted job that exited successfully was treated as preempted again.
* slurmctld - Fix a requeue after a resize overwriting the resize accounting record.
* accounting_storage/slurmdbd - Fix the slurmdbd agent queue blocking on a duplicate key error when a job is requeued after a resize.
* Fix possible crash when decoding malformed base64url in a JWT or key file.
* Fix slurmctld crash when expanding a running job with "scontrol update NumNodes=0" and either job has no licenses.
* slurmctld - Fix crash in select/cons_tres when a job is submitted through the API with ntasks_per_socket=0.
* Fix slurmctld crash when a job requesting GRES per socket is submitted through the API with a zero ntasks-per-socket.
* Fix slurmctld crash when a job is submitted through the API with a zero ntasks-per-node.
* slurmctld - Fix main scheduler ending its cycle early when more than one heterogeneous job component or job in a reservation fails to start in the same partition.
* srun - Reject --async steps that request an MPI plugin through --mpi, SLURM_MPI_TYPE or MpiDefault.
* topology/block - Break out of scheduling logic early for jobs requesting --segment when the available blocks cannot supply the requested segment count, with a tighter per-base-block check for --spread-segments.
* Fix srun looping on new allocations when stopped and resumed.
* slurmrestd - Fix query flags containing a space being silently ignored by '/slurmdb/*/association[s]' and '/slurmdb/*/qos'.
* runtime/oci - Fix commands failing or being mis-parsed by the shell when an argument contains a single quote.
* Fix memory corruption in slurmctld and slurmstepd for jobs or steps with one to three reserved ports.
* Fix slurmctld crash on restart when shared GRES topology was removed from a node with a running job.
* Fail recovered jobs cleanly when their allocated shared GRES topology no longer exists on a node.
* slurmdbd - Fix a use-after-free that could crash slurmdbd when it was stopped with "sacctmgr shutdown", and send sacctmgr its reply.
* sacctmgr - Don't print errors after a successful "sacctmgr shutdown".
* Fix clearing the requested GRES of a pending job when it is updated to a zero count.
* slurmd - Fix heap corruption and possible crash when a forwarded RPC fails to unpack while forwarding to unresponsive nodes.
* Fix regression from 26.05 that skipped bf_busy_nodes, least-loaded node, and pack_serial_at_end scheduling logic for single-node jobs.
* Fix reservation updates being rejected because of a job that had already lost access to the reservation.
* slurmctld - Fix bug with a requeued job that is sent an accounting update while its epilog runs. The requeued instance would overwrite details of the previous run in the database.
* slurmctld - Avoid sending redundant accounting updates for requeued array tasks waiting on the array task limit, which could flood slurmdbd with DBD_JOB_START messages.

## Changes in 26.05.4

* slurmctld - Fix double-free when a job partition, QOS, or account update request fails for a job in a reservation.
* Fix bug with heterogeneous job components getting their time limits overwritten due to a rejected component QOS or association update.
* Fix a memory leak in the slurmstepd gethost request handler.
* Fix sinfo and scontrol show node occasionally reporting incorrect node allocated memory while a job memory resize completes.
* Fix sinfo and scontrol show node reporting stale node allocated memory after a job memory resize.
* Fix slurmstepd reading freed memory when PropagatePrioProcess is configured.
* conmgr - Downgrade benign warning logs about deferring connections in client commands to debug2.
* Fix handling of a TLS connection closed before the handshake completes.
* Fix memory leak in slurmd and slurmstepd when unpacking a job credential.
* Fix potential corruption (bumped requeue counter and missing start time) of previous accounting records when requeueing jobs in completing state.
* slurmctld - Prevent condition that could lead to a rare segfault when requeueing completing jobs.
* Fix slurmdbd being unable to run StoragePassScript, hanging for several minutes and failing to retrieve the database password.
* slurmctld - Fix jobs submitted with multiple QoS being moved to a different QoS while in running state, after a reconfigure or controller restart.
* Fix possible slurmstepd crash on IPv6 node address lookups.
* Fix possible slurmstepd crash on invalid step socket requests.
* slurmctld - Prevent condition that could lead to a rare segfault when requeueing completing jobs.
* Fix possible slurmstepd crash on invalid step socket requests.
* tls/s2n - Harden all conmgr RPC listening sockets to automatically reject non-TLS connections in case clients are misconfigured with TLSType=tls/none. This affects api/step_launch (srun/sattach) and swait listening sockets. slurmctld and slurmd already reject non-TLS connections.
* slurmctld,slurmd,slurmrestd - Fix out of bounds write while receiving an HTTP request body.
* slurmctld,slurmd,slurmrestd - Fix duplicate HTTP response being sent for a rejected request.
* slurmctld,slurmd,slurmrestd - Fix HTTP version of a rejected HTTP request.
* slurmctld,slurmd,slurmrestd - Fix Connection header of a rejected HTTP request.
* Fix slurmctld memory leaks when a job requesting GRES or Mode 3 HRES fails to be scheduled on a node.
* Fix slurmctld memory leak on the single-node scheduling retry path when the first topology-aware placement pass fails.
* mpi/pmix - Fix srun intermittently not reporting the status given to MPI_Abort() when the abort comes from a heterogeneous job component.
* mpi/pmix - Fix slurmctld abort when a PMIx error path signals a step of a non-leader het job component.
* slurmctld - Fix potential abort when processing a step cancel request whose SLUID resolves to a different job than its numeric job id, such as one sent by the MPI plugins from a hetjob component.
* slurmctld - Fix MPI_Abort() in one hetjob component leaving the tasks of the other components running when using mpi/pmix or mpi/pmi2.
* srun - Fix repeated Ctrl-C in a hetjob only requesting termination of the first component step through slurmctld.
* slurmctld - Fix cancellation of a hetjob component step canceling the whole component jobs instead of only their steps, and ignoring the KILL_NO_SIG_FAIL flag when doing so.
* slurmctld - Fix scancel wrongly reporting an invalid job id when canceling a step that only exists in some components of a heterogeneous job.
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

## Changes in 26.05.3

* async srun steps now honor --kill-on-bad-exit and kill peers.
* Fix sinfo --states to accept REBOOT_REQUESTED and REBOOT_ISSUED filter names documented in the man page.
* Harden LicenseParameters=RemoteFuzzyMatch matching for license names that unexpectedly contain an '@' character.
* scontrol - Fix local licenses not appearing for `scontrol show licenses=<license_name>` when LicenseParameters=RemoteFuzzyMatch is set.
* auth/jwt - Prevent fatal() on non-RSA keys in mixed JWKS files.
* slurmctld - Avoid breaking backfill cycle on busy reservation delete.
* Fix srun intermittently hanging at job or step completion due to a connection manager shutdown race.
* slurmrestd - Fix HTTP 500 error from GET /slurm/{version}/nodes when the update_time query parameter is passed and only partition data is unchanged.
* Fix slurmctld segfault when QOS-based SUSPEND preemption occurs on a partition with OverSubscribe=YES.
* slurmd - Fix corrupted job step cancellation message request when a job exceeds its memory limit with JobAcctGatherParams=OverMemoryKill, resulting in afflicted job steps not being killed.
* data_parser/v0.0.45 - Avoid hitting an xassert when there is an error while parsing arrays in topology.yaml. The source string in the error will now be the path to the field experiencing the error instead of the function name where the error happened.
* Fix srun --overlap step being allocated fewer GPUs than the job when the job's allocated cores span fewer sockets than its GPUs.
* topology/block - Validate BlockSizes and fatal when they are invalid.
* Give an error at slurmdbd startup when MariaDB sets innodb_snapshot_isolation to ON. Also give a specific fatal message when a write fails with the ER_CHECKREAD error.
* slurmctld - Fix memory leak when a job update requesting multiple QOS is rejected.
* slurmctld - Fix memory leak when a job update requesting multiple reservations is rejected.
* Fix client command crashes when using stepmgr with allocations that are powering up powered down nodes.
* Fix handling of UIDs and GIDs above 2^31 in gid_from_string(), the data_parser plugins and squeue output.
* auth/jwt - Fix the token identity being discarded when the requested username matches it, instead of when it differs.
* sched/backfill - Prevent undoing a job priority update that occurs while backfill is running.
* sched/backfill - Prevent undoing a job TimeLimit update if the update occurs while backfill is running. Additionally, enforce updates to a job's TimeMin and Deadline during the current backfill cycle.
* Enable delete/recreate of dynamic cloud/external nodes to schedule jobs.
* Enable external or mixed external/regular hetjobs
* Enable external and mixed-type hetjobs to be submitted via sbatch.
* Enable hetjobs with external components to be submitted via REST interface.
* Enable sbatch to submit mixed-type regular/external hetjobs.

## Changes in 26.05.2

* slurmctld - Prevent segfaulting from dereferencing stale QOS, association, or user pointers after updating the assoc_mgr.
* Fix nodes_alloc statistics overcount caused by shared nodes being counted multiple times across jobs.
* slurmscriptd - Fix support for profiling conmgr on SIGPROF.
* Add option to use the job id in the cgroup path instead of SLUID, thus allowing to restore the old behavior. Default is still SLUID.
* Fix undefined behavior that may affect future scheduling decisions for jobs or partitions that use --exclusive=topo.
* Fix memory leak in slurmstepd's PMIx startup.
* Fix pmix jobs failing on startup when requesting a large number of tasks.
* Disabled slurmctldparams=threadpool=enabled in slurm.conf.
* Make --test-only evaluate multi-partition jobs against the candidate partition being tested.
* Prevent slurmctld from crashing with a divide-by-zero when --test-only uses an empty partition before a usable one.
* slurmctld,slurmd - Avoid race condition that could cause a crash in the signal manager during shutdown.
* sacct,sacctmgr,scontrol,sdiag,sinfo,squeue,sshare - Include all command arguments in '.meta.command' field when using --json or --yaml options.
* Fix srun --relative placing steps on the wrong node.
* Fix slurmctld crashing when using job arrays that request mode 3 HRES.
* slurmctld - Fix regression from 23.02.0rc1 with failed update request for job --prefer, resulting incorrect reset of original options.
* slurmctld - Fix memory leak when using --prefer option.
* srun no longer reports a successful (0:0) completion when the step is aborted before any task could start.
* Fix error resuming a node that has not registered yet.
* Prevent delaying job cancellation if the slurmstepd was in the middle of launching a task when the job was cancelled.
* s2n/tls - Fix deadlock in the extern slurmstepd which may occur when doing X11 forwarding.
* data_parser/v0.0.45 - Fix printing empty list '[]' instead of empty strings for enumerated flag arrays in JSON/YAML.
* tls/s2n - Fix --async steps not running due to slurmstepd not being able to generate certificates with the certgen plugin.
* srun - Prevent deferring steps indefinitely that request --relative and -c without specifying the -n option.
* Fix topology/tree ROUTE debug logging the wrong switch name.
* Fix topology/tree fan-out for leaves with no common parent.
* sbatch and srun now emit "Slurm job queue full, sleeping and retrying" when the MaxJobCount limit is reached.
* Fix a memory leak of the TLS certificate when a task reattach fails.
* Fix memory leaks in the slurmstepd getpw/getgr/gethost request handlers.
* Fix a memory leak and a potential deadlock in slurmstepd stepmgr step completion handling.
* Allow FLEX+MAGNETIC reservations to pick up jobs that extend beyond the reservation's end time.

## Changes in 26.05.1

* stepmgr - Fix crash when launching async steps with a srun from a different release than the local slurmd.
* Fix slurmctld memory leak when using topology/tree and requesting multiple node sizes (-N 2:4:8).
* Fixed a crash caused by a race condition in the mysql code caused by checking the connection before it was safely locked.
* Fix DB performance issue when locating steps by SLUID in step completion.
* Fix step start and complete for jobs that survived an upgrade from Slurm <= 25.05 to Slurm 26.05.
* accounting_storage/slurmdbd - Fix slurmctld performance regression caused by unnecessary lock contention when packing a message to the slurmdbd agent.
* Fix warning in shtml2html.py when using Python 3.14+
* Block memory resize for jobs started before 26.05.
* Fix DBD state replay leaking unpacked messages on version mismatch.
* Fix runtime-added assoc/wckey uid NO_VAL under use_client_ids.
* Fix typo in _unitdir fallback path in slurm.spec.
* Fixed an incompatibility between 26.05 slurmd and 25.05+ slurmstepd when using a 24.11 sattach that would cause the sattach to hang.
* Fix parsing issue of "sacctmgr load" when trying to load a file that contains typed TRES.
* Error if salloc/sbatch/srun --requeue has an invalid option specified
* slurmctld - Fix ~37 second extra delay in retries for slurmdbd reconnection and state saves on NTP-synced systems.

## Changes in 26.05.0

* slurmctld - Fix interactive jobs erroneously killed by InactivityLimit when slurmctld is congested.
* data_parser/v0.0.45 - Remove fields that were deprecated in from v0.0.44
* slurmd - fix a potential crash during message forwarding
* slurmctld - Avoid possible crash under heavy load due to pointer comparisons mis-matching.
* Reject sbatch --external jobs when combined with --wrap
* Skip external nodes in _slurm_rpc_node_alias_addrs().
* Fix out-of-bounds array errors by resizing leaf_usage when tres_cnt changes.
* Add the option to set StorageHost or StorageBackupHost in slurmdbd.conf, or JobCompHost in slurm.conf, to a unix socket. To do so, prefix with "unix:", e.g., StorageHost=unix:/path/to/socket.
* Logs now better reflect mysql connection issues if connecting over a UNIX socket.
* Cache uid lookups to speed controller/dbd startup/reconfigure in some cases.
* All features will be tested before jobs are preempted.
* Improve clarity of gres/shards in sinfo GRES_USED field.
* Fix issue with SlurmctldParameters=max_powered_nodes affecting scontrol update nodename=... commands when it should not.
* slurmctld - return 303 See Other from GET /metrics/* when in backup standby, pointing to the configured primary controller
* slurmstepd - when a node fails on which the batch step is running, don't deallocate the batch step until after the job completes or is requeued.
* Reject the job if num_tasks is lower than the partition min_nodes
* Reject job if num_tasks is lower than min_nodes
* Reject num_tasks update when num_tasks < min_nodes
* Set max_nodes from num_tasks when not explicitly set
* switch/hpe_slingshot - Fix memory leak when the fabric manager responds to a job-lookup GET with HTTP 404.
* Fix node reboot with slurmd older than 26.05.
* Prevent the slurmctld's background thread from waiting on the purge files thread while holding the job and node write locks.
* Prevent slurmctld from crashing after removing all of a pending job's licenses from the configuration.
* Avoid purging reservations that reserved HRES when restarting or reconfiguring slurmctld.
* When restoring jobs from state, hold pending jobs whose license or HRES requests are no longer valid.
* Prevent slurmctld crash when a HetJob component fails to start.
* Avoid reverse DNS lookup's for connection logging unless DebugFlags=conmgr is configured.
* Return a properly formatted value for DefMemPerCPU.
* srun - Reject --async outside of an existing job allocation.
* Fixed hdf5 'Malformed file' error for sh5util -I extraction.
* Fixed memory leaks in sh5util.
* scontrol show federation now brackets IPv6 control host literals so the address and port are no longer ambiguous.
* Fix torus3d placements overlap detection for torus wrap.
* Add torus3d node_count overflow guard
* topology/torus3d - Add adaptive Morton encoding for large torus dimensions.
* Fix torus3d and other topology parsers reporting DUMPING errors when parsing fails.
* Requeue --no-requeue jobs when powering-up nodes are drained and requeue_on_resume_failure SchedulerParameter is set.
* Set PrologFLags=Alloc automatically when PrologFlags=DeferBatch is set. Without Alloc, DeferBatch will have no effect.
* Improve slurmdbd hourly rollup performance on large clusters.
* configure - Rename --with-http-parser to --with-libhttp-parser.
* configure - Add --with-llhttp-parser option.
* http_parser/libhttp_parser - If rpaths are enabled when configuring slurm, add rpath to libhttp_parser plugin.
* Add new http_parser/llhttp_parser plugin.
* Add new url_parser/internal plugin.
* interfaces/http_parser - If HttpParserType is not specified, no longer default to using the http_parser/libhttp_parser plugin. Instead try to first load http_parser/libhttp_parser then http_parser/llhttp_parser.
* interfaces/url_parser - If UrlParserType is not specified, no longer default to using the url_parser/libhttp_parser plugin. Instead try to first load url_parser/libhttp_parser then url_parser/internal.
* slurmrestd - Fix pipelined HTTP/1.1 requests after the first message on a keep-alive connection.
* http_parser/libhttp_parser - Prevent memory leak if a connection ends early.
* srun - Add --parsable to emit the bare step id for easier scripting of --async steps.
* Enable case insensitive comparison to check for srun_exclusive_allocation in LaunchParameters.

## Changes in 26.05.0rc1

* Add SLURM_JOB_QOS to Prolog/Epilog environment.
* data_parser/v0.0.45 - Prevent memory leaks when freeing parsed lists.
* Return an xstring from slurm_create_reservation() instead of one created with strdup().
* scontrol - If a step terminates while its pids are bing queried 'scontrol listpids' will now print all successfully found pids instead of only logging an error.
* Prevent stepd_connect() from overriding the connect calls errno on error.
* slurmctld - Support 'verbose' query parameter in 'GET /readyz' endpoint.
* slurmd - Support 'verbose' query parameter in 'GET /readyz' endpoint.
* sacctmgr - In interactive mode, quiet/verbose will now apply to logging messages that are printed.
* sacctmgr - Quiet (--quiet/-Q) and verbose (--verbose/-v) command line options are now mutually exclusive. sacctmgr will immediately exit if both options are specified.
* sacctmgr - Quiet option (--quiet/-Q) is now applied to all logging messages, ensuring that it is enforced in all cases (e.g. logging from 'dump' previously would not honor --quiet)
* NO_NORMAL_ALL will only be printed if all NO_NORMAL_* flags are set.
* job_submit/lua - Log Lua stacktrace on runtime errors when calling slurm_job_submit() in job_submit.lua when 'debugflags=script' is set in slurm.conf or via environment `SLURM_DEBUG_FLAGS=script`.
* job_submit/lua - Log Lua stacktrace on runtime errors when calling slurm_job_modify() in job_submit.lua when 'debugflags=script' is set in slurm.conf or via environment `SLURM_DEBUG_FLAGS=script`.
* Added error handling and logging when a malformed RESPONSE_CONFIG RPC is received.
* Reject QOS creation requests that use nonuser flags
* Do not print nonuser QOS flags as valid flags
* Add "thread" as possible flag to "debugflags=" in slurm.conf and slurmdbd.conf.
* Do not allow clearing the partition from a reservation  (e.g. scontrol update ReservationName=<res_name> PartitionName=''). Attempts to clear the partition from a reservation will be rejected by slurmctld. This change also fixes several potential slurmctld crashes.
* Add DebugFlag=SelectType log for when a node is skipped during job scheduling attempts because it is in COMPLETING state.
* slurmrestd - Add POWER_DOWN_ASAP and POWER_DOWN_FORCE to as valid node states in REST.
* slurmctld - Remove Slurmctld job state cache including support for SchedulerParameters=enable_job_state_cache in slurm.conf.
* slurmctld - Log error when saving to StateSaveLocation is too slow.
* slurmctld - Include StateSaveLocation statistics with /readyz endpoint.
* Fix error reading /proc/0/* when calling the api outside the step namespace.
* Alter sh5util -j to not allow array or het job ids.
* slurmctld - Improve ability to process RPCs in parallel by removing the need for the node write lock to process REQUEST_NODE_INFO, "metrics/partitions", and "metrics/nodes" requests, as well as when spawning the node health check agent.
* slurmctld - No longer acquire the job write lock when spawning the node health check agent.
* Fix long slurmd stop time when waiting on the slurmd to register.
* Fix slurmstepd memleak when initializing cgroup plugins.
* Fix slurmstepd memleak when initializing cgroup plugins.
* scrun - Update scrun.lua example in `man 1 scrun` removing requirement to compile Lua with JSON support.
* Fix not applying constraints if CpuSpecList string is larger than 1024 chars.
* slurmrestd - Return 200 when querying a non existing partition. This affects the following endpoints: 'GET /slurm/v0.0.45/partition'
* slurmctld - Preserve intermediate job scheduling values to provide consistent scontrol show job output before and after reconfiguring or restarting the controller.
* Increase precision of time reported when timers issue warnings.
* scontrol - Print 'Job 12_23 not found' errors on stderr instead of stdout.
* stepmgr - handle when a steps requested ThreadsPerCore does not equal a nodes configured ThreadsPerCore
* Fix bug where requests from denied uids (i.e. "Users=-<user>") to skip, delete or view (if using PrivateData) reservations were not rejected properly. This bug only existed for clusters not using AccountingStorageEnforce=associations (including other options that imply enforcing associations)
* Fix rare potential race condition in x11 forwarding that could result in a double free.
* salloc/scrun/srun/slurmstepd - Move setting of SLURM_TASKS_PER_NODE to the controller.
* gpu/nvml - The --gpu-freq job submission options will now set the actual Memory/GPU clock frequencies rather than the "Applications clocks" frequencies if the installed version of NVML supports it.  This affects CUDA 11.3+ and prevents build errors in CUDA 13.0+ where the "Applications clocks" interface has been deprecated.
* gpu/nvml - Fix bug that prevented clock frequencies being reset on all GPUs at job completion when cgroups is constraining devices and there are multiple GPUs on the node.
* gpu/nvml - Fix bug that prevented --gpu-freq from being applied to the GPU clock frequency without specifying a memory clock frequency.
* Fixed SLURM_CLUSTER_NAME to be set to correct cluster when multiple clusters are available in a batch job.
* Respect arbitrary task distribution and return ESLURM_NOT_SUPPORTED if it is set together with an incompatible setting, namely topology/block, --spread-job, CR_LLN, pack_serial_at_end or bf_busy_nodes.
* slurmctld,slurmdbd: Avoid segfault when persistent connections fail to establish fully.
* Avoid non-needed numeric UID to user name translation when dumping node information node with unset reason for current node state. The following slurmrestd endpoints have changed: GET /slurm/v0.0.45/nodes GET /slurm/v0.0.45/node/{node_name} The following CLI commands have changed: scontrol show node {node_name} (--json|--yaml) scontrol show nodes (--json|--yaml)
* sinfo - Avoid non-needed numeric UID to user name translation when dumping node information node with unset reason for current node state changing: sinfo (--json|--yaml)
* slurmrestd - Add cores_per_socket to job submission to the following endpoints: GET /slurm/v0.0.45/job/submit GET /slurm/v0.0.45/job/allocate POST /slurm/v0.0.45/job/{job_id}
* slurmctld - Refuse RESPONSE_PING_SLURMD from incorrect nodes
* slurmctld - Skip MODE_3 HRes specific logic in backfill for job the do not request MODE_3 HRes.
* select/cons_tres - fix use-after-free of node_usage[].jobs
* Add status field to `scontrol ping --json` and `scontrol ping --yaml`.
* Add status field to '.components.schemas."v0.0.45_controller_ping"' to following endpoint: GET /slurm/v0.0.45/ping
* Add status field to `sacctmgr ping --json` and `sacctmgr ping --yaml`.
* Add status field to '.components.schemas."v0.0.45_slurmdbd_ping"' to following endpoint: GET /slurmdb/v0.0.45/ping
* slurmctld - Require authentication for the 'GET /readyz?verbose' endpoint, restricting access to only root and SlurmUser.
* slurmctld - Add threadpool to avoid overhead of creating new process threads which kernel freezes entire process to complete. This can be enabled with SlurmctldParameters=threadpool=enabled.
* Fix building with --with-jwt in a non-standard location.
* sacct - Add '.jobs[].sluid' field to the following commands: 'sacct --json', 'sacct --yaml'
* slurmrestd - Add '.jobs[].sluid' field to the following endpoints: 'GET slurmdb/v0.0.45/job', 'GET slurmdb/v0.0.45/jobs'
* slurmrestd - Add 'GET /healthz', 'GET /readyz', and 'GET /livez' endpoints.
* Fix potential glibc deadlock when tearing down the extern step when x11 forwarding is enabled.
* Fix FreeBSD build for --format=binary files, which are currently used for command help and usage text.
* Packaging - MUNGE is now a weak dependency to Slurm RPM and DEB packages, and can now be optionally installed or removed (installed by default).
* Add SuspendTime as a NodeName parameter in slurm.conf, enabling per-node power save configuration.
* slurmrestd - Deprecate ignored reason_uid field from the following endpoints: POST /slurm/v0.0.42/nodes/ POST /slurm/v0.0.42/node/{node_name}
* slurmrestd - Deprecate ignored reason_uid field from the following endpoints: POST /slurm/v0.0.43/nodes/ POST /slurm/v0.0.43/node/{node_name}
* slurmrestd - Deprecate ignored reason_uid field from the following endpoints: POST /slurm/v0.0.44/nodes/ POST /slurm/v0.0.44/node/{node_name}
* slurmrestd - Deprecate ignored reason_uid field from the following endpoints: POST /slurm/v0.0.45/nodes/ POST /slurm/v0.0.45/node/{node_name}
* Adding new archive/purge options to allow for explicit archiving of job_scripts and job_env without jobs.
* When the url_parser plugin does not load, change the log from an error to a warning. This plugin is optional and may not always be built.
* Fix rpmbuild slurm.spec --with selinux.
* Use internal dependency generator in slurm.spec.
* Switch to pkgconfig detection of many packages in slurm.spec.
* Add reqTRES components to the clonensscript and clonensepilog environment variables.
* Name all process POSIX threads consistently with format "worker[{index}]" when threads are not otherwise given a special name.
* slurmctld - Fix unresponsive nodes not being marked DOWN in clusters with frequent reconfigurations, as each reconfigure was updating the SlurmdTimeout countdown.
* slurmctld - If a node is replaced in a reservation mark that the reservation state changed. With bf_continue enabled, this fixes backfill potential incorrect planning if reservation node is replaced mid-cycle.
* Cover rare edge case in job queue sorting.
* Add job priority value to SLURM_RESUME_FILE.
* sbatch/srun/salloc - Make --gres=gpu:N and --gpus-per-node mutually exclusive.
* switch/hpe_slingshot - Add SwitchParameters=fm_authdir_ctld option.
* slurmd - Support POSIX signal SIGPROF to log debug state.
* slurmd - Increase default conmgr_max_connections from 50 to 512 to avoid connections being deferred on nodes with higher CPU counts.
* slurmd - Avoid connection deferring starting after hitting conmgr_max_connections.
* slurmrestd - Add 'partitions[].flags' field to the following REST API endpoints: 'GET /slurm/v0.0.45/partition/{partition_name}' 'GET /slurm/v0.0.45/partitions/'
* scontrol - Add 'partitions[].flags' field to the output of 'scontrol show partitions --{json/yaml}'
* slurmrestd - Changed the 'partitions[].cpus.task_binding' field from an int32 to a flag array. This affects the following REST API endpoints: 'GET /slurm/v0.0.45/partition/{partition_name}' 'GET /slurm/v0.0.45/partitions/'
* scontrol - Changed the 'partitions[].cpus.task_binding' field from an int32 to a flag array in the output of 'scontrol show partitions --{json/yaml}'.
* slurmrestd - Add 'partitions[].preempt_mode' field to the following REST API endpoints: 'GET /slurm/v0.0.45/partition/{partition_name}' 'GET /slurm/v0.0.45/partitions/'
* scontrol - Add 'partitions[].preempt_mode' field to the output of 'scontrol show partitions --{json/yaml}'
* slurmrestd - Deprecate 'partitions[].defaults.memory_per_cpu', 'partitions[].maximums.memory_per_cpu', and 'partitions[].maximums.shares' fields in the following REST API endpoints: 'GET /slurm/v0.0.45/partition/{partition_name}' 'GET /slurm/v0.0.45/partitions/'
* scontrol - Deprecate 'partitions[].defaults.memory_per_cpu', 'partitions[].maximums.memory_per_cpu', and 'partitions[].maximums.shares' fields in the output of 'scontrol show partitions --{json/yaml}'
* Prevent incorrectly logging a false error indicating that reserved MPI ports were being leaked when requeuing jobs.
* slurmd - Log warning when incoming RPCs have deferred processing.
* slurmd - Fix deferred incoming RPCs not sleeping for the expected duration.
* Fix issue where node state CLOUD was being automatically added to slurm.conf nodes in state EXTERNAL on a reconfigure or restart of the slurmctld.
* slurmrestd - Add slurm endpoint to update or create partitions: 'POST /slurm/v0.0.45/partitions'
* slurmrestd - Add slurm endpoint to delete partitions: 'DELETE /slurm/v0.0.45/partition/{partition_name}'
* jobcomp - Send 'admin_comment' and 'comment' fields. 'comment' is only sent if a new JobCompParams of 'send_comment' is also configured. This only applies to elasticsearch and kafka plugins.
* sacct - Print the submit_line for steps when using --json.
* sbatch - `--uid` argument is now deprecated.
* sbatch - `--gid` argument is now deprecated.
* Change API to accept slurm_step_id_t instead of uint32_t job_id. This will break compatibility with any code linked against older libslurm, unless Slurm is compiled with SLURM_BACKWARD_COMPAT.
* The REST API will now respond with an HTTP response code of 422 by default (previously 500) if the HTTP request is properly formatted but the slurmctld or slurmdbd are unable to process it.
* Fix being able to show specific step ids in stepmgr allocations.
* Allow partitions to be dynamically created or updated with PreemptMode=Priority.
* srun - Log diagnostics upon receiving SIGPROF.
* slurmd - Load auth/jwt when available for HTTP authentication.
* slurmd - Load serializer plugins for HTTP endpoints.
* Fix problem when using sacctmgr to remove a default account for a user when more than one is set.
* Add and start using new compress plugin interface.
* scontrol - Display node's suspend_time.
* slurmrestd - Add node suspend_time to following endpoints: GET /slurm/v0.0.45/nodes/ GET /slurm/v0.0.45/node/{node_name}
* Add faster scheduling path for single-node jobs.
* srun/salloc - emit a warning if X11 forwarding is requested together with multi-cluster, as this configuration is unsupported.
* Fix race condition between sequential sruns causing incorrect resource allocation or step creation failure.
* stepmgr - Speedup step creation due to busy MpiParams=ports.
* stepmgr - Avoid logging harmless "Connection reset by peer" when waking up pending steps.
* Authentication is now available for querying any /metrics endpoints. By default, no auth is required. If PrivateData is set, only SlurmUser and root will be allowed. If PrivateData and MetricsParameters=ignore_private_data are set, no auth is required. If MetricsAuthUsers is set, only the users in this list (plus SlurmUser and root) are allowed to query, if correctly authenticated, no matter the values PrivateData and MetricsParameters=ignore_private_data.
* srun - Remove old broken logic that was used to retry step launch three times if exit code 108 was returned by a task that indicated Open MPI failed to open a reserved port.
* scontrol - Allow updating InstanceId for batches of nodes as is possible for updating NodeAddr and NodeHosts.
* scontrol - Allow updating InstanceType for batches of nodes as is possible for updating NodeAddr and NodeHosts.
* Make Resource (remote license) case sensitive by enabling slurmdbd.conf "Parameters=PreserveCaseResource"
* slurmstepd - Prevent crash when UnkillableStepTimeout is reached and Slurm is configured with --enable-memory-leak-debug.
* srun - Added AuditRPCs debug logs for step launch message handler
* sbatch - Now scrubs SLURM_JWT from the environment, if present at submission time, to allow srun to work properly within batch scripts. Previously this had to be done in the job script itself by calling `unset SLURM_JWT` before any calls to srun.
* srun - Now refuses to start and prints an error message if auth/jwt is used.
* Improve archive/purge performance on active clusters.
* avoid calling mysql_db_commit() twice on successful purge cycles.
* PreemptExemptTime now also applies to PreemptMode=suspend,gang when running with preempt/partition_prio.
* Fix sacctmgr silently ignoring trailing characters in numeric options.
* Fix jobs sometimes failing to be held after a requested reservation is purged.
* Fix some reservation updates not getting through into the database.
* Fix reservation node replacement retaining nodes after they are moved out of the reservation's associated partition.
* persist_conn - Avoid races at shutdown with service connections
* persist_conn - Avoid error when thread tries to join itself
* persist_conn - Fix race between detached thread join and its termination
* persist_conn - Fix crash accessing service connection if it was freed
* persist_conn - Avoid thread deadlock at daemon shutdown
* slurmdbd - Avoid deadlock due to race condition during shutdown when federation is active.
* service_connection - Fix crash when cluster list is already empty
* Add option to use UUID strings with CUDA_VISIBLE_DEVICES.
* Add new topology/ring plugin.
* Add topology-aware task distribution for steps. Tasks and step nodes now follow topology order by default when a topology plugin is configured. Use CR_NO_DIST_TOPO_BLOCK to disable.
* Fix sbcast with auth/slurm when user doesn't exist on slurmctld.
* Fix stepmgr crash with using sbcast with auth/slurm.
* Fix memory leak in stepmgr stepd.
* slurmdbd - Add DisableRollups option to slurmdbd.conf.
* slurmctld - Fix possible hang during reconfigure due to slow client I/O due to timeout not being enforced.
* slurmctld - Fix possible hang during shutdown due to slow client I/O due to timeout not being enforced.
* slurmctld - Log warning when quiesce timeout is infinite.
* slurmctld - Avoid race condition during shutdown that could cause a crash while attempting to read from a connection.
* slurmrestd - Propagate connection errors in inetd mode exit code.
* Reject untrusted REQUEST_COMPLETE_PROLOG.
* sacctmgr - Drop "BOOT_TIME" from `sacctmgr show config` output.
* sview - Drop "BOOT_TIME" from "Database Config Info" window.
* slurmrestd - Fixed memory leak resulting from specifying an empty node_list in the request body of the following endpoints: 'POST /slurm/v0.0.4[3-5]/reservation' 'POST /slurm/v0.0.4[3-5]/reservations'
* Fix epilog running multiple times on TERMINATE_JOB retries.
* Fix parsing issue for GRES resources that contain a hyphen ("-") in their name when using sacctmgr.
* Add gpu statistics to metrics endpoints - metrics/nodes endpoint: slurm_nodes_gpus_alloc and slurm_nodes_gpus_total - metrics/partitions: slurm_partition_jobs_gpus_alloc and slurm_partition_gpus - metrics/jobs-users-accts: slurm_account_jobs_gpus_alloc and slurm_user_jobs_gpus_alloc
* Skip segmentation when job fits within a single segment and validate --segment option in client tools.
* Fix jobs getting stuck in COMPLETING state when PrologFlags=RunInJob is configured by passing EpilogMsgTime to slurmstepd.
* Fix external nodes incorrectly marked as not responding after state transitions such as drain/undrain or resume.
* Fix issue where non-stepmgr extern steps where trying to delete jobs from the fabric manager on job completion.
* Only initialize switch/hpe_slignshot collectives on the slurmctld and slurmstepd stepmgr.
* Report specific topology rejection reasons for pending jobs instead of generic "Resources" in scontrol/squeue output.
* Slurm cgroup/v2 paths are now constructed using the SLUID instead of the numeric job id.
* Add support for SLUID in all Slurm CLI tools and jobcomp plugins.
* Fix slurmctld segfault when scheduling on gres reservations after restarting slurmctld.
* srun - Add --ignore-signals option to prevent forwarding specified signals to running tasks.
* Ensure that a request for zero licenses does not prevent a job from running when all licenses are in-use or reserved.
* Show node as REBOOT_ISSUED when rebooting due to licenses or --reboot.
* Add HealthCheckNodeState=REBOOT_ONLY option to run the HealthCheckProgram only when a node reports a reboot.
* slurmctld - Fix crash on startup due to race condition when I/O is processed before the connection (conn) plugin finishes initialization.
* slurmdbd - Fix crash from race condition during shutdown when a persistent connection closes its database connection after the accounting_storage plugin has already unloaded.
* slurmctld - Fix reoccurring reservation overlap check that failed to detect conflicts with future occurrences across Daylight Saving Time transitions.
* slurmctld - Fix incorrect error messages from reoccurring reservation overlap sanity checks.
* Update namespage_g_stepd_delete() API call to accept a stepd_step_rec_t instead of just the job id.
* Prevent deadlock when replacing nodes in reservations.
* Fix slow scheduling for multi-segment jobs with topology/block when blocks have fewer available nodes than the requested segment size.
* Heterogeneous jobs are now validated against all applicable limits even when different for each component.
* srun: add --exclusive=allocation to allow exclusive node allocation for job initiation, but does not enable --exact.  Allows sharing of CPU resources between tasks assigned to same node.
* serializer/url-encoded - Allow non-NULL terminated strings to be passed to serialize_p_string_to_data().
* serializer/yaml - Prevent fataling if the size of a yaml configuration file is a multiple of 4096 bytes.
* slurmrestd - Add mem_update_delay and mem_update_margin to job submission to the following endpoints: GET /slurm/v0.0.45/job/submit GET /slurm/v0.0.45/job/allocate POST /slurm/v0.0.45/job/{job_id}
* slurmrestd - Add mem_update_delay and mem_update_margin to job info to the following endpoints: GET /slurm/v0.0.45/jobs GET /slurm/v0.0.45/job/{job_id}
* Add --mem-update option to sbatch/salloc/srun to automatically reduce a job's memory limit after a configured delay based on actual RSS usage. Memory reduction for running jobs is also available via scontrol update job MinMemoryNode.
* Set the in-memory QOS priority to 0 after INFINITY is handled by slurmdbd.
* acct_gather_profile/influxdb - Fix ProfileInfluxDBDefault to default to None as documented.
* acct_gather_profile/influxdb - Don't send empty HTTP POSTs to InfluxDB at the end of unprofiled steps.
* acct_gather_profile/influxdb - Make ProfileInfluxDBRTPolicy optional. When unset, InfluxDB writes to the default retention policy.
* acct_gather_profile/influxdb - Add ProfileInfluxDBFlags=grouped_fields which emits one series per measurement (task, network, filesystem, energy) with all fields sharing a common tag set, rather than one series per field. This reduces series cardinality and eliminates field name ambiguity between plugins. Special step identifiers (batch, extern, interactive) render as human-readable names in the step tag.
* acct_gather_profile/influxdb - Add ProfileInfluxDBExtraTags to attach cluster, sluid, uid and/or user tags to every measurement. Requires ProfileInfluxDBFlags=grouped_fields.
* job_submit/lua - Expose the job_desc's core_spec and thread_spec.
* lua - Expose the job record's core_spec and thread_spec.
* slurmrestd - Modified select_type field to match slurm.conf naming in the following endpoints: GET /slurm/v0.0.45/partitions GET /slurm/v0.0.45/partition/{partition_name}
* squeue - Modified select_type field to match slurm.conf naming in the '--json' and '--yaml' outputs for partitions.
* scontrol - Modified select_type field to match slurm.conf naming in the '--json' and '--yaml' outputs for partitions.
* slurmrestd - Modified select_type field to match slurm.conf naming in the following endpoints: GET /slurm/v0.0.45/jobs GET /slurm/v0.0.45/job/{job_id}
* squeue - Modified select_type field to match slurm.conf naming in the '--json' and '--yaml' outputs for jobs.
* scontrol - Modified select_type field to match slurm.conf naming in the '--json' and '--yaml' outputs for jobs.
* scontrol - Add support for the following: scontrol show config --json scontrol show config --yaml
* slurmrestd - Add new endpoint to query loaded configuration: GET /slurm/v0.0.45/conf
* Remove need for using cgroup logic to determine newest job for pam_slurm_adopt.
* Fix the formatting of array job ids returned in error messages from the following RPCs: REQUEST_UPDATE_JOB, REQUEST_SUSPEND, and REQUEST_JOB_REQUEUE.
* slurmrestd - Add following endpoint to allow for requeuing a job: GET /slurm/v0.0.45/job/{job_id}/requeue
* slurmrestd - Add following endpoint to allow for requeuing a job: POST /slurm/v0.0.45/jobs/requeue
* Only build and install the html documentation with make html and make install-html respectively.
* ExclusiveTopo now implies Oversubscribe=Exclusive.
* Exclusive=[NO|NODE|USER|TOPO] replaces ExclusiveUser and ExclusiveTopo in slurm.conf when defining partitions.
* squeue, sinfo, and sview show oversubscribe and exclusive consistently; job and ResumeProgram environments export SLURM_JOB_OVERSUBSCRIBE and SLURM_JOB_EXCLUSIVE.
* Add exclusive to the SLURM_RESUME_FILE.
* slurmrestd - Add the following endpoint to query slurmdb config: GET /slurmdb/{data_parser}/conf
* sacctmgr - Add mime-type support for dumping config sacctmgr show config --json sacctmgr show config --yaml
* slurmstepd - Fix segfault when multiple terminate RPCs race with unkillable process monitor.
* slurmctld - Add 'GET /v0.0.45/conf' endpoint to query current configuration.
* slurmd - Add 'GET /v0.0.45/conf' endpoint to query current configuration.
* oci.conf - Add %Z expansion pattern to the step's original working directory.
* Add Exclusive and Oversubscribe fields to slurmdbd
* Add new option (Autodetect=full) where slurm tries each plugin until it finds a gpu.
* Enable automatic GPU detection for dynamic nodes created with slurmd -Z.
* Add `SharedPool` flag for use when creating new slurmdb Resources. Enables multiple clusters to fully share the set of remote licenses.
* Fix gcc-16 build errors.
* Add PowerAction as the way to specify distinct power up/down scripts. Power down scripts can now be run on the controller or compute host.
* Add 'force' option to scontrol power up <node>, allowing admins to ignore typical checks when manually powering up a node.
* Add force option to scontrol reboot which ignores some checks, resets power and reboot states, and then actually reboots the nodes.
* Allow PowerActions for scontrol reboot and RebootProgram.
* Fix slurmstepd crash in jobacctinfo_aggregate() handling when SlurmctldParameters=enable_stepmgr and JobAcctGatherType=jobacct_gather/none are set.
* Add topology/torus3d plugin for 3D torus network topologies. Supports placement-aware scheduling of contiguous sub-cubes, configurable via topology.yaml with torus dimensions, node regions, and placement shapes. Includes --segment support for multi-placement jobs and torus3d{}/torus3dwith{} hostlist functions.
* Send SIGCONT+SIGTERM+SIGKILL instead of SIGKILL when a PMI-1 client calls PMI_Abort(). In PMI1 the client is directly contacting slurmstepd to terminate the step.
* Send a SIGCONT+SIGTERM+SIGKILL instead of just a SIGKILL when a task calls PMI2_Abort(). This also covers PMI1 server side change.
* Send SIGCONT, SIGTERM and SIGKILL to the remaining tasks after a task has returned with a non-zero return code, crashed or called PMIx_Abort() instead of sending just a SIGKILL. This allows tasks to catch TERM signal and do proper cleanup. KillWait will be honored when the task does not end with the TERM signal.
* burst_buffer/lua - Expose oversubscribe and exclusive values.
* burst_buffer/lua - remove the job_info.shared accessor. This has been replaced by job_info.oversubscribe and job_info.exclusive.
* data_parser/v0.0.45 - The 'shared' field on jobs is deprecated; use 'oversubscribe' and 'exclusive' instead.
* PerlAPI - Remove job_info_t.shared.
* Fix slurmd >= 25.05 crash on HetJob step launches from srun <= 24.11.
* Do not allocate maintenance nodes to new reservations.
* Restore the ability for srun --test-only --jobid=# to get the estimated start time of an existing pending job.
* No longer reset the estimated start time to 0 of the job targeted by srun --test-only --jobid=#. Instead keep the estimated start time set by the backfill scheduler.
* Fix bitmap memory leak on node name resolution error when updating AvailableFeatures on a node.
* Fixed bug where an update to AvailableFeatures gives an "Invalid argument" error when trying to update "NodeName=ALL".
* srun - Fixed minor memory leaks from job description message.
* topology/flat - Add alpha_step_rank option to sort step nodes alphabetically by name when picking step nodes and laying out tasks.
* Fixed exit code of sh5util with -h and -V
* sacctmgr - when running an interactive archive dump, use the duration from slurmdbd.conf when none is given.
* Allow tokens used with auth/jwt to provide full identity info. This complements the "use_client_ids" support for auth/slurm to allow the Slurm control plane to be operated without directory services.
* Fix spelling of "TDB" to "TBD" when printing pending step ids.
* Implement async job steps, enabling stepmgr to queue, launch, and manage job steps.
* Use close_range() syscall to close file descriptors when launching new processes.
* namespace/linux - Add support for custom mount options and paths for each target directory.
