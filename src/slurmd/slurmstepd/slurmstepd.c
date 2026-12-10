/*****************************************************************************\
 *  src/slurmd/slurmstepd/slurmstepd.c - Slurm job-step manager.
 *****************************************************************************
 *  Copyright (C) 2002-2007 The Regents of the University of California.
 *  Copyright (C) 2008-2009 Lawrence Livermore National Security.
 *  Produced at Lawrence Livermore National Laboratory (cf, DISCLAIMER).
 *  Written by Danny Auble <da@llnl.gov>
 *  and Christopher Morrone <morrone2@llnl.gov>.
 *  CODE-OCEC-09-009. All rights reserved.
 *
 *  This file is part of Slurm, a resource management program.
 *  For details, see <https://slurm.schedmd.com/>.
 *  Please also read the included file: DISCLAIMER.
 *
 *  Slurm is free software; you can redistribute it and/or modify it under
 *  the terms of the GNU General Public License as published by the Free
 *  Software Foundation; either version 2 of the License, or (at your option)
 *  any later version.
 *
 *  In addition, as a special exception, the copyright holders give permission
 *  to link the code of portions of this program with the OpenSSL library under
 *  certain conditions as described in each individual source file, and
 *  distribute linked combinations including the two. You must obey the GNU
 *  General Public License in all respects for all of the code used other than
 *  OpenSSL. If you modify file(s) with this exception, you may extend this
 *  exception to your version of the file(s), but you are not obligated to do
 *  so. If you do not wish to do so, delete this exception statement from your
 *  version.  If you delete this exception statement from all source files in
 *  the program, then also delete it here.
 *
 *  Slurm is distributed in the hope that it will be useful, but WITHOUT ANY
 *  WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
 *  FOR A PARTICULAR PURPOSE.  See the GNU General Public License for more
 *  details.
 *
 *  You should have received a copy of the GNU General Public License along
 *  with Slurm; if not, write to the Free Software Foundation, Inc.,
 *  51 Franklin Street, Fifth Floor, Boston, MA 02110-1301  USA.
\*****************************************************************************/

#include "config.h"

#include <signal.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>
#include <poll.h>

#include "src/common/assoc_mgr.h"
#include "src/common/cpu_frequency.h"
#include "src/common/fd.h"
#include "src/common/forward.h"
#include "src/common/macros.h"
#include "src/common/node_features.h"
#include "src/common/port_mgr.h"
#include "src/common/probes.h"
#include "src/common/read_config.h"
#include "src/common/run_command.h"
#include "src/common/setproctitle.h"
#include "src/common/slurm_protocol_api.h"
#include "src/common/slurm_protocol_pack.h"
#include "src/common/slurm_rlimits_info.h"
#include "src/common/spank.h"
#include "src/common/stepd_api.h"
#include "src/common/stepd_proxy.h"
#include "src/common/threadpool.h"
#include "src/common/workerpool.h"
#include "src/common/xmalloc.h"
#include "src/common/xstring.h"

#include "src/conmgr/conmgr.h"

#include "src/interfaces/acct_gather_energy.h"
#include "src/interfaces/acct_gather_profile.h"
#include "src/interfaces/auth.h"
#include "src/interfaces/certgen.h"
#include "src/interfaces/cgroup.h"
#include "src/interfaces/conn.h"
#include "src/interfaces/gpu.h"
#include "src/interfaces/gres.h"
#include "src/interfaces/hash.h"
#include "src/interfaces/hres.h"
#include "src/interfaces/jobacct_gather.h"
#include "src/interfaces/mpi.h"
#include "src/interfaces/namespace.h"
#include "src/interfaces/prep.h"
#include "src/interfaces/proctrack.h"
#include "src/interfaces/relay_io.h"
#include "src/interfaces/runtime.h"
#include "src/interfaces/select.h"
#include "src/interfaces/switch.h"
#include "src/interfaces/task.h"
#include "src/interfaces/topology.h"

#include "src/slurmd/common/privileges.h"
#include "src/slurmd/common/set_oomadj.h"
#include "src/slurmd/common/slurmd_common.h"
#include "src/slurmd/common/slurmstepd_init.h"
#include "src/slurmd/slurmd/slurmd.h"
#include "src/slurmd/slurmstepd/mgr.h"
#include "src/slurmd/slurmstepd/req.h"
#include "src/slurmd/slurmstepd/slurmstepd.h"
#include "src/slurmd/slurmstepd/slurmstepd_job.h"

#include "src/stepmgr/stepmgr.h"

#define DEF_WORKPOOL_THREAD_COUNT 4

static int _init_from_slurmd(int sock, char **argv, slurm_addr_t **_cli,
			     slurm_msg_t **_msg, int *runtime_idx);

static void _send_ok_to_slurmd(int sock);
static void _send_fail_to_slurmd(int sock, int rc);
static void _got_ack_from_slurmd(int);
static int _step_setup(slurm_addr_t *cli, slurm_msg_t *msg, int runtime_idx);
#ifdef MEMORY_LEAK_DEBUG
static void _step_cleanup(slurm_msg_t *msg, int rc);
#endif
static void _process_cmdline(int argc, char **argv);

static pthread_mutex_t cleanup_mutex = PTHREAD_MUTEX_INITIALIZER;

/* global variable */
uint32_t slurm_daemon = IS_SLURMSTEPD;
stepd_step_rec_t *step = NULL;
slurmd_conf_t * conf;
extern char  ** environ;

list_t *job_list = NULL;
job_record_t *job_step_ptr = NULL;
list_t *job_node_array = NULL;
time_t last_job_update = 0;
bool time_limit_thread_shutdown = false;
pthread_t time_limit_thread_id = 0;

/*
 * Cached het leader stepmgr host, used only by _remote_get_het_step_id().
 * Seeded from the launch cred at extern step init (best effort); otherwise
 * populated on first call via the ctld reroute response. Access is
 * serialized by the caller's stepmgr_mutex.
 */
static char *stepmgr_leader_nodename = NULL;

static int _foreach_ret_data_info(void *x, void *arg)
{
	int rc;
	ret_data_info_t *ret_data_info = x;

	if ((rc = slurm_get_return_code(ret_data_info->type,
					ret_data_info->data))) {
		error("stepmgr failed to send message %s: rc=%d(%s)",
		      rpc_num2string(ret_data_info->type), rc,
		      slurm_strerror(rc));
		return SLURM_ERROR;
	}

	return SLURM_SUCCESS;
}

/*
 * Push a step created at wake to the srun waiting for it, once that srun has
 * proven which user it runs as and that it is waiting on this very step. A
 * listener port is reusable, so first send SRUN_STEP_ALLOC_CHECK naming the
 * step, and only hand over the step's credential if the process that answers
 * authenticates as the job's user and confirms it waits on this step: a
 * uid-only check can be satisfied by relaying the check to another of the
 * user's queued sruns.
 * IN msg - SRUN_STEP_ALLOCATED message to deliver
 * IN r_uid - uid the step's job runs as
 * RET true if an authenticated srun took the step
 */
static bool _send_step_alloc(slurm_msg_t *msg, uid_t r_uid)
{
	step_create_resp_msg_t *resp = msg->data;
	conn_t *conn = slurm_open_msg_conn(&msg->address, msg->tls_cert);
	step_alloc_check_msg_t check = { .step_id = resp->step_id };
	slurm_msg_t check_msg;
	slurm_msg_t resp_msg;
	bool delivered = false;

	if (!conn)
		return false;

	slurm_msg_t_init(&check_msg);
	check_msg.address = msg->address;
	check_msg.msg_type = SRUN_STEP_ALLOC_CHECK;
	check_msg.protocol_version = msg->protocol_version;
	check_msg.data = &check;
	slurm_msg_set_r_uid(&check_msg, r_uid);

	slurm_msg_t_init(&resp_msg);

	if (slurm_send_node_msg(conn, &check_msg) < 0) {
		log_flag(NET, "%s: [%pA] could not check the srun waiting for %ps: %m",
			 __func__, &msg->address, &resp->step_id);
	} else if (slurm_receive_msg(conn, &resp_msg,
				     (slurm_conf.msg_timeout * MSEC_IN_SEC),
				     false)) {
		log_flag(NET, "%s: [%pA] no answer from the srun waiting for %ps: %m",
			 __func__, &msg->address, &resp->step_id);
	} else if ((resp_msg.msg_type != RESPONSE_SLURM_RC) || !resp_msg.data ||
		   (((return_code_msg_t *) resp_msg.data)->return_code !=
		    SLURM_SUCCESS)) {
		/*
		 * Includes the srun that re-sent the create and launched
		 * before this push reached it: the ordinary lost-push race.
		 */
		log_flag(NET, "%s: [%pA] refused the push check for %ps: not the srun waiting on it",
			 __func__, &msg->address, &resp->step_id);
	} else if (!resp_msg.auth.ids_set) {
		error("Security violation, [%pA] holding the srun listener for %ps accepted the push check without authenticating",
		      &msg->address, &resp->step_id);
	} else if (resp_msg.auth.uid != r_uid) {
		error("Security violation, [%pA] holding the srun listener for %ps answered as uid %u, expected uid %u",
		      &msg->address, &resp->step_id, resp_msg.auth.uid, r_uid);
	} else {
		delivered = (slurm_send_node_msg(conn, msg) >= 0);
	}

	slurm_free_msg_members(&resp_msg);
	conn_g_destroy(conn, true);

	return delivered;
}

static void *_rpc_thread(void *data)
{
	bool srun_agent = false;
	agent_arg_t *agent_arg_ptr = data;
	slurm_msg_t msg;
	slurm_msg_t_init(&msg);

	msg.data = agent_arg_ptr->msg_args;
	msg.flags = agent_arg_ptr->msg_flags;
	msg.msg_type = agent_arg_ptr->msg_type;
	msg.protocol_version = agent_arg_ptr->protocol_version;
	if (agent_arg_ptr->resolve_hostlist)
		msg.forward.alias_addrs.resolve_nodes =
			hostlist_ranged_string_xmalloc(
				agent_arg_ptr->resolve_hostlist);
	msg.tls_cert = xstrdup(agent_arg_ptr->tls_cert);

	slurm_msg_set_r_uid(&msg, agent_arg_ptr->r_uid);

	srun_agent = ((msg.msg_type == SRUN_PING) ||
		      (msg.msg_type == SRUN_JOB_COMPLETE) ||
		      (msg.msg_type == SRUN_STEP_MISSING) ||
		      (msg.msg_type == SRUN_STEPS_DRAINED) ||
		      (msg.msg_type == SRUN_STEP_SIGNAL) ||
		      (msg.msg_type == SRUN_TIMEOUT) ||
		      (msg.msg_type == SRUN_USER_MSG) ||
		      (msg.msg_type == RESPONSE_RESOURCE_ALLOCATION) ||
		      (msg.msg_type == SRUN_NODE_FAIL));

	if (agent_arg_ptr->addr) {
		msg.address = *agent_arg_ptr->addr;

		if ((msg.msg_type == SRUN_JOB_COMPLETE) ||
		    (msg.msg_type == SRUN_STEPS_DRAINED) ||
		    (msg.msg_type == SRUN_STEP_SIGNAL)) {
			slurm_send_msg_maybe(&msg);
		} else if (msg.msg_type == SRUN_STEP_ALLOCATED) {
			step_create_resp_msg_t *resp = msg.data;
			bool delivered =
				_send_step_alloc(&msg, agent_arg_ptr->r_uid);

			slurm_mutex_lock(&stepmgr_mutex);
			if (delivered) {
				/*
				 * Push delivered; srun drives the launch
				 * from here, so clear the provisional mark.
				 */
				stepmgr_step_alloc_delivered(&resp->step_id);
			} else {
				/*
				 * srun's listener is gone, answered as the
				 * wrong user, or the send broke, so it will
				 * never launch this step: reap it now and free
				 * its CPUs/ports for the next pending step.
				 */
				stepmgr_step_alloc_failed(&resp->step_id);
			}
			slurm_mutex_unlock(&stepmgr_mutex);
		} else if (slurm_send_only_node_msg(&msg) && !srun_agent) {
			error("failed to send message type %d/%s",
			      msg.msg_type, rpc_num2string(msg.msg_type));
		}
	} else {
		list_t *ret_list = NULL;
		if (!(ret_list = start_msg_tree(agent_arg_ptr->hostlist,
						&msg, 0))) {
			error("%s: no ret_list given", __func__);
		} else {
			list_for_each(ret_list, _foreach_ret_data_info, NULL);
			FREE_NULL_LIST(ret_list);
		}
	}

	destroy_forward(&msg.forward);
	purge_agent_args(agent_arg_ptr);

	return NULL;
}

static void _agent_queue_request(agent_arg_t *agent_arg_ptr)
{
	slurm_thread_create_detached(NULL, _rpc_thread, agent_arg_ptr);
}

extern job_record_t *find_job(const slurm_step_id_t *step_id)
{
	return job_step_ptr;
}

extern job_record_t *find_job_record(uint32_t job_id)
{
	xassert(job_step_ptr);

	return job_step_ptr;
}

/*
 * The stepmgr manages one job, and an array task is its own job record there,
 * so the task id resolves to the same record the other lookups return.
 * IN array_job_id - unused, the stepmgr has a single job
 * IN array_task_id - unused, the stepmgr has a single job
 * RET the job this stepmgr manages
 */
extern job_record_t *find_job_array_rec(uint32_t array_job_id,
					uint32_t array_task_id)
{
	xassert(job_step_ptr);

	return job_step_ptr;
}

static uint64_t _job_mem_query_usage(void)
{
	slurm_msg_t req_msg;
	list_t *ret_list = NULL;
	list_itr_t *ret_itr;
	ret_data_info_t *ret_data = NULL;
	job_mem_usage_msg_t req;
	job_mem_usage_resp_msg_t *resp;
	uint64_t mem_usage = 0;
	char *nodes;

	slurm_mutex_lock(&stepmgr_mutex);
	req.step_id = STEP_ID_FROM_JOB_RECORD(job_step_ptr);

	slurm_msg_t_init(&req_msg);
	slurm_msg_set_r_uid(&req_msg, SLURM_AUTH_UID_ANY);
	req_msg.msg_type = REQUEST_JOB_MEM_USAGE;
	req_msg.data = &req;
	req_msg.protocol_version = job_step_ptr->start_protocol_ver;
	nodes = xstrdup(job_step_ptr->nodes);
	slurm_mutex_unlock(&stepmgr_mutex);

	ret_list = slurm_send_recv_msgs(nodes, &req_msg, 0);
	xfree(nodes);

	if (ret_list == NULL) {
		error("slurm_send_recv_msgs failed miserably: %m");
		return 0;
	}

	ret_itr = list_iterator_create(ret_list);
	while ((ret_data = list_next(ret_itr))) {
		if (ret_data->type != RESPONSE_JOB_MEM_USAGE) {
			mem_usage = 0;
			break;
		}

		resp = ret_data->data;
		mem_usage = MAX(mem_usage, resp->mem_usage);
	}
	list_iterator_destroy(ret_itr);
	FREE_NULL_LIST(ret_list);

	return mem_usage;
}

static uint64_t _job_mem_local_usage(void)
{
	jobacctinfo_t *jobacct = jobacctinfo_create(NULL);
	uint64_t mem_usage = 0;

	if (!jobacct)
		return 0;

	jobacct_gather_stat_job(jobacct);
	jobacctinfo_getinfo(jobacct, JOBACCT_DATA_TOT_RSS, &mem_usage,
			    SLURM_PROTOCOL_VERSION);

	if (mem_usage != INFINITE64) {
		mem_usage /= 1048576; /* B to MiB */
		mem_usage = MAX(mem_usage, 1);
	} else {
		mem_usage = 0;
	}

	jobacctinfo_destroy(jobacct);

	return mem_usage;
}

static void *_mem_auto_reduce(void *args)
{
	slurm_msg_t req_msg;
	list_t *ret_list = NULL;
	list_itr_t *ret_itr;
	ret_data_info_t *ret_data = NULL;
	update_job_mem_msg_t req;
	uint64_t new_mem;
	uint16_t margin = 0;
	bool one_node = false;
	uint64_t orig_mem = 0;
	char *nodes;
	int rc = SLURM_SUCCESS;

	slurm_mutex_lock(&stepmgr_mutex);
	one_node = (job_step_ptr->node_cnt == 1);
	margin = job_step_ptr->details->mem_update_margin;
	if (job_step_ptr->details->pn_min_memory & MEM_PER_CPU) {
		job_resources_t *job_res = job_step_ptr->job_resrcs;
		if (!job_res || !job_res->memory_allocated) {
			slurm_mutex_unlock(&stepmgr_mutex);
			error("%s: no job resources, skipping", __func__);
			return NULL;
		}
		orig_mem = 0;
		for (int i = 0; i < job_res->nhosts; i++)
			orig_mem = MAX(orig_mem, job_res->memory_allocated[i]);
	} else {
		orig_mem = job_step_ptr->details->pn_min_memory;
	}
	slurm_mutex_unlock(&stepmgr_mutex);

	if (time_limit_thread_shutdown) {
		debug("%s: shutdown before usage query", __func__);
		return NULL;
	}

	if (one_node)
		new_mem = _job_mem_local_usage();
	else
		new_mem = _job_mem_query_usage();

	if (!new_mem) {
		/* Auto reduce is not supported with jobacct_gather/linux */
		info("%s: incomplete memory usage data, skipping resize",
		     __func__);
		return NULL;
	}

	info("%s: usage=%"PRIu64"MiB orig=%"PRIu64"MiB margin=%u%%",
	     __func__, new_mem, orig_mem, margin);

	new_mem = new_mem * (100 + margin) / 100;
	new_mem = MAX(new_mem, orig_mem / 10);
	new_mem = MAX(new_mem, 1);

	if (new_mem >= orig_mem) {
		info("%s: computed limit %"PRIu64"MiB >= current %"PRIu64"MiB, skipping",
		     __func__, new_mem, orig_mem);
		return NULL;
	}

	info("%s: reducing memory to %"PRIu64"MiB", __func__, new_mem);

	if (time_limit_thread_shutdown) {
		debug("%s: shutdown before sending update to nodes", __func__);
		return NULL;
	}

	slurm_msg_t_init(&req_msg);
	slurm_msg_set_r_uid(&req_msg, SLURM_AUTH_UID_ANY);
	req_msg.msg_type = REQUEST_UPDATE_JOB_MEM;

	slurm_mutex_lock(&stepmgr_mutex);
	req.step_id = STEP_ID_FROM_JOB_RECORD(job_step_ptr);
	req.job_mem_per_node = new_mem;
	req.notify_ctld = false;
	req_msg.data = &req;
	req_msg.protocol_version = job_step_ptr->start_protocol_ver;
	nodes = xstrdup(job_step_ptr->nodes);
	slurm_mutex_unlock(&stepmgr_mutex);

	ret_list = slurm_send_recv_msgs(nodes, &req_msg, 0);
	xfree(nodes);

	if (ret_list == NULL) {
		error("%s: slurm_send_recv_msgs failed: %m", __func__);
		return NULL;
	}

	ret_itr = list_iterator_create(ret_list);
	while ((ret_data = list_next(ret_itr))) {
		rc = slurm_get_return_code(ret_data->type, ret_data->data);
		if (rc)
			break;
	}
	list_iterator_destroy(ret_itr);
	FREE_NULL_LIST(ret_list);

	if (rc != SLURM_SUCCESS) {
		error("%s: node update failed, memory resize incomplete: %s", __func__,
		      slurm_strerror(rc));
		return NULL;
	}

	if (time_limit_thread_shutdown) {
		debug("%s: shutdown before notifying slurmctld", __func__);
		return NULL;
	}

	slurm_mutex_lock(&stepmgr_mutex);
	rc = notify_slurmctld_mem_update_fini(&req.step_id, new_mem,
					      SLURM_SUCCESS, true);
	slurm_mutex_unlock(&stepmgr_mutex);

	if (rc != SLURM_SUCCESS)
		error("%s: failed to notify slurmctld: %s", __func__,
		      slurm_strerror(rc));

	return NULL;
}

static void *_step_time_limit_thread(void *data)
{
	time_t now;
	time_t mem_update_time;
	pthread_t mem_reduce_tid = 0;

	xassert(job_step_ptr);

	slurm_mutex_lock(&stepmgr_mutex);
	mem_update_time = job_step_ptr->details->mem_update_delay * 60;
	if (mem_update_time) {
		mem_update_time += job_step_ptr->start_time;
	}
	slurm_mutex_unlock(&stepmgr_mutex);

	while (!time_limit_thread_shutdown) {
		now = time(NULL);
		slurm_mutex_lock(&stepmgr_mutex);
		list_for_each(job_step_ptr->step_list,
			      check_job_step_time_limit, &now);
		slurm_mutex_unlock(&stepmgr_mutex);

		if (mem_update_time && (mem_update_time < now)) {
			slurm_thread_create(NULL, &mem_reduce_tid,
					    _mem_auto_reduce, NULL);
			mem_update_time = 0;
		}

		sleep(1);
	}

	slurm_thread_join(mem_reduce_tid);
	return NULL;
}

/*
 * Make node_name resolvable before it is used as an RPC address. A cloud or
 * future node can be present with a placeholder address, so a conf-table hit
 * is not enough.
 */
static void _resolve_add_addr(char *node_name)
{
	if (!node_name)
		return;

	(void) slurm_conf_resolve_addrs(node_name);
}

/*
 * _remote_get_het_step_id - RPC to the het leader's REQUEST_HET_STEP_ID.
 *
 * First call goes to slurmctld which replies with RESPONSE_SLURM_REROUTE_MSG
 * carrying the leader's batch_host. The nodename is cached in
 * stepmgr_leader_nodename (serialized by the caller's stepmgr_mutex) and
 * reused on subsequent calls that go directly to the leader stepd via slurmd.
 * The cache may also be pre-seeded from the launch cred at extern step init
 * (see _init_stepmgr()).
 *
 * NOTE: stepmgr_mutex is held by the caller across the RPCs below, which
 * stalls other stepmgr RPCs on this stepd by up to MessageTimeout per hop.
 */
static int _remote_get_het_step_id(uint32_t het_job_id, uint32_t *step_id_out)
{
	int rc = SLURM_SUCCESS;
	het_step_id_msg_t req = { .step_id = SLURM_STEP_ID_INITIALIZER };
	slurm_msg_t req_msg, resp_msg;

	req.step_id.job_id = het_job_id;
	req.step_id.step_id = NO_VAL;
	req.step_id.step_het_comp = NO_VAL;

	slurm_msg_t_init(&req_msg);
	req_msg.msg_type = REQUEST_HET_STEP_ID;
	req_msg.data = &req;

	slurm_msg_t_init(&resp_msg);

	if (!stepmgr_leader_nodename) {
		if (slurm_send_recv_controller_msg(&req_msg, &resp_msg, NULL) <
		    0) {
			rc = SLURM_ERROR;
			goto done;
		}
		if (resp_msg.msg_type == RESPONSE_SLURM_REROUTE_MSG) {
			reroute_msg_t *rr_msg = resp_msg.data;
			stepmgr_leader_nodename = rr_msg->stepmgr;
			rr_msg->stepmgr = NULL;

			if (!stepmgr_leader_nodename) {
				rc = SLURM_ERROR;
				goto done;
			}
		} else if (resp_msg.msg_type == RESPONSE_SLURM_RC) {
			rc = ((return_code_msg_t *) resp_msg.data)->return_code;
			if (rc == SLURM_SUCCESS)
				rc = SLURM_ERROR;
			goto done;
		} else {
			error("%s: unexpected ctld response %s", __func__,
			      rpc_num2string(resp_msg.msg_type));
			rc = SLURM_ERROR;
			goto done;
		}

		slurm_free_msg_members(&resp_msg);
	}

	slurm_msg_set_r_uid(&req_msg, slurm_conf.slurmd_user_id);

	/*
	 * Resolve here rather than where the cache is seeded. A pre-seeded
	 * name is set in _init_stepmgr(), before the plugins needed to ask
	 * slurmctld are initialized.
	 */
	_resolve_add_addr(stepmgr_leader_nodename);

	if (slurm_conf_get_addr(stepmgr_leader_nodename, &req_msg.address,
				req_msg.flags)) {
		error("%s: cannot get leader stepmgr %s", __func__,
		      stepmgr_leader_nodename);
		xfree(stepmgr_leader_nodename);
		rc = SLURM_ERROR;
		goto done;
	}

	if (slurm_send_recv_node_msg(&req_msg, &resp_msg, 0)) {
		rc = SLURM_ERROR;
		goto done;
	}

	switch (resp_msg.msg_type) {
	case RESPONSE_HET_STEP_ID:
	{
		het_step_id_msg_t *resp = resp_msg.data;
		*step_id_out = resp->step_id.step_id;
		break;
	}
	case RESPONSE_SLURM_RC:
		rc = ((return_code_msg_t *) resp_msg.data)->return_code;
		if (rc == SLURM_SUCCESS)
			rc = SLURM_ERROR;
		break;
	default:
		error("%s: unexpected response %s", __func__,
		      rpc_num2string(resp_msg.msg_type));
		rc = SLURM_ERROR;
		break;
	}

done:
	slurm_free_msg_members(&resp_msg);
	return rc;
}

static int _get_het_step_id(uint32_t het_job_id, uint32_t *step_id_out)
{
	xassert(job_step_ptr);

	/* stepmgr_mutex is already held by the caller (_set_step_id). */

	if (job_step_ptr->job_id == het_job_id) {
		/* I am the leader: allocate from my own counter. */
		*step_id_out = job_step_ptr->next_step_id++;
		return SLURM_SUCCESS;
	}

	return _remote_get_het_step_id(het_job_id, step_id_out);
}

stepmgr_ops_t stepd_stepmgr_ops = {
	.find_job = find_job,
	.find_job_array_rec = find_job_array_rec,
	.find_job_record = find_job_record,
	.job_ending = stepmgr_job_ending,
	.last_job_update = &last_job_update,
	.agent_queue_request = _agent_queue_request,
	.get_het_step_id = _get_het_step_id,
};

static int _foreach_job_node_array(void *x, void *arg)
{
	node_record_t *job_node_ptr = x;
	int *table_index = arg;

	config_record_t *config_ptr =
		config_record_from_node_record(job_node_ptr);

	job_node_ptr->config_ptr = config_ptr;
	insert_node_record_at(job_node_ptr, *table_index);

	(*table_index)++;

	/*
	 * Sanity check to make sure we can take a version we
	 * actually understand.
	 */
	if (job_node_ptr->protocol_version < SLURM_MIN_PROTOCOL_VERSION)
		job_node_ptr->protocol_version = SLURM_MIN_PROTOCOL_VERSION;

	return SLURM_SUCCESS;
}

static void _setup_stepmgr_nodes(void)
{
	int table_index = 0;
	init_node_conf();

	xassert(job_node_array);
	/*
	 * Use job node count (dense table) instead of cluster-wide
	 * node_record_count. Nodes are inserted at sequential positions
	 * 0, 1, 2, ... making the table dense.
	 */
	node_record_count = list_count(job_node_array);
	grow_node_record_table_ptr();
	list_for_each(job_node_array, _foreach_job_node_array, &table_index);
}

static void _init_stepd_stepmgr(void)
{
	if (!job_step_ptr)
		return;

	/*
	 * Build dense node table first so that node_record_count is
	 * job-sized and node_name2bitmap() can rebuild bitmaps using
	 * the local node table.
	 */
	_setup_stepmgr_nodes();

	/*
	 * Rebuild job_ptr->node_bitmap from the hostname string using
	 * the stepmgr's own node table (job-relative indices).
	 */
	FREE_NULL_BITMAP(job_step_ptr->node_bitmap);
	if (node_name2bitmap(job_step_ptr->nodes, false,
			     &job_step_ptr->node_bitmap, NULL))
		fatal("Failed to rebuild job node_bitmap from nodes: %s",
		      job_step_ptr->nodes);

	node_features_build_active_list(job_step_ptr);

	/*
	 * Rebuild job_resrcs->node_bitmap from job_resrcs->nodes using
	 * the stepmgr's node table (mirrors slurmctld's reset_node_bitmap
	 * on restart/reconfig).
	 */
	if (reset_node_bitmap(job_step_ptr))
		fatal("Failed to set resources bitmap");

	stepd_stepmgr_ops.up_node_bitmap = bit_alloc(node_record_count);
	bit_set_all(stepd_stepmgr_ops.up_node_bitmap);
	stepmgr_init(&stepd_stepmgr_ops);
	reserve_port_stepmgr_init(job_step_ptr);

	acct_storage_g_init();

	slurm_thread_create(NULL, &time_limit_thread_id,
			    _step_time_limit_thread, NULL);
}

static void _on_sigalrm(conmgr_callback_args_t conmgr_args, void *arg)
{
	if (conmgr_args.status == CONMGR_WORK_STATUS_CANCELLED)
		return;

	debug("Caught SIGALRM. Ignoring.");
}

static void _on_sigint(conmgr_callback_args_t conmgr_args, void *arg)
{
	if (conmgr_args.status == CONMGR_WORK_STATUS_CANCELLED)
		return;

	info("Caught SIGINT. Shutting down.");
	conmgr_request_shutdown();
}

static void _on_sigterm(conmgr_callback_args_t conmgr_args, void *arg)
{
	if (conmgr_args.status == CONMGR_WORK_STATUS_CANCELLED)
		return;

	info("Caught SIGTERM. Shutting down.");
	conmgr_request_shutdown();
}

static void _on_sigquit(conmgr_callback_args_t conmgr_args, void *arg)
{
	if (conmgr_args.status == CONMGR_WORK_STATUS_CANCELLED)
		return;

	info("Caught SIGQUIT. Shutting down.");
	conmgr_request_shutdown();
}

static void _on_sigtstp(conmgr_callback_args_t conmgr_args, void *arg)
{
	if (conmgr_args.status == CONMGR_WORK_STATUS_CANCELLED)
		return;

	info("Caught SIGTSTP. Ignoring");
}

static void _on_sighup(conmgr_callback_args_t conmgr_args, void *arg)
{
	if (conmgr_args.status == CONMGR_WORK_STATUS_CANCELLED)
		return;

	info("Caught SIGHUP. Ignoring");
}

static void _on_sigusr1(conmgr_callback_args_t conmgr_args, void *arg)
{
	if (conmgr_args.status == CONMGR_WORK_STATUS_CANCELLED)
		return;

	info("Caught SIGUSR1. Ignoring.");
}

static void _on_sigusr2(conmgr_callback_args_t conmgr_args, void *arg)
{
	if (conmgr_args.status == CONMGR_WORK_STATUS_CANCELLED)
		return;

	info("Caught SIGUSR2. Ignoring.");
}

static void _on_sigpipe(conmgr_callback_args_t conmgr_args, void *arg)
{
	if (conmgr_args.status == CONMGR_WORK_STATUS_CANCELLED)
		return;

	info("Caught SIGPIPE. Ignoring.");
}

static void _on_sigttin(conmgr_callback_args_t conmgr_args, void *arg)
{
	if (conmgr_args.status == CONMGR_WORK_STATUS_CANCELLED)
		return;

	debug("Caught SIGTTIN. Ignoring.");
}

static void _on_sigprof(conmgr_callback_args_t conmgr_args, void *arg)
{
	if (conmgr_args.status == CONMGR_WORK_STATUS_CANCELLED)
		return;

	(void) probe_run(true, NULL, NULL, __func__);
}

static void _main_thread_init(void)
{
	sigset_t mask;

	/*
	 * Block SIGCHLD so that we can create a SIGCHLD signalfd later. This
	 * needs to be done before creating any threads so that all threads
	 * inherit this signal mask. This ensures that no threads consume
	 * SIGCHLD, and that a SIGCHLD signalfd can reliably catch SIGCHLD.
	 */
	sigemptyset(&mask);
	sigaddset(&mask, SIGCHLD);
	if (pthread_sigmask(SIG_BLOCK, &mask, NULL) == -1) {
		error("pthread_sigmask() failed: %m");
	}
}

/*
 * Validate step record before initialization
 */
static int _validate_step(void)
{
	/*
	 * --wait-for-children is only supported by the cgroup proctrack plugin.
	 */
	if ((step->flags & LAUNCH_WAIT_FOR_CHILDREN)) {
		char *cgroup_version = autodetect_cgroup_version();
		if (!xstrstr(slurm_conf.proctrack_type, "proctrack/cgroup")) {
			error("Failed to validate step %ps. --wait-for-children requires proctrack/cgroup plugin.",
			      &step->step_id);
			return SLURM_ERROR;
		}
		if (!xstrcmp(cgroup_version, "cgroup/v1")) {
			error("Failed to validate step %ps. --wait-for-children is not supported in cgroup/v1. cgroup/v2 is required.",
			      &step->step_id);
			return SLURM_ERROR;
		}
	}

	return SLURM_SUCCESS;
}

extern int main(int argc, char **argv)
{
	log_options_t lopts = LOG_OPTS_INITIALIZER;
	slurm_addr_t *cli;
	slurm_msg_t *msg;
	int idx = RUNTIME_IDX_INVALID;
	int rc = SLURM_SUCCESS;
	int setup_rc = SLURM_SUCCESS;
	bool only_mem = true;

	probe_init();
	closeall_init();

	_main_thread_init();

	_process_cmdline(argc, argv);

	conf = xmalloc(sizeof(*conf));
	conf->argv = argv;
	conf->argc = argc;
	init_setproctitle(argc, argv);

	log_init(argv[0], lopts, LOG_DAEMON, NULL);

	/* Receive job parameters from the slurmd */
	_init_from_slurmd(STDIN_FILENO, argv, &cli, &msg, &idx);

	/*
	 * auth/slurm calls conmgr_init and we need to apply conmgr params
	 * before conmgr init.
	 */
	if (slurm_conf.slurmstepd_params)
		conmgr_set_params(slurm_conf.slurmstepd_params);

	workerpool_init(0, DEF_WORKPOOL_THREAD_COUNT,
			slurm_conf.slurmstepd_params);
	conmgr_init(0);

	conmgr_add_work_signal(SIGALRM, _on_sigalrm, NULL);
	conmgr_add_work_signal(SIGINT, _on_sigint, NULL);
	conmgr_add_work_signal(SIGTERM, _on_sigterm, NULL);
	conmgr_add_work_signal(SIGQUIT, _on_sigquit, NULL);
	conmgr_add_work_signal(SIGTSTP, _on_sigtstp, NULL);
	conmgr_add_work_signal(SIGHUP, _on_sighup, NULL);
	conmgr_add_work_signal(SIGUSR1, _on_sigusr1, NULL);
	conmgr_add_work_signal(SIGUSR2, _on_sigusr2, NULL);
	conmgr_add_work_signal(SIGPIPE, _on_sigpipe, NULL);
	conmgr_add_work_signal(SIGTTIN, _on_sigttin, NULL);
	conmgr_add_work_signal(SIGPROF, _on_sigprof, NULL);

	conmgr_run(false);

	if ((run_command_init(argc, argv, conf->stepd_loc) != SLURM_SUCCESS) &&
	    conf->stepd_loc && conf->stepd_loc[0])
		fatal("%s: Unable to reliably execute %s",
		      __func__, conf->stepd_loc);

	forward_init();

	/*
	 * Create the stepd_step_rec_t, mostly from info in a
	 * launch_tasks_request_msg_t or a batch_job_launch_msg_t, and validate
	 * the new stepd_step_rec_t before continuing
	 */
	if ((setup_rc = _step_setup(cli, msg, idx)) ||
	    (setup_rc = _validate_step())) {
		/*
		 * Report the specific reason to slurmd, which forwards it to
		 * the client. Keep rc generic: it is also this process' exit
		 * status.
		 */
		rc = SLURM_ERROR;
		_send_fail_to_slurmd(STDOUT_FILENO, setup_rc);
		_got_ack_from_slurmd(STDIN_FILENO);
		goto ending;
	}

	/* Setup the bp token if needed */
	if (slurm_cgroup_conf.constrain_devices &&
	    namespace_g_setup_bpf_token(step)) {
		rc = SLURM_ERROR;
		_send_fail_to_slurmd(STDOUT_FILENO, rc);
		goto ending;
	}

	_init_stepd_stepmgr();

	/*
	 * Connect to the relay before job_manager() runs, so that the first
	 * attempt is made while this process still has privileges and still
	 * shares slurmd's view of the spool directory. A later reconnect runs
	 * on the relay's own thread and gets no such promise, since the step
	 * drops privileges for every thread while it sets the job up. If the
	 * relay cannot be reached, fall back to normal I/O handling rather
	 * than fail the step: output going nowhere would be worse than not
	 * relaying it.
	 */
	if (step->relay_io &&
	    (relay_io_g_init(conf->spooldir) != SLURM_SUCCESS)) {
		error("relay_io failed to init, handling %ps output normally",
		      &step->step_id);
		step->relay_io = false;
	}

	/* fork handlers cause mutexes on some global data structures
	 * to be re-initialized after the fork. */
	slurm_conf_install_fork_handlers();

	/* sets step->msg_handle and step->msgid */
	if (msg_thr_create() == SLURM_ERROR) {
		rc = SLURM_ERROR;
		_send_fail_to_slurmd(STDOUT_FILENO, rc);
		goto ending;
	}

	if (step->step_id.step_id != SLURM_EXTERN_CONT)
		close_slurmd_conn(rc);

	/* slurmstepd is the only daemon that should survive upgrade. If it
	 * had been swapped out before upgrade happened it could easily lead
	 * to SIGBUS at any time after upgrade. Avoid that by locking it
	 * in-memory. */
	if (xstrstr(slurm_conf.launch_params, "slurmstepd_memlock")) {
		int flags = MCL_CURRENT;
		if (xstrstr(slurm_conf.launch_params, "slurmstepd_memlock_all"))
			flags |= MCL_FUTURE;
		if (mlockall(flags) < 0)
			info("failed to mlock() slurmstepd pages: %m");
		else
			debug("slurmstepd locked in memory");
	}

	acct_gather_energy_g_set_data(ENERGY_DATA_STEP_PTR, step);

	/* This does most of the stdio setup, then launches all the tasks,
	 * and blocks until the step is complete */
	rc = job_manager();

	only_mem = false;
ending:
	stepd_cleanup(msg, cli, rc, only_mem);

	forward_fini();

	conmgr_fini();
	workerpool_fini();
	probe_fini();
	return rc;
}

extern void stepd_cleanup(slurm_msg_t *msg, slurm_addr_t *cli, int rc,
			  bool only_mem)
{
	static bool cleanup = false;

	time_limit_thread_shutdown = true;

	slurm_mutex_lock(&cleanup_mutex);

	if (cleanup)
		goto done;

	if (!step) {
		error("%s: step is NULL, skipping cleanup", __func__);
		goto done;
	}

	if (!only_mem && step->batch)
		batch_finish(rc); /* sends batch complete message */

	/*
	 * We must de-register any error handlers that might call
	 * slurm_kill_jobstep() before auth_setuid_lock(), or we could get
	 * deadlocked with an incoming PMIx error, as PMIx_Finalize() will
         * wait for any thread.
         */
	mpi_fini();

	/*
	 * Call auth_setuid_lock after sending the batch_finish message as in
	 * there the auth_g_create function is called, and that function uses
	 * the lock. The lock is needed to ensure that the privileges are not
	 * dropped from a different thread, like X11 shutdown thread.
	 */
	auth_context_lock();

	if (!only_mem) {
		/* signal the message thread to shutdown, and wait for it */
		if (step->msg_handle)
			eio_signal_shutdown(step->msg_handle);
		slurm_thread_join(step->msgid);
	}

	/*
	 * This call is only done once per step since stepd_cleanup is protected
	 * against multiple and concurrent calls.
	 */
	proctrack_g_destroy(step->cont_id);

	runtime_g_cleanup(step->runtime_idx, conf, step);

	if (step->step_id.step_id == SLURM_EXTERN_CONT) {
		if (namespace_g_stepd_delete(step))
			error("namespace_g_stepd_delete(%pI): %m",
			      &step->step_id);
	}

	auth_context_unlock();
	run_command_shutdown();

	/*
	 * join() must be done before _step_cleanup() where job_step_ptr is
	 * freed.
	 */
	slurm_thread_join(time_limit_thread_id);

#ifdef MEMORY_LEAK_DEBUG
	acct_gather_conf_destroy();
	acct_storage_g_fini();

	if (job_step_ptr) {
		xfree(job_step_ptr->resv_ports);
		reserve_port_stepmgr_init(job_step_ptr);
		node_features_free_lists();
	}

	_step_cleanup(msg, rc);

	fini_setproctitle();

	cgroup_conf_destroy();
	hres_g_fini();
	switch_g_fini();
	runtime_g_fini();

	xfree(cli);
	xfree(conf->block_map);
	xfree(conf->block_map_inv);
	xfree(conf->conffile);
	xfree(conf->hostname);
	xfree(conf->logfile);
	xfree(conf->node_name);
	xfree(conf->node_topo_addr);
	xfree(conf->node_topo_pattern);
	xfree(conf->spooldir);
	xfree(conf->stepd_loc);
	xfree(conf->cpu_spec_list);
	xfree(conf);
#endif
	cleanup = true;
done:
	slurm_mutex_unlock(&cleanup_mutex);
	/* skipping lock of step_complete.lock */
	if (rc || step_complete.step_rc) {
		/*
		 * The step_rc can be anything. Slurmstepd usually sets it to
		 * a task exit code. Otherwise, certain plugins will set it
		 * to POSIX errno errors while others use Slurm internal errors.
		 * So we won't translate it.
		 */
		info("%s: done with step (step_rc: %d, slurm_rc: %d - %s)",
		     __func__, step_complete.step_rc, rc, slurm_strerror(rc));
	} else {
		info("done with step");
	}

	conmgr_request_shutdown();
}

extern void close_slurmd_conn(int rc)
{
	debug("%s: sending %d: %s", __func__, rc, slurm_strerror(rc));

	if (rc)
		_send_fail_to_slurmd(STDOUT_FILENO, rc);
	else
		_send_ok_to_slurmd(STDOUT_FILENO);

	_got_ack_from_slurmd(STDIN_FILENO);

	/* Fancy way of closing stdin that keeps STDIN_FILENO from being
	 * allocated to any random file.  The slurmd already opened /dev/null
	 * on STDERR_FILENO for us. */
	dup2(STDERR_FILENO, STDIN_FILENO);

	/* Fancy way of closing stdout that keeps STDOUT_FILENO from being
	 * allocated to any random file.  The slurmd already opened /dev/null
	 * on STDERR_FILENO for us. */
	dup2(STDERR_FILENO, STDOUT_FILENO);
}

static slurmd_conf_t *_read_slurmd_conf_lite(int fd)
{
	int rc;
	int len;
	buf_t *buffer = NULL;
	slurmd_conf_t *confl, *local_conf = NULL;
	int tmp_int = 0;
	list_t *tmp_list = NULL;
	assoc_mgr_lock_t locks = { .tres = WRITE_LOCK };

	/*  First check to see if we've already initialized the
	 *   global slurmd_conf_t in 'conf'. Allocate memory if not.
	 */
	if (conf) {
		confl = conf;
	} else {
		local_conf = xmalloc(sizeof(slurmd_conf_t));
		confl = local_conf;
	}

	safe_read(fd, &len, sizeof(int));

	if ((len <= 0) || (len > MAX_MSG_SIZE)) {
		error("%s: invalid slurmd_conf length %d", __func__, len);
		goto rwfail;
	}

	buffer = init_buf(len);
	safe_read(fd, buffer->head, len);

	rc = unpack_slurmd_conf_lite_no_alloc(confl, buffer);
	if (rc == SLURM_ERROR)
		fatal("slurmstepd: problem with unpack of slurmd_conf");

	rc = unpack_slurm_conf_lite_no_alloc(buffer);
	if (rc == SLURM_ERROR)
		fatal("slurmstepd: problem with unpack of slurm_conf");
	slurm_conf_init_stepd();

	if (slurm_unpack_list(&tmp_list,
			      slurmdb_unpack_tres_rec,
			      slurmdb_destroy_tres_rec,
			      buffer, SLURM_PROTOCOL_VERSION)
	    != SLURM_SUCCESS)
		fatal("slurmstepd: problem with unpack of tres list");

	FREE_NULL_BUFFER(buffer);

	confl->log_opts.prefix_level = 1;
	confl->log_opts.logfile_level = confl->debug_level;

	if (confl->daemonize)
		confl->log_opts.stderr_level = LOG_LEVEL_QUIET;
	else
		confl->log_opts.stderr_level = confl->debug_level;

	if (confl->syslog_debug != LOG_LEVEL_END) {
		confl->log_opts.syslog_level = confl->syslog_debug;
	} else if (!confl->daemonize) {
		confl->log_opts.syslog_level = LOG_LEVEL_QUIET;
	} else if ((confl->debug_level > LOG_LEVEL_QUIET) && !confl->logfile) {
		confl->log_opts.syslog_level = confl->debug_level;
	} else
		confl->log_opts.syslog_level = LOG_LEVEL_FATAL;

	/*
	 * LOGGING BEFORE THIS WILL NOT WORK!  Only afterwards will it show
	 * up in the log.
	 */
	log_alter(confl->log_opts, SYSLOG_FACILITY_DAEMON, confl->logfile);
	log_set_timefmt(slurm_conf.log_fmt, slurm_conf.log_flags);
	debug2("debug level read from slurmd is '%s'.",
		log_num2string(confl->debug_level));

	confl->acct_freq_task = NO_VAL16;
	tmp_int = acct_gather_parse_freq(PROFILE_TASK,
					 slurm_conf.job_acct_gather_freq);
	if (tmp_int != -1)
		confl->acct_freq_task = tmp_int;

	xassert(tmp_list);

	assoc_mgr_lock(&locks);
	assoc_mgr_post_tres_list(tmp_list);
	debug2("%s: slurmd sent %u TRES.", __func__, g_tres_count);
	/* assoc_mgr_post_tres_list destroys tmp_list */
	tmp_list = NULL;
	assoc_mgr_unlock(&locks);

	return (confl);

rwfail:
	FREE_NULL_BUFFER(buffer);
	xfree(local_conf);
	return (NULL);
}

static int _get_jobid_uid_gid_from_env(uint32_t *jobid, uid_t *uid, gid_t *gid)
{
	const char *val;
	char *p;

	if (!(val = getenv("SLURM_JOBID")))
		return error("Unable to get SLURM_JOBID in env!");

	*jobid = (uint32_t) strtoul(val, &p, 10);
	if (*p != '\0')
		return error("Invalid SLURM_JOBID=%s", val);

	if (!(val = getenv("SLURM_UID")))
		return error("Unable to get SLURM_UID in env!");

	*uid = (uid_t) strtoul(val, &p, 10);
	if (*p != '\0')
		return error("Invalid SLURM_UID=%s", val);

	if (!(val = getenv("SLURM_JOB_GID")))
		return error("Unable to get SLURM_JOB_GID in env!");

	*gid = (gid_t) strtoul(val, &p, 10);
	if (*p != '\0')
		return error("Invalid SLURM_JOB_GID=%s", val);

	return SLURM_SUCCESS;
}

static int _handle_spank_mode(int argc, char **argv)
{
	char *prefix = NULL;
	const char *mode = argv[2];
	uid_t uid = (uid_t) -1;
	gid_t gid = (gid_t) -1;
	uint32_t jobid = (uint32_t) -1;
	log_options_t lopts = LOG_OPTS_INITIALIZER;

	/*
	 *  Not necessary to log to syslog
	 */
	lopts.syslog_level = LOG_LEVEL_QUIET;

	/*
	 *  Make our log prefix into spank-prolog: or spank-epilog:
	 */
	xstrfmtcat(prefix, "spank-%s", mode);
	log_init(prefix, lopts, LOG_DAEMON, NULL);
	xfree(prefix);

	/*
	 *  When we are started from slurmd, a lightweight config is
	 *   sent over the stdin fd. If we are able to read this conf
	 *   use it to reinitialize the log.
	 *  It is not a fatal error if we fail to read the conf file.
	 *   This could happen if slurmstepd is run standalone for
	 *   testing.
	 */
	conf = _read_slurmd_conf_lite(STDIN_FILENO);
	close(STDIN_FILENO);

	if (_get_jobid_uid_gid_from_env(&jobid, &uid, &gid))
		return error("spank environment invalid");

	debug("Running spank/%s for jobid [%u] uid [%u] gid [%u]",
	      mode, jobid, uid, gid);

	if (!xstrcmp(mode, "prolog")) {
		if (spank_job_prolog(jobid, uid, gid))
			return -1;
	} else if (!xstrcmp(mode, "epilog")) {
		if (spank_job_epilog(jobid, uid, gid))
			return -1;
	} else {
		error("Invalid mode %s specified!", mode);
		return -1;
	}

	return 0;
}

/* do nothing */
static void _ns_on_sigchld(int signo) {}

/*
 * Reap all adopted processes forever
 *
 * If creating new PID namespaces with namespaces/linux, processes that
 * terminate inside the new PID namespace may become children of this
 * slurmstepd. Such processes that would normally be reaped by the original init
 * process now need to be reaped by this slurmstepd.
 */
static void _reap_adopted_processes(void)
{
	struct sigaction sa = {
		.sa_handler = _ns_on_sigchld,
	};
	sigset_t mask;

	/* Unblock SIGCHLD if sigmask was inherited with it blocked */
	sigemptyset(&mask);
	sigaddset(&mask, SIGCHLD);
	pthread_sigmask(SIG_UNBLOCK, &mask, NULL);

	/*
	 * Override default ignore behavior for SIGCHLD by adding empty handler
	 * function.
	 */
	sigemptyset(&sa.sa_mask);
	sigaction(SIGCHLD, &sa, NULL);

	while (true) {
		/* Block until SIGCHLD (or any signal) is received */
		pause();
		/* Cleanup any terminated processes (if any) */
		while (waitpid(-1, NULL, WNOHANG) > 0)
			;
	}
}

/*
 *  Process special "modes" of slurmstepd passed as cmdline arguments.
 */
static void _process_cmdline(int argc, char **argv)
{
	if ((argc == 2) && !xstrcmp(argv[1], "getenv")) {
		print_rlimits();
		for (int i = 0; environ[i]; i++)
			printf("%s\n", environ[i]);
		exit(0);
	}
	if ((argc == 2) && !xstrcmp(argv[1], "infinity")) {
		set_oom_adj(STEPD_OOM_ADJ);
		(void) poll(NULL, 0, -1);
		exit(0);
	}
	if ((argc == 3) && !xstrcmp(argv[1], "ns_infinity")) {
		char *buf;
		init_setproctitle(argc, argv);
		buf = xstrdup_printf("[%s:%s]", argv[2], "namespace");
		setproctitle("%s", buf);
		xfree(buf);
		set_oom_adj(STEPD_OOM_ADJ);

		_reap_adopted_processes();

		fini_setproctitle();
		exit(0);
	}
	if ((argc == 3) && !xstrcmp(argv[1], "spank")) {
		if (_handle_spank_mode(argc, argv) < 0)
			exit(1);
		exit(0);
	}
	if (run_command_is_launcher(argc, argv)) {
		run_command_launcher(argc, argv);
		_exit(127); /* Should not get here */
	}
}

static void
_send_ok_to_slurmd(int sock)
{
	/*
	 * If running under memcheck, this pipe doesn't work correctly so just
	 * skip it.
	 */
#if (SLURMSTEPD_MEMCHECK != 1)
	int ok = SLURM_SUCCESS;
	safe_write(sock, &ok, sizeof(int));
	return;
rwfail:
	error("Unable to send \"ok\" to slurmd");
#endif
}

static void _send_fail_to_slurmd(int sock, int rc)
{
	/*
	 * If running under memcheck, this pipe doesn't work correctly so just
	 * skip it.
	 */
#if (SLURMSTEPD_MEMCHECK != 1)
	safe_write(sock, &rc, sizeof(int));
	return;
rwfail:
	error("Unable to send \"fail\" to slurmd");
#endif
}

static void
_got_ack_from_slurmd(int sock)
{
	/*
	 * If running under memcheck, this pipe doesn't work correctly so just
	 * skip it.
	 */
#if (SLURMSTEPD_MEMCHECK != 1)
	int ok;
	safe_read(sock, &ok, sizeof(int));
	return;
rwfail:
	error("Unable to receive \"ok ack\" from slurmd");
#endif
}

static void _set_job_log_prefix(slurm_step_id_t *step_id)
{
	char *buf;
	char tmp_char[64];

	log_build_step_id_str(step_id, tmp_char, sizeof(tmp_char),
			      STEP_ID_FLAG_NO_PREFIX);
	buf = xstrdup_printf("[%s%s]",
			     tmp_char,
			     job_step_ptr ? " stepmgr" : "");

	setproctitle("%s", buf);
	/* note: will claim ownership of buf, do not free */
	xstrcat(buf, " ");
	log_set_prefix(&buf);
}

/*
 * Take the stepmgr role for this launch when this node hosts the job's
 * stepmgr (i.e. it is the job's batch_host). Extracts the job_record and
 * per-node data the stepmgr needs from the launch message and cred.
 * No-op on non-stepmgr nodes.
 */
static void _init_stepmgr(launch_tasks_request_msg_t *task_msg)
{
	slurm_addr_t *node_addrs;

	if (!task_msg->job_ptr ||
	    xstrcmp(conf->node_name, task_msg->job_ptr->batch_host))
		return;

	/* only allow one stepd to be stepmgr. */
	slurm_daemon |= WITH_STEPMGR;
	switch_g_stepmgr_init();
	job_step_ptr = task_msg->job_ptr;
	job_step_ptr->part_ptr = task_msg->part_ptr;
	job_node_array = task_msg->job_node_array;

	/*
	 * job_record doesn't pack its node_addrs array or resolve_nodes, so
	 * get them from the cred.
	 */
	if (task_msg->cred &&
	    (node_addrs = slurm_cred_get(task_msg->cred,
					 CRED_DATA_JOB_NODE_ADDRS))) {
		char *resolve_nodes =
			slurm_cred_get(task_msg->cred,
				       CRED_DATA_JOB_RESOLVE_NODES);

		add_remote_nodes_to_conf_tbls(job_step_ptr->nodes, node_addrs,
					      resolve_nodes);

		job_step_ptr->node_addrs =
			xcalloc(job_step_ptr->node_cnt, sizeof(slurm_addr_t));
		memcpy(job_step_ptr->node_addrs, node_addrs,
		       job_step_ptr->node_cnt * sizeof(slurm_addr_t));
		job_step_ptr->resolve_nodes = xstrdup(resolve_nodes);
	}

	/*
	 * Best-effort pre-seed of stepmgr_leader_nodename so
	 * _remote_get_het_step_id() can skip the ctld reroute on the first
	 * call. NULL for leader stepmgrs and when the leader had no
	 * batch_host at cred create time.
	 */
	if (task_msg->cred) {
		slurm_cred_arg_t *cred_arg =
			slurm_cred_get_args(task_msg->cred);
		stepmgr_leader_nodename =
			xstrdup(cred_arg->job_het_stepmgr_host);
		slurm_cred_unlock_args(task_msg->cred);
	}
}

/*
 *  This function handles the initialization information from slurmd
 *  sent by _send_slurmstepd_init() in src/slurmd/slurmd/req.c.
 */
static int _init_from_slurmd(int sock, char **argv, slurm_addr_t **_cli,
			     slurm_msg_t **_msg, int *runtime_idx)
{
	char *incoming_buffer = NULL;
	buf_t *buffer;
	int step_type;
	int len;
	uint16_t proto;
	slurm_addr_t *cli = NULL;
	slurm_msg_t *msg = NULL;
	slurm_step_id_t step_id = SLURM_STEP_ID_INITIALIZER;
	char *runtime = NULL;

	/* receive conf from slurmd */
	if (!(conf = _read_slurmd_conf_lite(sock)))
		fatal("Failed to read conf from slurmd");

	slurm_conf.slurmd_port = conf->port;
	slurm_conf.slurmd_syslog_debug = conf->syslog_debug;
	/*
	 * max_node_cnt is not sent over from slurmd and will be 0 unless we set
	 * it here to be consistent with the way it's used elsewhere.
	 */
	slurm_conf.max_node_cnt = NO_VAL;

	setenvf(NULL, "SLURMD_NODENAME", "%s", conf->node_name);

	/* receive conf_hashtbl from slurmd */
	read_conf_recv_stepd(sock);

	/* receive job type from slurmd */
	safe_read(sock, &step_type, sizeof(int));
	debug3("step_type = %d", step_type);

	/* receive reverse-tree info from slurmd */
	slurm_mutex_lock(&step_complete.lock);
	safe_read(sock, &step_complete.rank, sizeof(int));
	safe_read(sock, &step_complete.parent_rank, sizeof(int));
	safe_read(sock, &step_complete.children, sizeof(int));
	safe_read(sock, &step_complete.depth, sizeof(int));
	safe_read(sock, &step_complete.max_depth, sizeof(int));
	safe_read(sock, &len, sizeof(int));
	if (len) {
		step_complete.parent_name = xmalloc(len + 1);
		safe_read(sock, step_complete.parent_name, len);
	}

	if (step_complete.children)
		step_complete.bits = bit_alloc(step_complete.children);
	step_complete.jobacct = jobacctinfo_create(NULL);
	slurm_mutex_unlock(&step_complete.lock);

	debug3("slurmstepd rank %d, parent = %s",
	       step_complete.rank, step_complete.parent_name);

	/* receive cli from slurmd */
	safe_read(sock, &len, sizeof(int));
	incoming_buffer = xmalloc(len);
	safe_read(sock, incoming_buffer, len);
	buffer = create_buf(incoming_buffer,len);
	cli = xmalloc(sizeof(slurm_addr_t));
	if (slurm_unpack_addr_no_alloc(cli, buffer) == SLURM_ERROR)
		fatal("slurmstepd: problem with unpack of slurmd_conf");
	FREE_NULL_BUFFER(buffer);

	/* Grab the slurmd's spooldir. Has %n expanded. */
	cpu_freq_init(conf);

	/* Receive cpu_frequency info from slurmd */
	cpu_freq_recv_info(sock);

	/* get the protocol version of the srun */
	safe_read(sock, &proto, sizeof(uint16_t));

	/* receive req from slurmd */
	safe_read(sock, &len, sizeof(int));
	incoming_buffer = xmalloc(len);
	safe_read(sock, incoming_buffer, len);
	buffer = create_buf(incoming_buffer,len);

	msg = xmalloc(sizeof(slurm_msg_t));
	slurm_msg_t_init(msg);
	/* Always unpack as the current version. */
	msg->protocol_version = SLURM_PROTOCOL_VERSION;

	switch (step_type) {
	case LAUNCH_BATCH_JOB:
		msg->msg_type = REQUEST_BATCH_JOB_LAUNCH;
		break;
	case LAUNCH_TASKS:
		msg->msg_type = REQUEST_LAUNCH_TASKS;
		break;
	default:
		fatal("%s: Unrecognized launch RPC (%d)", __func__, step_type);
		break;
	}

	/* Init switch before unpack_msg to only init the default */
	if (switch_g_init(true) != SLURM_SUCCESS)
		fatal("failed to initialize switch plugin");

	if (cred_g_init() != SLURM_SUCCESS)
		fatal("failed to initialize credential plugin");

	if (gres_init() != SLURM_SUCCESS)
		fatal("failed to initialize gres plugins");

	/* Only loads the plugins. */
	if (hres_g_init(NULL, NULL) != SLURM_SUCCESS)
		fatal("failed to initialize hres plugins");

	if (unpack_msg(msg, buffer) == SLURM_ERROR)
		fatal("slurmstepd: we didn't unpack the request correctly");
	FREE_NULL_BUFFER(buffer);

	switch (step_type) {
	case LAUNCH_BATCH_JOB:
		step_id = ((batch_job_launch_msg_t *) msg->data)->step_id;
		runtime = ((batch_job_launch_msg_t *) msg->data)->runtime;
		break;
	case LAUNCH_TASKS:
	{
		launch_tasks_request_msg_t *task_msg;
		task_msg = (launch_tasks_request_msg_t *)msg->data;

		step_id = task_msg->step_id;
		runtime = task_msg->runtime;

		_init_stepmgr(task_msg);

		break;
	}
	default:
		fatal("%s: Unrecognized launch RPC (%d)", __func__, step_type);
		break;
	}

	_set_job_log_prefix(&step_id);

	if (cgroup_read_state(sock) != SLURM_SUCCESS)
		fatal("Failed to read cgroup state from slurmd");

	/*
	 * Init all plugins after receiving the slurm.conf from the slurmd.
	 */
	if ((auth_g_init() != SLURM_SUCCESS) ||
	    (certgen_g_init() != SLURM_SUCCESS) ||
	    (conn_g_init() != SLURM_SUCCESS) ||
	    (cgroup_g_init() != SLURM_SUCCESS) ||
	    (hash_g_init() != SLURM_SUCCESS) ||
	    (acct_gather_conf_init() != SLURM_SUCCESS) ||
	    (prep_g_init(NULL) != SLURM_SUCCESS) ||
	    (proctrack_g_init() != SLURM_SUCCESS) ||
	    (task_g_init() != SLURM_SUCCESS) ||
	    (jobacct_gather_init() != SLURM_SUCCESS) ||
	    (acct_gather_profile_init() != SLURM_SUCCESS) ||
	    (namespace_g_init() != SLURM_SUCCESS) ||
	    (topology_g_init() != SLURM_SUCCESS) ||
	    runtime_g_init(runtime, RUNTIME_CTXT_SLURMSTEPD, runtime_idx))
		fatal("Couldn't load all plugins");

	/*
	 * Receive all secondary conf files from the slurmd.
	 */

	/* receive cgroup conf from slurmd */
	if (cgroup_read_conf(sock) != SLURM_SUCCESS)
		fatal("Failed to read cgroup conf from slurmd");

	/* receive acct_gather conf from slurmd */
	if (acct_gather_read_conf(sock) != SLURM_SUCCESS)
		fatal("Failed to read acct_gather conf from slurmd");

	/* Receive job_container information from slurmd */
	if (namespace_g_recv_stepd(sock) != SLURM_SUCCESS)
		fatal("Failed to read job_container.conf from slurmd.");

	/* Receive GRES information from slurmd */
	if (gres_g_recv_stepd(sock, msg) != SLURM_SUCCESS)
		fatal("Failed to read gres.conf from slurmd.");

	/* Receive mpi.conf from slurmd */
	if ((step_type == LAUNCH_TASKS) &&
	    (step_id.step_id != SLURM_EXTERN_CONT) &&
	    (step_id.step_id != SLURM_INTERACTIVE_STEP) &&
	    (mpi_conf_recv_stepd(sock) != SLURM_SUCCESS))
		fatal("Failed to read MPI conf from slurmd");

	/*
	 * Swap the field to the srun client version, which will eventually
	 * end up stored as protocol_version in srun_info_t. It's a hack to
	 * pass it in-band, while still using the correct version to unpack
	 * the launch request message above.
	 */
	msg->protocol_version = proto;

	*_cli = cli;
	*_msg = msg;

	/*
	 * When using TLS, slurmstepd messages bound to other nodes are relayed
	 * through slurmd. This caches slurmd spooldir so that slurmstepd can
	 * get the address for slurmd's local unix socket.
	 */
	if (conn_tls_enabled())
		stepd_proxy_stepd_init(conf->spooldir);

	return 1;

rwfail:
	fatal("Error reading initialization data from slurmd");
	exit(1);
}

static int _step_setup(slurm_addr_t *cli, slurm_msg_t *msg, int runtime_idx)
{
	int rc = SLURM_SUCCESS;

	switch (msg->msg_type) {
	case REQUEST_BATCH_JOB_LAUNCH:
		debug2("setup for a batch_job");
		rc = mgr_launch_batch_job_setup(msg->data, cli);
		break;
	case REQUEST_LAUNCH_TASKS:
		debug2("setup for a launch_task");
		rc = mgr_launch_tasks_setup(msg->data, cli,
					    msg->protocol_version);
		break;
	default:
		fatal("handle_launch_message: Unrecognized launch RPC");
		break;
	}

	/*
	 * The runtime does not change for the life of the step, so record it as
	 * soon as the step record exists. The batch setup paths can fail with
	 * the record still allocated, and stepd_cleanup() runs on it - it must
	 * find the plugin that was loaded, not RUNTIME_IDX_INVALID.
	 */
	if (step)
		step->runtime_idx = runtime_idx;

	if (rc) {
		error("%s: %s", __func__, slurm_strerror(rc));
		return rc;
	}

	step->jmgr_pid = getpid();
	step->jobacct = jobacctinfo_create(NULL);

	/* Establish GRES environment variables */
	if (slurm_conf.debug_flags & DEBUG_FLAG_GRES) {
		gres_job_state_log(step->job_gres_list,
				   step->step_id.job_id);
		gres_step_state_log(step->step_gres_list,
				    step->step_id.job_id,
				    step->step_id.step_id);
	}
	if (step->batch ||
	    (step->step_id.step_id == SLURM_INTERACTIVE_STEP) ||
	    (step->flags & LAUNCH_EXT_LAUNCHER)) {
		gres_g_job_set_env(step, 0);
	} else if (msg->msg_type == REQUEST_LAUNCH_TASKS) {
		gres_g_step_set_env(step);
	}

	/*
	 * Add slurmd node topology information to job env array
	 */
	env_array_overwrite(&step->env,"SLURM_TOPOLOGY_ADDR",
			    conf->node_topo_addr);
	env_array_overwrite(&step->env,"SLURM_TOPOLOGY_ADDR_PATTERN",
			    conf->node_topo_pattern);

	/* Reset addrs for dynamic/cloud nodes to hash tables */
	if (step->node_addrs &&
	    add_remote_nodes_to_conf_tbls(step->node_list, step->node_addrs,
					  step->resolve_nodes)) {
		error("%s: failed to add node addrs: %s", __func__,
		      step->alias_list);
		stepd_step_rec_destroy();
		return SLURM_ERROR;
	}

	set_msg_node_id();

	if ((rc = runtime_g_setup(step->runtime_idx, conf, step, cli, msg))) {
		error("%s: runtime setup failed: %s",
		      __func__, slurm_strerror(rc));
		stepd_step_rec_destroy();
		return SLURM_ERROR;
	}

	return SLURM_SUCCESS;
}

#ifdef MEMORY_LEAK_DEBUG
static void _step_cleanup(slurm_msg_t *msg, int rc)
{
	if (step) {
		jobacctinfo_destroy(step->jobacct);
		if (!step->batch)
			stepd_step_rec_destroy();
	}

	xfree(stepmgr_leader_nodename);

	/*
	 * The message cannot be freed until the jobstep is complete
	 * because the job struct has pointers into the msg, such
	 * as the switch jobinfo pointer.
	 */
	slurm_free_msg(msg);

	jobacctinfo_destroy(step_complete.jobacct);
}
#endif
