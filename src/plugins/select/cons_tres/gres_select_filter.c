/*****************************************************************************\
 *  gres_select_filter.c - filters used in the select plugin
 *****************************************************************************
 *  Copyright (C) SchedMD LLC.
 *  Derived in large part from code previously in common/gres.c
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

#define _GNU_SOURCE

#include <stdlib.h>

#include "src/common/slurm_xlator.h"

#include "gres_chunks.h"
#include "gres_links.h"
#include "gres_select_filter.h"

/* Used to indicate when sock_gres->bits_any_sock should be tested */
#define ANY_SOCK_TEST -1

static int64_t *nonalloc_gres = NULL;

static int *sorting_links_cnt = NULL;

typedef struct {
	job_record_t *job_ptr;
	int job_node_inx;
	int *job_fini;
	int node_inx;
	node_record_t *node_ptr;
	int *rc;
	int rem_node_cnt;
	uint16_t sock_cnt;
	gres_mc_data_t *tres_mc_ptr;
	uint32_t ***tasks_per_node_socket;
	uint32_t *used_cores_on_sock;
	uint32_t used_core_cnt;
	uint32_t used_sock_cnt;
} select_and_set_args_t;

typedef struct {
	bool enforce_binding;
	int job_fini;
	uint32_t job_id;
	int job_node_inx;
	gres_links_mode_t links_mode;
	int node_inx;
	gres_mc_data_t *tres_mc_ptr;
	uint32_t *used_cores_on_sock;
} set_job_bits2_args_t;

static uint32_t _get_task_cnt_node(uint32_t *tasks_per_socket, int sock_cnt);

static bool *_build_avail_cores_by_sock(bitstr_t *core_bitmap,
					uint16_t sockets,
					uint16_t cores_per_sock)
{
	bool *avail_cores_by_sock = xcalloc(sockets, sizeof(bool));
	int s, c, i, lim = 0;

	lim = bit_size(core_bitmap);
	for (s = 0; s < sockets; s++) {
		for (c = 0; c < cores_per_sock; c++) {
			i = (s * cores_per_sock) + c;
			if (i >= lim)
				goto fini;	/* should never happen */
			if (bit_test(core_bitmap, i)) {
				avail_cores_by_sock[s] = true;
				break;
			}
		}
	}

fini:	return avail_cores_by_sock;
}

/* Set max_node_gres if it is unset or greater than val */
static bool _set_max_node_gres(sock_gres_t *sock_gres, uint64_t val)
{
	if (val &&
	    ((sock_gres->max_node_gres == 0) ||
	     (sock_gres->max_node_gres > val))) {
		sock_gres->max_node_gres = val;
		return true;
	}

	return false;
}

static int _foreach_remove_unusable(void *x, void *arg)
{
	sock_gres_t *sock_gres = x;
	gres_remove_unused_args_t *args = arg;
	uint64_t max_gres, mem_per_gres = 0, near_gres_cnt = 0;
	uint16_t cpus_per_gres;
	uint64_t min_gres = 1, tmp_u64;
	gres_job_state_t *gres_js = NULL;
	gres_node_state_t *gres_ns = NULL;
	int s;

	xassert(sock_gres->gres_state_job);

	gres_js = sock_gres->gres_state_job->gres_data;
	if (sock_gres->gres_state_node)
		gres_ns = sock_gres->gres_state_node->gres_data;
	if (!gres_js || !gres_ns)
		return 0;

	if (gres_chunks_request_validate(sock_gres, args->whole_node))
		return -1;

	if (args->whole_node)
		min_gres = sock_gres->total_cnt;
	else if (gres_js->gres_per_node)
		min_gres = gres_js->gres_per_node;
	if (gres_js->gres_per_socket) {
		tmp_u64 = gres_js->gres_per_socket;
		if (args->sock_per_node != NO_VAL)
			tmp_u64 *= args->sock_per_node;
		min_gres = MAX(min_gres, tmp_u64);
	}
	if (gres_js->gres_per_task) {
		tmp_u64 = gres_js->gres_per_task;
		if (args->task_per_node != NO_VAL16)
			tmp_u64 *= args->task_per_node;
		min_gres = MAX(min_gres, tmp_u64);
	}
	/* A per-job request bounds this node only when it cannot leave it */
	if (gres_js->gres_per_job && (args->max_nodes == 1))
		min_gres = MAX(min_gres, gres_js->gres_per_job);

	if (gres_js->cpus_per_gres)
		cpus_per_gres = gres_js->cpus_per_gres;
	else if (gres_js->ntasks_per_gres &&
		 (gres_js->ntasks_per_gres != NO_VAL16))
		cpus_per_gres = gres_js->ntasks_per_gres * args->cpus_per_task;
	else
		cpus_per_gres = gres_js->def_cpus_per_gres;
	if (cpus_per_gres) {
		max_gres = args->max_cpus / cpus_per_gres;
		if ((max_gres == 0) || (gres_js->gres_per_node > max_gres) ||
		    (gres_js->gres_per_task > max_gres) ||
		    (gres_js->gres_per_socket > max_gres)) {
			log_flag(SELECT_TYPE, "Insufficient CPUs for any GRES: max_gres (%"PRIu64") = max_cpus (%d) / cpus_per_gres (%d)",
				 max_gres, args->max_cpus, cpus_per_gres);
			return -1;
		}
	}

	if (gres_js->mem_per_gres)
		mem_per_gres = gres_js->mem_per_gres;
	else
		mem_per_gres = gres_js->def_mem_per_gres;
	if (mem_per_gres && (args->avail_mem != NO_VAL64)) {
		/* NO_VAL64 is set by caller if SELECT_MEMORY not in use */
		if (mem_per_gres <= args->avail_mem) {
			sock_gres->max_node_gres =
				args->avail_mem / mem_per_gres;
		} else {
			log_flag(SELECT_TYPE, "Insufficient memory for any GRES: mem_per_gres (%"PRIu64") > avail_mem (%"PRIu64")",
				 mem_per_gres, args->avail_mem);
			return -1;
		}
	}

	if (sock_gres->cnt_by_sock && !args->avail_cores_by_sock)
		args->avail_cores_by_sock =
			_build_avail_cores_by_sock(args->core_bitmap,
						   args->sockets,
						   args->cores_per_sock);

	/*
	 * NOTE: gres_per_socket enforcement is performed by
	 * _build_sock_gres_by_topo(), called by gres_sock_list_create()
	 */
	if (sock_gres->cnt_by_sock && args->enforce_binding) {
		for (s = 0; s < args->sockets; s++) {
			if (!(args->avail_cores_by_sock)[s]) {
				sock_gres->total_cnt -=
					sock_gres->cnt_by_sock[s];
				sock_gres->cnt_by_sock[s] = 0;
			}
		}
		near_gres_cnt = sock_gres->total_cnt;
	} else if (sock_gres->cnt_by_sock) { /* NO enforce_binding */
		near_gres_cnt = sock_gres->total_cnt;
		for (s = 0; s < args->sockets; s++) {
			if (!(args->avail_cores_by_sock)[s]) {
				near_gres_cnt -= sock_gres->cnt_by_sock[s];
			}
		}
	} else {
		near_gres_cnt = sock_gres->total_cnt;
	}

	/*
	 * Must run after the socket pruning above: dropping a socket can break
	 * a linked set apart. A GRES with no topology has no links either, so
	 * it is included and rejected rather than quietly handed out. Shared
	 * GRES are slices of one device and have no links. Chunks replace
	 * links.
	 */
	if ((args->links_mode == GRES_LINKS_ENFORCE) && gres_ns &&
	    !gres_id_shared(sock_gres->gres_state_job->config_flags) &&
	    !gres_chunks_apply(gres_js, gres_ns))
		gres_links_filter(sock_gres, gres_ns, min_gres, &near_gres_cnt);

	if (!args->whole_node) {
		/* If gres_per_node isn't set, try gres_per_job */
		if (!_set_max_node_gres(sock_gres, gres_js->gres_per_node))
			(void) _set_max_node_gres(sock_gres,
						  gres_js->gres_per_job);
	}

	/* Avoid max_node_gres with ntasks_per_gres and whole node */
	if (cpus_per_gres &&
	    ((gres_js->ntasks_per_gres == NO_VAL16) || !args->whole_node)) {
		int cpu_cnt;
		cpu_cnt = bit_set_count(args->core_bitmap);
		cpu_cnt *= args->cpus_per_core;
		max_gres = cpu_cnt / cpus_per_gres;
		if (max_gres == 0) {
			log_flag(SELECT_TYPE, "max_gres == 0 == cpu_cnt (%d) / cpus_per_gres (%d)",
				 cpu_cnt, cpus_per_gres);
			return -1;
		} else if ((sock_gres->max_node_gres == 0) ||
			   (sock_gres->max_node_gres > max_gres)) {
			sock_gres->max_node_gres = max_gres;
		}
	}
	if (mem_per_gres && (args->avail_mem != NO_VAL64)) {
		/* NO_VAL64 is set by caller if SELECT_MEMORY not in use */
		max_gres = args->avail_mem / mem_per_gres;
		sock_gres->total_cnt = MIN(sock_gres->total_cnt, max_gres);
	}
	if (gres_chunks_filter(sock_gres, args->whole_node, args->single_node,
			       args->task_per_node, args->enforce_binding,
			       &min_gres, &near_gres_cnt))
		return -1;

	if ((sock_gres->total_cnt < min_gres) ||
	    ((sock_gres->max_node_gres != 0) &&
	     (sock_gres->max_node_gres < min_gres))) {
		log_flag(SELECT_TYPE, "job %u rejected node %s (node_inx %d): min_gres (%"PRIu64") is > max_node_gres (%"PRIu64") or sock_gres->total_cnt (%"PRIu64")%s",
			 args->job_id,
			 node_record_table_ptr[args->node_inx]->name,
			 args->node_inx, min_gres, sock_gres->max_node_gres,
			 sock_gres->total_cnt,
			 (args->links_mode == GRES_LINKS_ENFORCE) ?
			 " (counts limited to linked gres by enforce-links)" :
			 "");
		return -1;
	}

	if (gres_id_sharing(sock_gres->gres_state_job->plugin_id)) {
		*(args->avail_gpus) += sock_gres->total_cnt;
		if (sock_gres->max_node_gres &&
		    (sock_gres->max_node_gres < near_gres_cnt))
			near_gres_cnt = sock_gres->max_node_gres;
		if (*(args->near_gpus) + near_gres_cnt < 0xff)
			*(args->near_gpus) += near_gres_cnt;
		else /* overflow */
			*(args->near_gpus) = 0xff;
	}

	return 0;
}

extern gres_links_mode_t gres_select_filter_links_mode(uint64_t job_bit_flags)
{
	if (job_bit_flags & GRES_ENFORCE_LINKS)
		return GRES_LINKS_ENFORCE;
	if (job_bit_flags & GRES_IGNORE_LINKS)
		return GRES_LINKS_IGNORE;

	return GRES_LINKS_PREFER;
}

/*
 * Determine which GRES can be used on this node given the available cores.
 *	Filter out unusable GRES.
 * IN sock_gres_list - list of sock_gres_t entries built by
 *                     gres_sock_list_create()
 * IN args->avail_mem - memory available for the job or NO_VAL64
 *                      (when no SELECT_MEMORY)
 * IN args->max_cpus - maximum CPUs available on this node (limited by
 *                     specialized cores and partition CPUs-per-node)
 * IN args->enforce_binding - GRES must be co-allocated with cores
 * IN args->core_bitmap - Identification of available cores on this node
 * IN args->sockets - Count of sockets on the node
 * IN args->cores_per_sock - Count of cores per socket on this node
 * IN args->cpus_per_core - Count of CPUs per core on this node
 * IN args->sock_per_node - sockets requested by job per node or NO_VAL
 * IN args->task_per_node - tasks requested by job per node or NO_VAL16
 * IN args->cpus_per_task - Count of CPUs per task
 * IN args->whole_node - we are requesting the whole node or not
 * OUT args->avail_gpus - Count of available GPUs on this node
 * OUT args->near_gpus - Count of GPUs available on sockets with available CPUs
 * RET - 0 if job can use this node, -1 otherwise (some GRES limit prevents use)
 */
extern int gres_select_filter_remove_unusable(list_t *sock_gres_list,
					      gres_remove_unused_args_t *args)
{
	int rc = SLURM_SUCCESS;

	xassert(args);
	xassert(!args->avail_cores_by_sock); /* for internal use only */

	*(args->avail_gpus) = 0;
	*(args->near_gpus) = 0;
	if (!args->core_bitmap || !sock_gres_list ||
	    (list_count(sock_gres_list) == 0))
		return rc;

	if (list_for_each_ro(sock_gres_list, _foreach_remove_unusable, args) < 0)
		rc = SLURM_ERROR;

	xfree(args->avail_cores_by_sock);
	return rc;
}

/* Order GRES scheduling. Schedule GRES requiring specific sockets first */
static void _init_gres_per_bit_select(gres_job_state_t *gres_js, int node_inx)
{
	if (!gres_js->gres_per_bit_select) {
		gres_js->gres_per_bit_select = xcalloc(gres_js->total_node_cnt,
						       sizeof(bitstr_t *));
	}

	if (gres_js->gres_per_bit_select[node_inx])
		xfree(gres_js->gres_per_bit_select[node_inx]);

	gres_js->gres_per_bit_select[node_inx] = xcalloc(
		bit_size(gres_js->gres_bit_select[node_inx]), sizeof(uint64_t));
}

static void _pick_shared_gres_topo(sock_gres_t *sock_gres, bool use_busy_dev,
				   bool use_single_dev, bool no_repeat,
				   int node_inx, int socket_index,
				   uint64_t *gres_needed, int *topo_index)
{
	uint64_t cnt_to_alloc, cnt_avail;
	gres_job_state_t *gres_js = sock_gres->gres_state_job->gres_data;
	gres_node_state_t *gres_ns = sock_gres->gres_state_node->gres_data;
	bitstr_t *sock_bits;

	if (socket_index == ANY_SOCK_TEST) {
		if (sock_gres->bits_any_sock)
			sock_bits = sock_gres->bits_any_sock;
		else
			return;
	} else {
		if (sock_gres->bits_by_sock &&
		    sock_gres->bits_by_sock[socket_index])
			sock_bits = sock_gres->bits_by_sock[socket_index];
		else
			return;
	}

	if (!gres_ns->topo_gres_cnt_alloc || !gres_ns->topo_gres_cnt_avail) {
		error("topo_gres_cnt_alloc or avail not set. This should never happen.");
		return;
	}

	for (int j = 0; (j < gres_ns->topo_cnt) && *gres_needed; j++) {
		int t = topo_index ? topo_index[j] : j;
		if (gres_js->type_id &&
		    (gres_js->type_id != gres_ns->topo_type_id[t]))
			continue;
		if (use_busy_dev && (gres_ns->topo_gres_cnt_alloc[t] == 0))
			continue;
		cnt_avail = gres_ns->topo_gres_cnt_avail[t] -
			gres_js->gres_per_bit_select[node_inx][t];
		if (!sock_gres->use_total_gres) /* Subtract other jobs */
			cnt_avail -= gres_ns->topo_gres_cnt_alloc[t];
		if  (cnt_avail < (use_single_dev ? *gres_needed : 1))
			continue; /* Insufficient resources */
		if (!bit_test(sock_bits, t))
			continue; /* GRES not on this socket */
		if (no_repeat &&
		    bit_test(gres_js->gres_bit_select[node_inx], t))
			continue;

		cnt_to_alloc = MIN(cnt_avail, *gres_needed);

		if (!cnt_to_alloc)
			continue;

		bit_set(gres_js->gres_bit_select[node_inx], t);
		gres_js->gres_cnt_node_select[node_inx] += cnt_to_alloc;
		gres_js->gres_per_bit_select[node_inx][t] += cnt_to_alloc;
		*gres_needed -= cnt_to_alloc;
	}
}

static int _sort_topo_by_avail_cnt(const void *x, const void *y)
{
	return slurm_sort_int64_list_desc(&nonalloc_gres[*(int *) x],
					  &nonalloc_gres[*(int *) y]);
}

static int *_get_sorted_topo_by_least_loaded(gres_node_state_t *gres_ns)
{
	int *topo_index = xcalloc(gres_ns->topo_cnt, sizeof(int));
	nonalloc_gres = xcalloc(gres_ns->topo_cnt, sizeof(int64_t));
	for (int t = 0; t < gres_ns->topo_cnt; t++) {
		topo_index[t] = t;

		if (!gres_ns->topo_gres_cnt_avail[t])
			continue;

		/*
		 * This is to prefer the "least loaded" device, defined
		 * as the ratio of free to total counts. For instance
		 * if we have 4/5 idle on GRES A and 7/10 idle on GRES
		 * B, we want A. (0.7 < 0.8)
		 * Use fixed-point math here to avoid floating-point -
		 * the gres_cnt_avail for the node is the smallest value
		 * that'll make the result distinguishable.
		 */
		nonalloc_gres[t] = gres_ns->topo_gres_cnt_avail[t];
		nonalloc_gres[t] -= gres_ns->topo_gres_cnt_alloc[t];
		nonalloc_gres[t] *= gres_ns->gres_cnt_avail;
		nonalloc_gres[t] /= gres_ns->topo_gres_cnt_avail[t];
	}
	qsort(topo_index, gres_ns->topo_cnt, sizeof(int),
	      _sort_topo_by_avail_cnt);
	xfree(nonalloc_gres);

	return topo_index;
}

static void _pick_shared_gres(uint64_t *gres_needed, uint32_t *used_sock,
			      sock_gres_t *sock_gres, int node_inx,
			      bool use_busy_dev, bool use_single_dev,
			      bool no_repeat, bool enforce_binding)
{
	int *topo_index = NULL;

	if (slurm_conf.select_type_param & SELECT_LL_SHARED_GRES) {
		topo_index = _get_sorted_topo_by_least_loaded(
			sock_gres->gres_state_node->gres_data);
	}

	/*
	 * First: Try to select sharing gres with affinity to this
	 *	socket with sufficient available shared gres.
	 * Second: Try to select sharing gres with affinity to any
	 *	socket with sufficient available shared gres.
	 * Third: Try to select single sharing gres with sufficient available
	 *	gres.
	 */

	for (int s = 0; (s < sock_gres->sock_cnt) && *gres_needed; s++) {
		if (!used_sock[s])
			continue;
		_pick_shared_gres_topo(sock_gres, use_busy_dev, use_single_dev,
				       no_repeat, node_inx, s, gres_needed,
				       topo_index);
	}

	if (*gres_needed)
		_pick_shared_gres_topo(sock_gres, use_busy_dev, use_single_dev,
				       no_repeat, node_inx, ANY_SOCK_TEST,
				       gres_needed, topo_index);

	if (*gres_needed && !enforce_binding) {
		for (int s = 0;
		     (s < sock_gres->sock_cnt) && *gres_needed;
		     s++) {
			/* Only test the sockets we ignored before */
			if (used_sock[s])
				continue;
			_pick_shared_gres_topo(sock_gres, use_busy_dev,
					       use_single_dev, no_repeat,
					       node_inx, s, gres_needed,
					       topo_index);
		}
	}

	xfree(topo_index);
}

/*
 * Select GRES topo entries (set GRES bitmap) for this job on this
 *	node based upon per-node shared gres request.
 * job_res IN - job resource allocation
 * node_inx IN - global node index
 * job_node_inx IN - node index for this job's allocation
 * sock_gres IN/OUT - job/node request specifications, UPDATED: set bits in
 *		  gres_bit_select
 * job_id IN - job ID for logging
 */
static int _set_shared_node_bits(int node_inx, int job_node_inx,
				 sock_gres_t *sock_gres, uint32_t job_id,
				 bool enforce_binding, uint32_t *used_sock)
{
	int rc = SLURM_SUCCESS;
	gres_job_state_t *gres_js;
	uint64_t gres_needed = 0;
	bool use_busy_dev = gres_use_busy_dev(sock_gres->gres_state_node, 0);

	gres_js = sock_gres->gres_state_job->gres_data;
	gres_needed = gres_js->gres_per_node;

	/* Try to select a single sharing gres with sufficient available gres */
	_pick_shared_gres(&gres_needed, used_sock, sock_gres, node_inx,
			  use_busy_dev, true, false, enforce_binding);

	if (gres_needed &&
	    (slurm_conf.select_type_param & SELECT_MULTIPLE_SHARING_GRES_PJ)) {
		/* Select sharing gres with any available shared gres */
		_pick_shared_gres(&gres_needed, used_sock, sock_gres, node_inx,
				  use_busy_dev, false, false, enforce_binding);
	}

	if (gres_needed) {
		error("Not enough shared gres available to satisfy gres per node request for job %u on node %s (node_inx %d)",
		      job_id, node_record_table_ptr[node_inx]->name, node_inx);
		rc = ESLURM_INVALID_GRES;
	}

	return rc;
}

/*
 * Select GRES topo entries (set GRES bitmap) for this job on this
 *	node based upon per-node shared gres request.
 * node_inx IN - global node index
 * sock_gres IN/OUT - job/node request specifications, UPDATED: set bits in
 *		  gres_bit_select
 * job_id IN - job ID for logging
 * tasks_per_socket IN - Task count for each socket
 */
static int _set_shared_task_bits(int node_inx,
				 sock_gres_t *sock_gres,
				 uint32_t job_id,
				 bool enforce_binding,
				 bool no_task_sharing,
				 uint32_t *tasks_per_socket)
{
	gres_job_state_t *gres_js;
	int rc = SLURM_SUCCESS;
	bool use_busy_dev = gres_use_busy_dev(sock_gres->gres_state_node, 0);

	if (!tasks_per_socket) {
		error("%s: tasks_per_socket unset for job %u on node %s (node_inx %d)",
		      __func__, job_id, node_record_table_ptr[node_inx]->name,
		      node_inx);
		return SLURM_ERROR;
	}

	gres_js = sock_gres->gres_state_job->gres_data;

	if (!(slurm_conf.select_type_param & SELECT_MULTIPLE_SHARING_GRES_PJ)) {
		/* Allow only one sharing gres for the entire job */
		uint64_t gres_needed = gres_js->gres_per_task *
			_get_task_cnt_node(tasks_per_socket,
					   sock_gres->sock_cnt);
		if (no_task_sharing)
			error("one-task-per-sharing requires MULTIPLE_SHARING_GRES_PJ to be set. Ignoring flag for job %u on node %s (node_inx %d)",
			      job_id, node_record_table_ptr[node_inx]->name,
			      node_inx);

		_pick_shared_gres(&gres_needed, tasks_per_socket, sock_gres,
				  node_inx, use_busy_dev, true, false,
				  enforce_binding);
		if (gres_needed) {
			error("Not enough shared gres available on one sharing gres to satisfy gres per task request for job %u on node %s (node_inx %d)",
			      job_id, node_record_table_ptr[node_inx]->name,
			      node_inx);
			rc = ESLURM_INVALID_GRES;
		}
	} else {
		/* Allow only one sharing gres per task */
		uint32_t *used_sock = xcalloc(sock_gres->sock_cnt, sizeof(int));
		uint64_t task_cnt = _get_task_cnt_node(tasks_per_socket,
						       sock_gres->sock_cnt);
		for (int s = 0; s < sock_gres->sock_cnt && task_cnt; s++) {
			used_sock[s] = 1;
			for (int i = 0; i < tasks_per_socket[s] && task_cnt;
			     i++) {
				uint64_t gres_needed = gres_js->gres_per_task;
				_pick_shared_gres(&gres_needed, used_sock,
						  sock_gres, node_inx,
						  use_busy_dev, true,
						  no_task_sharing,
						  enforce_binding);
				if (gres_needed) {
					/* Move on to next socket */
					break;
				} else {
					/* Success */
					task_cnt--;
				}
			}
			used_sock[s] = 0;
		}
		if (task_cnt) {
			error("Not enough shared gres available to satisfy gres per task request for job %u on node %s (node_inx %d) (%"PRIu64" tasks unable to select gres)",
			      job_id, node_record_table_ptr[node_inx]->name,
			      node_inx, task_cnt);
			rc = ESLURM_INVALID_GRES;
		}
		xfree(used_sock);
	}
	return rc;
}

/* Sort by descending link count, so the best connected device comes first */
static int _compare_gres_by_links(const void *x, const void *y)
{
	int g_x = *(int *) x;
	int g_y = *(int *) y;
	int x_links = sorting_links_cnt[g_x];
	int y_links = sorting_links_cnt[g_y];

	if (x_links > y_links)
		return -1;
	if (x_links < y_links)
		return 1;
	return g_x - g_y;
}

/*
 * Allocate the arrays that make the loop pick the best linked devices. Left
 * NULL when the node has no usable link matrix or the job asked to ignore
 * them, so the loop uses index order.
 * IN gres_ns - node GRES state providing the links_cnt matrix
 * IN gres_cnt - number of devices on this node
 * IN links_mode - how the links steer the selection
 * OUT links_cnt - per device count of links to the devices already picked
 * OUT sorted_gres - device indexes, in the order to pick them
 */
static void _init_links_sort(gres_node_state_t *gres_ns, int gres_cnt,
			     gres_links_mode_t links_mode, int **links_cnt,
			     int **sorted_gres)
{
	if (links_mode == GRES_LINKS_IGNORE)
		return;

	if (gres_ns->link_len != gres_cnt)
		return;

	*links_cnt = xcalloc(gres_cnt, sizeof(int));
	*sorted_gres = xcalloc(gres_cnt, sizeof(int));
	/* Add index for each gres. They will be sorted later */
	for (int g = 0; g < gres_cnt; g++)
		(*sorted_gres)[g] = g;
}

static void _update_and_sort_by_links(int *sorted_gres, int *links_cnt,
				      int gres_inx, int gres_cnt,
				      gres_node_state_t *gres_ns)
{
	/* Add links for the gres just selected */
	for (int l = 0; (l < gres_cnt); l++) {
		if ((l == gres_inx) ||
		    bit_test(gres_ns->gres_bit_alloc, l))
			continue;
		links_cnt[l] += gres_ns->links_cnt[gres_inx][l];
	}

	/* Sort gres by most linked to all previously selected gres */
	sorting_links_cnt = links_cnt;
	qsort(sorted_gres, gres_cnt, sizeof(int), _compare_gres_by_links);
	sorting_links_cnt = NULL;
}

/*
 * Pick the initial seed device when no device has been selected on this node
 * yet. Prefer a connected group that can satisfy gres_needed with the fewest
 * leftover linked peers (best-fit), falling back to the device with the most
 * linked available peers and highest link weight sum.
 */
static int _pick_first_linked_gres(bitstr_t *sock_bits, bitstr_t *select_bits,
				   gres_node_state_t *gres_ns,
				   bool use_total_gres, uint64_t gres_cnt,
				   uint64_t gres_needed)
{
	int best_g = -1;
	bool best_fits = false;
	uint64_t best_peers = 0;
	int best_weight = -1;

	if (!gres_ns->links_cnt || (gres_ns->link_len != gres_cnt))
		return -1;

	for (int g = 0; g < gres_cnt; g++) {
		uint64_t peers = 0;
		int weight_sum = 0;
		bool fits;

		if (!bit_test(sock_bits, g) || bit_test(select_bits, g) ||
		    (!use_total_gres && bit_test(gres_ns->gres_bit_alloc, g)))
			continue;

		for (int h = 0; h < gres_cnt; h++) {
			if ((h == g) || !bit_test(sock_bits, h) ||
			    bit_test(select_bits, h) ||
			    (!use_total_gres &&
			     bit_test(gres_ns->gres_bit_alloc, h)))
				continue;
			if ((gres_ns->links_cnt[g][h] > 0) &&
			    (gres_ns->links_cnt[h][g] > 0)) {
				peers++;
				weight_sum += gres_ns->links_cnt[g][h];
			}
		}

		fits = ((peers + 1) >= gres_needed);
		if (best_g == -1) {
			best_g = g;
			best_fits = fits;
			best_peers = peers;
			best_weight = weight_sum;
			continue;
		}
		if (fits && !best_fits) {
			best_g = g;
			best_fits = true;
			best_peers = peers;
			best_weight = weight_sum;
		} else if (fits && best_fits) {
			if ((peers < best_peers) ||
			    ((peers == best_peers) &&
			     (weight_sum > best_weight))) {
				best_g = g;
				best_peers = peers;
				best_weight = weight_sum;
			}
		} else if (!fits && !best_fits) {
			if ((peers > best_peers) ||
			    ((peers == best_peers) &&
			     (weight_sum > best_weight))) {
				best_g = g;
				best_peers = peers;
				best_weight = weight_sum;
			}
		}
	}

	return best_g;
}

/*
 * Pick up to gres_needed devices for the job on this node, from one socket or
 * from the socket-independent ones when socket_index is ANY_SOCK_TEST. With
 * enforce-links the pick is handed to gres_links_select(). Otherwise
 * devices are walked in sorted_gres order, or index order when that is NULL,
 * skipping those already selected or held by another job.
 * IN/OUT sock_gres - GRES availability, its job state updated with the picks
 * IN gres_needed - number of devices this call is to select
 * IN node_inx - global node index
 * IN socket_index - socket to pick from, or ANY_SOCK_TEST
 * IN sorted_gres - device indexes in the order to pick them, or NULL
 * IN links_cnt - per device count of links to those already picked, or NULL
 * IN links_mode - how links steer the selection
 * IN sock_required - true when only this socket's devices may be handed over
 * RET count of devices selected
 */
static uint64_t _pick_gres_topo(sock_gres_t *sock_gres, uint64_t gres_needed,
				int node_inx, int socket_index,
				int *sorted_gres, int *links_cnt,
				gres_links_mode_t links_mode,
				bool sock_required)
{
	uint64_t gres_still_needed, gres_cnt;
	gres_job_state_t *gres_js = sock_gres->gres_state_job->gres_data;
	gres_node_state_t *gres_ns = sock_gres->gres_state_node->gres_data;
	bitstr_t *sock_bits;

	if (socket_index == ANY_SOCK_TEST) {
		if (sock_gres->bits_any_sock)
			sock_bits = sock_gres->bits_any_sock;
		else
			return 0;
	} else {
		if (sock_gres->bits_by_sock &&
		    sock_gres->bits_by_sock[socket_index])
			sock_bits = sock_gres->bits_by_sock[socket_index];
		else
			return 0;
	}

	/*
	 * The loops above call in once per socket, so decide the requirement
	 * from the node's whole allocation rather than one call's share.
	 */
	if ((links_mode == GRES_LINKS_ENFORCE) &&
	    gres_links_required(sock_gres, node_inx, gres_needed)) {
		bitstr_t *from = NULL;

		if (sock_required)
			from = sock_bits;

		return gres_links_select(sock_gres, node_inx, gres_needed,
					 from);
	}

	gres_still_needed = gres_needed;
	gres_cnt = bit_size(gres_js->gres_bit_select[node_inx]);

	if (links_cnt && sorted_gres && (gres_still_needed > 1) &&
	    !gres_js->gres_cnt_node_select[node_inx]) {
		int first_g = _pick_first_linked_gres(
			sock_bits, gres_js->gres_bit_select[node_inx], gres_ns,
			sock_gres->use_total_gres, gres_cnt, gres_still_needed);
		if (first_g >= 0) {
			bit_set(gres_js->gres_bit_select[node_inx], first_g);
			gres_js->gres_cnt_node_select[node_inx]++;
			gres_still_needed--;
			_update_and_sort_by_links(sorted_gres, links_cnt,
						  first_g, gres_cnt, gres_ns);
		}
	}

	for (int i = 0; i < gres_cnt && gres_still_needed; i++) {
		int g = sorted_gres ? sorted_gres[i] : i;
		if (!bit_test(sock_bits, g))
			continue; /* GRES not on this socket */
		if (bit_test(gres_js->gres_bit_select[node_inx], g))
			continue; /* Already selected for this job */
		if (!sock_gres->use_total_gres &&
		    bit_test(gres_ns->gres_bit_alloc, g))
			continue; /* Already allocated to other jobs */
		bit_set(gres_js->gres_bit_select[node_inx], g);
		gres_js->gres_cnt_node_select[node_inx]++;
		gres_still_needed--;
		if (links_cnt && sorted_gres) {
			i = -1; /* Restart at 0 after the loop increment */
			_update_and_sort_by_links(sorted_gres, links_cnt, g,
						  gres_cnt, gres_ns);
		}
	}
	return gres_needed - gres_still_needed;
}

/*
 * Reconcile the socket count the job asked for against the sockets its
 * allocation holds cores on. Must run before the first device is picked: the
 * count it settles sizes the linked set, and the restricted cores pass picks
 * before _set_sock_bits() is reached.
 * IN sock_gres - GRES availability for this node
 * IN tres_mc_ptr - job's multi-core options
 * IN job_id - job ID for logging
 * IN node_inx - global node index
 * IN used_cores_on_sock - cores the job holds on each socket
 * IN/OUT used_sock_cnt - sockets the job is to be given devices on
 * RET per-socket array to use in place of used_cores_on_sock (caller xfrees),
 *     or NULL when the caller's own array still stands
 */
static uint32_t *_settle_used_socks(sock_gres_t *sock_gres,
				    gres_mc_data_t *tres_mc_ptr,
				    uint32_t job_id, int node_inx,
				    uint32_t *used_cores_on_sock,
				    uint32_t *used_sock_cnt)
{
	gres_job_state_t *gres_js = sock_gres->gres_state_job->gres_data;
	gres_node_state_t *gres_ns = sock_gres->gres_state_node->gres_data;
	uint16_t sock_cnt = sock_gres->sock_cnt;
	uint32_t *used_sock;
	int s;

	if (!tres_mc_ptr || !tres_mc_ptr->sockets_per_node ||
	    (tres_mc_ptr->sockets_per_node == *used_sock_cnt) ||
	    !gres_ns->gres_bit_alloc || !sock_gres->bits_by_sock)
		return NULL;

	used_sock = xcalloc(sock_cnt, sizeof(int));
	memcpy(used_sock, used_cores_on_sock, sock_cnt * sizeof(int));

	if (tres_mc_ptr->sockets_per_node > *used_sock_cnt) {
		/* Somehow we have too few sockets in job allocation */
		error("%s: Inconsistent requested/allocated socket count (%d > %d) for job %u on node %s (node_inx %d)",
		      __func__, tres_mc_ptr->sockets_per_node,
		      *used_sock_cnt, job_id,
		      node_record_table_ptr[node_inx]->name, node_inx);
		for (s = 0; s < sock_cnt; s++) {
			if (used_sock[s] || !sock_gres->bits_by_sock[s])
				continue;
			/* Determine currently free GRES by socket */
			used_sock[s] =
				bit_set_count(sock_gres->bits_by_sock[s]) -
				bit_overlap(sock_gres->bits_by_sock[s],
					    gres_ns->gres_bit_alloc);
			if ((used_sock[s] == 0) ||
			    (used_sock[s] < gres_js->gres_per_socket)) {
				used_sock[s] = 0;
			} else if (++(*used_sock_cnt) ==
				   tres_mc_ptr->sockets_per_node) {
				break;
			}
		}
	} else {
		/* May have needed extra CPUs, exceeding socket count */
		debug("%s: Inconsistent requested/allocated socket count (%d < %d) for job %u on node %s (node_inx %d)",
		      __func__, tres_mc_ptr->sockets_per_node,
		      *used_sock_cnt, job_id,
		      node_record_table_ptr[node_inx]->name, node_inx);
		for (s = 0; s < sock_cnt; s++) {
			if (!used_sock[s] || !sock_gres->bits_by_sock[s])
				continue;
			/* Determine currently free GRES by socket */
			used_sock[s] =
				bit_set_count(sock_gres->bits_by_sock[s]) -
				bit_overlap(sock_gres->bits_by_sock[s],
					    gres_ns->gres_bit_alloc);
			if (used_sock[s] == 0)
				(*used_sock_cnt)--;
		}
		/* Exclude sockets with low GRES counts */
		while (tres_mc_ptr->sockets_per_node > *used_sock_cnt) {
			int low_sock_inx = -1;
			for (s = sock_cnt - 1; s >= 0; s--) {
				if (used_sock[s] == 0)
					continue;
				if ((low_sock_inx == -1) ||
				    (used_sock[s] < used_sock[low_sock_inx]))
					low_sock_inx = s;
			}
			if (low_sock_inx == -1)
				break;
			used_sock[low_sock_inx] = 0;
			(*used_sock_cnt)--;
		}
	}

	return used_sock;
}

/*
 * Select specific GRES (set GRES bitmap) for this job on this node based upon
 *	per-socket resource specification
 * node_inx IN - global node index
 * job_node_inx IN - node index for this job's allocation
 * sock_gres IN - job/node request specifications, UPDATED: set bits in
 *		  gres_bit_select
 * job_id IN - job ID for logging
 * tres_mc_ptr IN - job's multi-core options
 * used_cores_on_sock IN - cores the job holds on each socket
 * used_sock_cnt IN - sockets the job is to be given devices on
 */
static int _set_sock_bits(int node_inx, int job_node_inx,
			  sock_gres_t *sock_gres, uint32_t job_id,
			  gres_mc_data_t *tres_mc_ptr,
			  uint32_t *used_cores_on_sock,
			  uint32_t *res_gres_per_sock, uint32_t total_res_gres,
			  uint32_t used_sock_cnt, bool enforce_binding,
			  gres_links_mode_t links_mode)
{
	int gres_cnt;
	uint16_t sock_cnt = 0;
	int s;
	gres_job_state_t *gres_js;
	gres_node_state_t *gres_ns;
	int *links_cnt = NULL, *sorted_gres = NULL;
	uint64_t gres_needed, gres_this_sock;
	uint32_t *used_sock = used_cores_on_sock;

	gres_js = sock_gres->gres_state_job->gres_data;
	gres_ns = sock_gres->gres_state_node->gres_data;
	sock_cnt = sock_gres->sock_cnt;
	gres_cnt = bit_size(gres_js->gres_bit_select[node_inx]);

	_init_links_sort(gres_ns, gres_cnt, links_mode, &links_cnt,
			 &sorted_gres);

	gres_needed = used_sock_cnt * gres_js->gres_per_socket;
	gres_needed -= total_res_gres;
	/*
	 * Now pick specific GRES for these sockets.
	 */
	for (s = 0; s < sock_cnt; s++) {
		if (!used_sock[s])
			continue;
		gres_this_sock = gres_js->gres_per_socket;
		if (res_gres_per_sock && res_gres_per_sock[s]) {
			if (res_gres_per_sock[s] < gres_this_sock)
				gres_this_sock -= res_gres_per_sock[s];
			else
				continue;
		}
		/*
		 * sock_required in every pick here: a per-socket request names
		 * how many devices of each socket the job gets. The linked set
		 * is still the node's and may reach into other sockets, which
		 * is where the calls that follow take theirs from. A socket
		 * that cannot supply its share leaves gres_needed behind.
		 */
		gres_needed -= _pick_gres_topo(sock_gres, gres_this_sock,
					       node_inx, s, sorted_gres,
					       links_cnt, links_mode, true);
	}
	if (gres_needed) {
		/* Add GRES unconstrained by socket as needed */
		gres_needed -= _pick_gres_topo(sock_gres, gres_needed, node_inx,
					       ANY_SOCK_TEST, sorted_gres,
					       links_cnt, links_mode, true);
	}

	if (gres_needed) {
		/* Allocate extra to other used sockets if needed */
		for (s = 0; ((s < sock_cnt) && gres_needed); s++) {
			if (!used_sock[s])
				continue;
			gres_needed -=
				_pick_gres_topo(sock_gres, gres_needed,
						node_inx, s, sorted_gres,
						links_cnt, links_mode, true);
		}
	}

	if (gres_needed && !enforce_binding) {
		/* Allocate extra to other unused sockets if needed */
		for (s = 0; ((s < sock_cnt) && gres_needed); s++) {
			if (used_sock[s])
				continue;
			gres_needed -=
				_pick_gres_topo(sock_gres, gres_needed,
						node_inx, s, sorted_gres,
						links_cnt, links_mode, true);
		}
	}

	xfree(links_cnt);
	xfree(sorted_gres);

	if (gres_needed) {
		error("%s: Insufficient gres/%s allocated for job %u on node %s (node_inx %d) (gres still needed %"PRIu64", total requested: %"PRIu64", gres per socket: %"PRIu64")",
		      __func__, sock_gres->gres_state_job->gres_name, job_id,
		      node_record_table_ptr[node_inx]->name, node_inx,
		      gres_needed, used_sock_cnt * gres_js->gres_per_socket,
		      gres_js->gres_per_socket);
		return ESLURM_INVALID_GRES;
	}
	return SLURM_SUCCESS;
}

/*
 * Most devices of this GRES the job can take on this node for a per-job
 * request, before the restricted-core devices are taken off.
 * IN sock_gres - job/node request specifications for this node
 * IN tres_mc_ptr - job's multi-core options
 * IN cpus_per_core - CPUs per core on this node
 * IN total_cores - cores the job has on this node
 * IN rem_nodes - count of nodes remaining to place resources on
 * RET device count, which may be below 1 when gres_per_job < rem_nodes
 */
static int _job_max_gres(sock_gres_t *sock_gres, gres_mc_data_t *tres_mc_ptr,
			 uint16_t cpus_per_core, uint32_t total_cores,
			 int rem_nodes)
{
	gres_job_state_t *gres_js = sock_gres->gres_state_job->gres_data;
	uint16_t cpus_per_gres = 0;
	int max_gres;

	max_gres =
		gres_js->gres_per_job - gres_js->total_gres - (rem_nodes - 1);
	max_gres = MIN(max_gres, sock_gres->total_cnt);
	if (gres_js->cpus_per_gres) {
		cpus_per_gres = gres_js->cpus_per_gres;
	} else if (gres_js->ntasks_per_gres &&
		   (gres_js->ntasks_per_gres != NO_VAL16)) {
		cpus_per_gres =
			gres_js->ntasks_per_gres * tres_mc_ptr->cpus_per_task;
	}
	if (cpus_per_gres) {
		if (tres_mc_ptr->threads_per_core)
			cpus_per_core = MIN(cpus_per_core,
					    tres_mc_ptr->threads_per_core);
		max_gres = MIN(max_gres,
			       ((total_cores * cpus_per_core) / cpus_per_gres));
	}

	return max_gres;
}

/*
 * Select specific GRES (set GRES bitmap) for this job on this node based upon
 *	per-job resource specification. Use only socket-local GRES
 * node_inx IN - global node index
 * job_node_inx IN - node index for this job's allocation
 * rem_nodes IN - count of nodes remaining to place resources on
 * sock_gres IN - job/node request specifications, UPDATED: set bits in
 *		  gres_bit_select
 * job_id IN - job ID for logging
 * tres_mc_ptr IN - job's multi-core options
 * cpus_per_core IN - CPUs per core on this node
 * RET 0:more work, 1:fini
 */
static int _set_job_bits1(int node_inx, int job_node_inx, int rem_nodes,
			  sock_gres_t *sock_gres, uint32_t job_id,
			  gres_mc_data_t *tres_mc_ptr, uint16_t cpus_per_core,
			  uint32_t *cores_on_sock, uint32_t total_cores,
			  uint32_t total_res_gres, bool enforce_binding,
			  gres_links_mode_t links_mode)
{
	int gres_cnt;
	uint16_t sock_cnt = 0;
	int g, s;
	gres_job_state_t *gres_js;
	gres_node_state_t *gres_ns;
	int alloc_gres_cnt = 0;
	int max_gres, pick_gres;
	int fini = 0;
	float gres_needed_per_core;

	gres_js = sock_gres->gres_state_job->gres_data;
	gres_ns = sock_gres->gres_state_node->gres_data;
	if (gres_js->gres_per_job == gres_js->total_gres)
		fini = 1;
	sock_cnt = sock_gres->sock_cnt;
	if (job_node_inx == 0)
		gres_js->total_gres = 0;
	max_gres = _job_max_gres(sock_gres, tres_mc_ptr, cpus_per_core,
				 total_cores, rem_nodes);
	gres_cnt = bit_size(gres_js->gres_bit_select[node_inx]);
	if (total_res_gres && (max_gres <= total_res_gres)) {
		gres_js->total_gres += total_res_gres;
		fini = 1;
		return fini;
	} else
		max_gres -= total_res_gres;

	/*
	 * Only the default preference wants to over-select and then trim to the
	 * best connected. Ignored, the first devices found will do. Enforced,
	 * they already come from a set sized for the node, and over-selecting
	 * would defeat that sizing.
	 */
	if ((max_gres > 1) && (links_mode == GRES_LINKS_PREFER) &&
	    (gres_ns->link_len == gres_cnt))
		pick_gres  = NO_VAL16;
	else {
		/*
		 * max_gres can be < 1 if gres_per_job < rem_nodes. Pick at
		 * least one gpu on the node anyway.
		 * For example --gpus=typeA:2,typeB:1 where there is only one
		 * typeA on each node then two nodes are required. Because this
		 * is not a heterogeneous job a typeB gpu does have to be
		 * allocated on each node even though they only requested one
		 * for the job.
		 */
		pick_gres = MAX(max_gres, 1);
	}

	gres_needed_per_core = (float)pick_gres / (float)total_cores;

	/*
	 * Now pick specific GRES for these sockets.
	 * First select all GRES that we might possibly use
	 * Then remove those which are not required and not "best".
	 */
	for (s = 0; ((s < sock_cnt) && (alloc_gres_cnt < pick_gres)); s++) {
		if (!cores_on_sock[s])
			continue;
		int sock_gres_needed = MIN(pick_gres - alloc_gres_cnt,
					   (int)(cores_on_sock[s] *
						 gres_needed_per_core));
		alloc_gres_cnt += _pick_gres_topo(sock_gres, sock_gres_needed,
						  node_inx, s, NULL, NULL,
						  links_mode, enforce_binding);
	}
	if (alloc_gres_cnt < pick_gres)
		alloc_gres_cnt +=
			_pick_gres_topo(sock_gres, (pick_gres - alloc_gres_cnt),
					node_inx, ANY_SOCK_TEST, NULL, NULL,
					links_mode, enforce_binding);
	for (s = 0; ((s < sock_cnt) && (alloc_gres_cnt < pick_gres)); s++) {
		if (!cores_on_sock[s])
			continue;
		alloc_gres_cnt +=
			_pick_gres_topo(sock_gres, (pick_gres - alloc_gres_cnt),
					node_inx, s, NULL, NULL, links_mode,
					enforce_binding);
	}

	if (alloc_gres_cnt == 0 && !enforce_binding) {
		for (s = 0; ((s < sock_cnt) && (alloc_gres_cnt == 0)); s++) {
			if (cores_on_sock[s])
				continue;
			alloc_gres_cnt +=
				_pick_gres_topo(sock_gres, 1, node_inx, s, NULL,
						NULL, links_mode, false);
		}
	}
	if (alloc_gres_cnt == 0) {
		error("%s: job %u failed to find any available GRES on node %s (node_inx %d)",
		      __func__, job_id, node_record_table_ptr[node_inx]->name,
		      node_inx);
	}
	/* Now pick the "best" max_gres GRES with respect to link counts. */
	if ((links_mode != GRES_LINKS_IGNORE) && (alloc_gres_cnt > max_gres)) {
		int best_link_cnt = -1, best_inx = -1;
		for (s = 0; s < gres_cnt; s++) {
			if (!bit_test(gres_js->gres_bit_select[node_inx], s))
				continue;
			for (g = s + 1; g < gres_cnt; g++) {
				if (!bit_test(gres_js->
					      gres_bit_select[node_inx], g))
					continue;
				if (gres_ns->links_cnt[s][g] <=
				    best_link_cnt)
					continue;
				best_link_cnt = gres_ns->links_cnt[s][g];
				best_inx = s;
			}
		}
		while ((alloc_gres_cnt > max_gres) && (best_link_cnt != -1)) {
			int worst_inx = -1, worst_link_cnt = NO_VAL16;
			for (g = 0; g < gres_cnt; g++) {
				if (g == best_inx)
					continue;
				if (!bit_test(gres_js->
					      gres_bit_select[node_inx], g))
					continue;
				if (gres_ns->links_cnt[best_inx][g] >=
				    worst_link_cnt)
					continue;
				worst_link_cnt =
					gres_ns->links_cnt[best_inx][g];
				worst_inx = g;
			}
			if (worst_inx == -1) {
				error("%s: error managing links_cnt", __func__);
				break;
			}
			bit_clear(gres_js->gres_bit_select[node_inx],
				  worst_inx);
			gres_js->gres_cnt_node_select[node_inx]--;
			alloc_gres_cnt--;
		}
	}
	gres_js->total_gres += alloc_gres_cnt + total_res_gres;

	if (gres_js->total_gres >= gres_js->gres_per_job)
		fini = 1;
	return fini;
}

/*
 * Select specific GRES (set GRES bitmap) for this job on this node based upon
 *	per-job resource specification. Use any GRES on the node
 * node_inx IN - global node index
 * job_node_inx IN - node index for this job's allocation
 * sock_gres IN - job/node request specifications, UPDATED: set bits in
 *		  gres_bit_select
 * job_id IN - job ID for logging
 * tres_mc_ptr IN - job's multi-core options
 * used_cores_on_sock IN - cores the job holds on each socket, needed only
 *			   with enforce_binding
 * enforce_binding IN - only use GRES local to sockets the job holds cores on
 * RET 0:more work, 1:fini
 */
static int _set_job_bits2(int node_inx, int job_node_inx,
			  sock_gres_t *sock_gres, uint32_t job_id,
			  gres_mc_data_t *tres_mc_ptr,
			  uint32_t *used_cores_on_sock, bool enforce_binding,
			  gres_links_mode_t links_mode)
{
	int gres_cnt;
	int g, s;
	gres_job_state_t *gres_js;
	gres_node_state_t *gres_ns;
	int fini = 0;
	int *links_cnt = NULL, *sorted_gres = NULL;

	gres_js = sock_gres->gres_state_job->gres_data;
	gres_ns = sock_gres->gres_state_node->gres_data;
	if (gres_js->gres_per_job <= gres_js->total_gres) {
		fini = 1;
		return fini;
	}
	if (!gres_js->gres_bit_select ||
	    !gres_js->gres_bit_select[node_inx]) {
		error("%s: gres_bit_select NULL for job %u on node %s (node_inx %d)",
		      __func__, job_id, node_record_table_ptr[node_inx]->name,
		      node_inx);
		return SLURM_ERROR;
	}

	/*
	 * Identify the GRES (if any) that we want to use as a basis for
	 * maximizing link count (connectivity of the GRES).
	 */
	gres_cnt = bit_size(gres_js->gres_bit_select[node_inx]);
	if (gres_js->gres_per_job > gres_js->total_gres)
		_init_links_sort(gres_ns, gres_cnt, links_mode, &links_cnt,
				 &sorted_gres);
	if (sorted_gres) {
		/* Add links for all gres already selected */
		for (g = 0; g < gres_cnt; g++) {
			if (!bit_test(gres_js->gres_bit_select[node_inx], g))
				continue;
			for (int l = 0; (l < gres_cnt); l++) {
				if ((l == g) ||
				    bit_test(gres_ns->gres_bit_alloc, l))
					continue;
				links_cnt[l] += gres_ns->links_cnt[g][l];
			}
		}
		/* Sort gres by most linked to all previously selected gres */
		sorting_links_cnt = links_cnt;
		qsort(sorted_gres, gres_cnt, sizeof(int),
		      _compare_gres_by_links);
		sorting_links_cnt = NULL;
	}

	/*
	 * Now pick specific GRES for these sockets.
	 * Start with GRES available from any socket, then specific sockets
	 */
	for (s = 0; ((s < sock_gres->sock_cnt) &&
		     (gres_js->gres_per_job > gres_js->total_gres));
	     s++) {
		if (enforce_binding && !used_cores_on_sock[s])
			continue;
		gres_js->total_gres +=
			_pick_gres_topo(sock_gres,
					gres_js->gres_per_job -
						gres_js->total_gres,
					node_inx, s, sorted_gres, links_cnt,
					links_mode, enforce_binding);
	}
	if (gres_js->gres_per_job > gres_js->total_gres)
		gres_js->total_gres +=
			_pick_gres_topo(sock_gres,
					gres_js->gres_per_job -
						gres_js->total_gres,
					node_inx, ANY_SOCK_TEST, sorted_gres,
					links_cnt, links_mode, enforce_binding);

	if (gres_js->gres_per_job <= gres_js->total_gres)
		fini = 1;

	xfree(links_cnt);
	xfree(sorted_gres);
	return fini;
}

/*
 * Select specific GRES (set GRES bitmap) for this job on this node based upon
 *	per-node resource specification
 * node_inx IN - global node index
 * job_node_inx IN - node index for this job's allocation
 * sock_gres IN - job/node request specifications, UPDATED: set bits in
 *		  gres_bit_select
 * job_id IN - job ID for logging
 * tres_mc_ptr IN - job's multi-core options
 */
static int _set_node_bits(int node_inx, int job_node_inx,
			  sock_gres_t *sock_gres, uint32_t job_id,
			  uint32_t *used_cores_on_sock, uint32_t used_core_cnt,
			  uint32_t total_res_gres, bool enforce_binding,
			  gres_links_mode_t links_mode)
{
	int gres_cnt;
	uint16_t sock_cnt = 0;
	int s;
	gres_job_state_t *gres_js;
	gres_node_state_t *gres_ns;
	uint64_t gres_needed;
	int *links_cnt = NULL, *sorted_gres = NULL;
	double gres_needed_per_core;

	gres_js = sock_gres->gres_state_job->gres_data;
	gres_ns = sock_gres->gres_state_node->gres_data;
	sock_cnt =  sock_gres->sock_cnt;

	gres_cnt = bit_size(gres_js->gres_bit_select[node_inx]);
	gres_needed = gres_js->gres_per_node - total_res_gres;
	gres_needed_per_core = (double)gres_needed / (double)used_core_cnt;

	if (!gres_needed)
		return SLURM_SUCCESS;

	_init_links_sort(gres_ns, gres_cnt, links_mode, &links_cnt,
			 &sorted_gres);

	/*
	 * Now pick specific GRES for these sockets.
	 * First: Try to place GRES on sockets relative to allocated cores cnts.
	 * Second: Try to place additional GRES on allocated sockets.
	 * Third: Use any additional available GRES.
	 */
	for (s = 0; ((s < sock_cnt) && gres_needed); s++) {
		if (!used_cores_on_sock[s])
			continue;
		int sock_gres_needed = MIN(gres_needed,
					   (int)(used_cores_on_sock[s] *
						 gres_needed_per_core));
		gres_needed -=
			_pick_gres_topo(sock_gres, sock_gres_needed, node_inx,
					s, sorted_gres, links_cnt, links_mode,
					enforce_binding);
	}

	if (gres_needed) {
		gres_needed -=
			_pick_gres_topo(sock_gres, gres_needed, node_inx,
					ANY_SOCK_TEST, sorted_gres, links_cnt,
					links_mode, enforce_binding);
	}

	/* Try to place additional GRES on allocated sockets. */
	for (s = 0; ((s < sock_cnt) && gres_needed); s++) {
		if (!used_cores_on_sock[s])
			continue;
		gres_needed -= _pick_gres_topo(sock_gres, gres_needed, node_inx,
					       s, sorted_gres, links_cnt,
					       links_mode, enforce_binding);
	}

	/* Use any additional available GRES.  */
	if (gres_needed && !enforce_binding) {
		for (s = 0; ((s < sock_cnt) && gres_needed); s++) {
			/* Sockets we ignored before */
			if (used_cores_on_sock[s])
				continue;
			gres_needed -=
				_pick_gres_topo(sock_gres, gres_needed,
						node_inx, s, sorted_gres,
						links_cnt, links_mode, false);
		}
	}
	xfree(links_cnt);
	xfree(sorted_gres);

	if (gres_needed) {
		error("%s: Insufficient gres/%s allocated for job %u on node %s (node_inx %d) (gres still needed %"PRIu64", total requested: %"PRIu64")",
		      __func__, sock_gres->gres_state_job->gres_name, job_id,
		      node_record_table_ptr[node_inx]->name, node_inx,
		      gres_needed, gres_js->gres_per_node);
		return ESLURM_INVALID_GRES;
	}
	return SLURM_SUCCESS;
}

/*
 * Select specific GRES (set GRES bitmap) for this job on this node based upon
 *	per-task resource specification
 * node_inx IN - global node index
 * sock_gres IN - job/node request specifications, UPDATED: set bits in
 *		  gres_bit_select
 * job_id IN - job ID for logging
 * tasks_per_socket IN - Task count for each socket

 */
static int _set_task_bits(int node_inx, sock_gres_t *sock_gres, uint32_t job_id,
			  uint32_t *tasks_per_socket, uint32_t total_res_gres,
			  bool enforce_binding, gres_links_mode_t links_mode)
{
	uint16_t sock_cnt = 0;
	int gres_cnt, s;
	gres_job_state_t *gres_js;
	gres_node_state_t *gres_ns;
	uint64_t gres_needed, sock_gres_needed;
	int *links_cnt = NULL, *sorted_gres = NULL;

	gres_js = sock_gres->gres_state_job->gres_data;
	gres_ns = sock_gres->gres_state_node->gres_data;
	sock_cnt = sock_gres->sock_cnt;
	gres_cnt = bit_size(gres_js->gres_bit_select[node_inx]);

	if (!tasks_per_socket) {
		error("%s: tasks_per_socket unset for job %u on node %s (node_inx %d)",
		      __func__, job_id, node_record_table_ptr[node_inx]->name,
		      node_inx);
		return ESLURM_INVALID_GRES;
	}

	_init_links_sort(gres_ns, gres_cnt, links_mode, &links_cnt,
			 &sorted_gres);

	gres_needed = _get_task_cnt_node(tasks_per_socket, sock_cnt) *
		gres_js->gres_per_task;
	gres_needed -= total_res_gres;

	/* First pick GRES for active sockets */
	for (s = 0; s < sock_cnt; s++) {
		if (!tasks_per_socket[s])
			continue;
		sock_gres_needed = MIN(gres_needed,
				       (tasks_per_socket[s] *
					gres_js->gres_per_task));
		gres_needed -=
			_pick_gres_topo(sock_gres, sock_gres_needed, node_inx,
					s, sorted_gres, links_cnt, links_mode,
					enforce_binding);
	}
	if (gres_needed)
		gres_needed -=
			_pick_gres_topo(sock_gres, gres_needed, node_inx,
					ANY_SOCK_TEST, sorted_gres, links_cnt,
					links_mode, enforce_binding);

	if (gres_needed && !enforce_binding) {
		/*
		 * Were unable to find gres on sockets that matched tasks.
		 * Trying sockets now.
		 */
		for (s = 0; ((s < sock_cnt) && gres_needed); s++) {
			gres_needed -=
				_pick_gres_topo(sock_gres, gres_needed,
						node_inx, s, sorted_gres,
						links_cnt, links_mode, false);
		}
	}
	xfree(links_cnt);
	xfree(sorted_gres);

	if (gres_needed) {
		/* Something bad happened on task layout for this GRES type */
		error("%s: Insufficient gres/%s allocated for job %u on node %s (node_inx %d) (gres still needed %"PRIu64", total requested: %"PRIu64", gres_per_task: %"PRIu64")",
		      __func__, sock_gres->gres_state_job->gres_name, job_id,
		      node_record_table_ptr[node_inx]->name, node_inx,
		      gres_needed,
		      (_get_task_cnt_node(tasks_per_socket, sock_cnt) *
		       gres_js->gres_per_task), gres_js->gres_per_task);
		return ESLURM_INVALID_GRES;
	}
	return SLURM_SUCCESS;
}

/* Build array to identify task count for each node-socket pair */
static int _build_tasks_per_node_sock(struct job_resources *job_res,
				      uint8_t overcommit,
				      gres_mc_data_t *tres_mc_ptr,
				      uint32_t ***tasks_per_node_socket_ptr)
{
	uint32_t **tasks_per_node_socket;
	int rc = SLURM_SUCCESS, j, node_cnt, job_node_inx = 0;
	int c, s, core_offset;
	int cpus_per_task = 1, cpus_per_node, cpus_per_core;
	int task_per_node_limit = 0;
	int32_t rem_tasks, excess_tasks;
	uint16_t sock_cnt = 0, cores_per_socket_cnt = 0;
	node_record_t *node_ptr;

	rem_tasks = tres_mc_ptr->ntasks_per_job;
	node_cnt = bit_size(job_res->node_bitmap);
	tasks_per_node_socket = xcalloc(node_cnt, sizeof(uint32_t *));
	for (int i = 0; (node_ptr = next_node_bitmap(job_res->node_bitmap, &i));
	     i++) {
		int tasks_per_node = 0;
		if (get_job_resources_cnt(job_res, job_node_inx, &sock_cnt,
					  &cores_per_socket_cnt)) {
			error("%s: failed to get socket/core count", __func__);
			/* Set default of 1 task on socket 0 */
			tasks_per_node_socket[i] = xmalloc(sizeof(uint32_t));
			tasks_per_node_socket[i][0] = 1;
			rem_tasks--;
			continue;
		}
		tasks_per_node_socket[i] =
			xcalloc(sock_cnt + 1, sizeof(uint32_t));
		if (tres_mc_ptr->ntasks_per_node && job_res->tasks_per_node &&
		    job_res->tasks_per_node[job_node_inx]) {
			task_per_node_limit = tres_mc_ptr->ntasks_per_node;
			cpus_per_task = MAX(1, job_res->cpus[job_node_inx] /
						       job_res->tasks_per_node
							       [job_node_inx]);
		} else if (job_res->tasks_per_node &&
			   job_res->tasks_per_node[job_node_inx]) {
			task_per_node_limit =
				job_res->tasks_per_node[job_node_inx];
			cpus_per_task =
				MAX(1, job_res->cpus[job_node_inx] /
				    job_res->tasks_per_node[job_node_inx]);
		} else {
			/*
			 * NOTE: We should never get here.
			 * cpus_per_node reports CPUs actually used by this
			 * job on this node. Divide by cpus_per_task to yield
			 * valid task count on this node. This can be bad on
			 * cores with more than one thread and job fails to
			 * use all threads.
			 */
			error("%s: tasks_per_node not set", __func__);
			cpus_per_node = get_job_resources_cpus(job_res,
							       job_node_inx);
			if (cpus_per_node < 1) {
				error("%s: failed to get cpus_per_node count",
				      __func__);
				/* Set default of 1 task on socket 0 */
				tasks_per_node_socket[i][0] = 1;
				rem_tasks--;
				continue;
			}
			xassert(tres_mc_ptr->cpus_per_task);
			cpus_per_task = tres_mc_ptr->cpus_per_task;
			task_per_node_limit = cpus_per_node / cpus_per_task;
		}
		core_offset = get_job_resources_offset(job_res, job_node_inx++,
						       0, 0);
		if (tres_mc_ptr->threads_per_core)
			cpus_per_core = MIN(node_ptr->tpc,
					    tres_mc_ptr->threads_per_core);
		else
			cpus_per_core = node_ptr->tpc;

		for (s = 0; s < sock_cnt; s++) {
			int tasks_per_socket = 0, tpc, skip_cores = 0;
			for (c = 0; c < cores_per_socket_cnt; c++) {
				j = (s * cores_per_socket_cnt) + c;
				j += core_offset;
				if (!bit_test(job_res->core_bitmap, j))
					continue;
				if (skip_cores > 0) {
					skip_cores--;
					continue;
				}
				if (tres_mc_ptr->ntasks_per_core) {
					tpc = tres_mc_ptr->ntasks_per_core;
				} else {
					tpc = cpus_per_core / cpus_per_task;
					if (tpc < 1) {
						tpc = 1;
						skip_cores = cpus_per_task /
							     node_ptr->tpc;
						skip_cores--;	/* This core */
					}
					/* Start with 1 task per core */
				}
				tasks_per_node_socket[i][s] += tpc;
				tasks_per_node += tpc;
				tasks_per_socket += tpc;
				rem_tasks -= tpc;
				/* NOTE: No support for ntasks_per_board */
				if (tres_mc_ptr->ntasks_per_socket) {
					if (tasks_per_socket >
					    tres_mc_ptr->ntasks_per_socket) {
						excess_tasks =
							tasks_per_socket -
							tres_mc_ptr->
							ntasks_per_socket;
						tasks_per_node_socket[i][s] -=
							excess_tasks;
						rem_tasks += excess_tasks;
					}
					if (tasks_per_socket >=
					    tres_mc_ptr->ntasks_per_socket) {
						break;
					}
				}
			}
		}
		/* Count excess tasks from each socket */
		if (tasks_per_node > task_per_node_limit) {
			excess_tasks = tasks_per_node - task_per_node_limit;
			rem_tasks += excess_tasks;
			/* Use last spot in array as excess_tasks count */
			tasks_per_node_socket[i][sock_cnt] += excess_tasks;
		}
	}
	while ((rem_tasks > 0) && overcommit) {
		for (int i = 0;
		     ((rem_tasks > 0) &&
		      next_node_bitmap(job_res->node_bitmap, &i));
		     i++) {
			for (s = 0; (rem_tasks > 0) && (s < sock_cnt); s++) {
				for (c = 0; c < cores_per_socket_cnt; c++) {
					j = (s * cores_per_socket_cnt) + c;
					if (!bit_test(job_res->core_bitmap, j))
						continue;
					tasks_per_node_socket[i][s]++;
					rem_tasks--;
					break;
				}
			}
		}
	}
	if (rem_tasks > 0) { /* This should never happen */
		error("%s: rem_tasks not zero (%d > 0)", __func__, rem_tasks);
		rc = ESLURM_INVALID_GRES;
	}

	*tasks_per_node_socket_ptr = tasks_per_node_socket;
	return rc;
}

static void _free_tasks_per_node_sock(uint32_t **tasks_per_node_socket,
				      int node_cnt)
{
	if (!tasks_per_node_socket)
		return;

	for (int n = 0; n < node_cnt; n++)
		xfree(tasks_per_node_socket[n]);
	xfree(tasks_per_node_socket);
}

/* Return the count of tasks for a job on a given node */
static uint32_t _get_task_cnt_node(uint32_t *tasks_per_socket, int sock_cnt)
{
	uint32_t task_cnt = 0;

	if (!tasks_per_socket) {
		error("%s: tasks_per_socket is NULL", __func__);
		return 1;	/* Best guess if no data structure */
	}

	for (int s = 0; s < sock_cnt; s++)
		task_cnt += tasks_per_socket[s];

	/* last spot in array is set to track excess_tasks */
	task_cnt -= tasks_per_socket[sock_cnt];

	return task_cnt;
}

/* Determine maximum GRES allocation count on this node; no topology */
static uint64_t _get_job_cnt(sock_gres_t *sock_gres,
			     gres_node_state_t *gres_ns, int rem_node_cnt)
{
	uint64_t avail_gres, max_gres;
	gres_job_state_t *gres_js = sock_gres->gres_state_job->gres_data;

	avail_gres = gres_ns->gres_cnt_avail;
	avail_gres -= MIN(avail_gres, gres_node_cnt_drain_unalloc(gres_ns));
	avail_gres -= MIN(avail_gres, gres_ns->gres_cnt_alloc);
	/* Ensure at least one GRES per node on remaining nodes */
	max_gres = gres_js->gres_per_job - gres_js->total_gres -
		(rem_node_cnt - 1);
	max_gres = MIN(avail_gres, max_gres);

	return max_gres;
}

/* Return count of GRES on this node */
static int _get_gres_node_cnt(gres_node_state_t *gres_ns, int node_inx)
{
	int gres_cnt = 0;

	if (gres_ns->gres_bit_alloc) {
		gres_cnt = bit_size(gres_ns->gres_bit_alloc);
		return gres_cnt;
	}

	/* This logic should be redundant */
	if (gres_ns->topo_gres_bitmap && gres_ns->topo_gres_bitmap[0]) {
		gres_cnt = bit_size(gres_ns->topo_gres_bitmap[0]);
		return gres_cnt;
	}

	/* This logic should also be redundant */
	gres_cnt = 0;
	for (int i = 0; i < gres_ns->topo_cnt; i++)
		gres_cnt += gres_ns->topo_gres_cnt_avail[i];
	return gres_cnt;
}

static int _get_node_sock_specs(struct job_resources *job_res,
				uint16_t *sock_cnt,
				uint16_t *cores_per_socket_cnt,
				int *core_offset,
				uint32_t job_node_inx)
{
	if (get_job_resources_cnt(job_res, job_node_inx, sock_cnt,
				  cores_per_socket_cnt) != SLURM_SUCCESS) {
		error("%s: Invalid socket/core count", __func__);
		return SLURM_ERROR;
	}
	*core_offset = get_job_resources_offset(job_res, job_node_inx, 0, 0);
	if (*core_offset < 0) {
		error("%s: Invalid core offset", __func__);
		return SLURM_ERROR;
	}
	return SLURM_SUCCESS;
}

/* Set array of allocated cores for each socket on this node */
static int _set_used_cnts(select_and_set_args_t *args)
{
	struct job_resources *job_res = args->job_ptr->job_resrcs;
	int core_offset;
	uint16_t cores_per_socket_cnt = 0;
	int socket_inx, begin, core_cnt;

	xassert(job_res->core_bitmap);

	/* Confirm output values are not set yet */
	xassert(args->used_cores_on_sock == NULL);
	xassert(args->used_core_cnt == 0);
	xassert(args->used_sock_cnt == 0);
	xassert(args->sock_cnt == 0);

	_get_node_sock_specs(job_res, &(args->sock_cnt), &cores_per_socket_cnt,
			     &core_offset, args->job_node_inx);

	args->used_cores_on_sock = xcalloc(args->sock_cnt, sizeof(int));
	for (socket_inx = 0; socket_inx < args->sock_cnt; socket_inx++) {
		begin = core_offset + (socket_inx * cores_per_socket_cnt);
		core_cnt = bit_set_count_range(job_res->core_bitmap, begin,
					       begin + cores_per_socket_cnt);
		args->used_cores_on_sock[socket_inx] += core_cnt;
		args->used_core_cnt += core_cnt;
		if (core_cnt)
			args->used_sock_cnt++;
	}

	if (args->used_sock_cnt == 0) {
		error("%s: No allocated cores found", __func__);
		return SLURM_ERROR;
	}

	return SLURM_SUCCESS;
}

static int _set_res_core_bits(uint32_t **res_gres_per_sock,
			      uint32_t *total_res_gres,
			      int *sock_with_res_cnt,
			      select_and_set_args_t *args,
			      sock_gres_t *sock_gres)
{
	struct job_resources *job_res = args->job_ptr->job_resrcs;
	gres_job_state_t *gres_js;
	gres_node_state_t *gres_ns;
	int core_offset;
	int socket_inx, begin, end;
	int gres_cnt;
	int *links_cnt = NULL, *sorted_gres = NULL;
	uint16_t cores_per_socket_cnt = 0;
	uint16_t sock_cnt = 0;
	uint64_t gres_needed;
	uint32_t res_cores_per_gpu =
		node_record_table_ptr[args->node_inx]->res_cores_per_gpu;
	gres_links_mode_t links_mode =
		gres_select_filter_links_mode(args->job_ptr->bit_flags);

	xassert(job_res->core_bitmap);

	if (gres_id_shared(sock_gres->gres_state_job->config_flags)) {
		/* Jobs with shared gres have access to all reserved cores */
		return SLURM_SUCCESS;
	}

	*total_res_gres = 0;
	*sock_with_res_cnt = 0;
	if (*res_gres_per_sock)
		xfree(*res_gres_per_sock);

	if (!res_cores_per_gpu)
		return SLURM_SUCCESS;

	gres_js = sock_gres->gres_state_job->gres_data;
	gres_ns = sock_gres->gres_state_node->gres_data;
	/* Chunks replace links */
	if (gres_chunks_apply(gres_js, gres_ns))
		links_mode = GRES_LINKS_IGNORE;
	gres_cnt = bit_size(gres_js->gres_bit_select[args->node_inx]);

	if (_get_node_sock_specs(job_res, &sock_cnt,
				 &cores_per_socket_cnt, &core_offset,
				 args->job_node_inx) != SLURM_SUCCESS)
		return SLURM_ERROR;

	*res_gres_per_sock = xcalloc(sock_cnt, sizeof(int));
	for (socket_inx = 0; socket_inx < sock_cnt; socket_inx++) {
		begin = core_offset + (socket_inx * cores_per_socket_cnt);
		end =  begin + cores_per_socket_cnt;
		for (int i = begin; i < end; i++) {
			int j = i - core_offset;
			if (bit_test(job_res->core_bitmap, i) &&
			    bit_test(gres_js->res_gpu_cores[args->node_inx], j))
				((*res_gres_per_sock)[socket_inx])++;
		}
		(*res_gres_per_sock)[socket_inx] =
			ROUNDUP((*res_gres_per_sock)[socket_inx],
				res_cores_per_gpu);
		*total_res_gres += (*res_gres_per_sock)[socket_inx];
		if ((*res_gres_per_sock)[socket_inx])
			(*sock_with_res_cnt)++;
	}

	_init_links_sort(gres_ns, gres_cnt, links_mode, &links_cnt,
			 &sorted_gres);

	/*
	 * Now pick specific GRES for these sockets.
	 */
	for (socket_inx = 0; socket_inx < sock_cnt; socket_inx++) {
		/*
		 * Having multiple gpu types on the same socket could result it
		 * picking the wrong gpu type here if the job request non-typed
		 * gpus.
		 *
		 * sock_required here: the job has been charged this socket's
		 * reserved cores, so it has to be given this socket's devices.
		 * The linked set they come from is still the node's.
		 */
		gres_needed = (*res_gres_per_sock)[socket_inx];
		gres_needed -=
			_pick_gres_topo(sock_gres, gres_needed, args->node_inx,
					socket_inx, sorted_gres, links_cnt,
					links_mode, true);
		if (gres_needed && (links_mode == GRES_LINKS_ENFORCE)) {
			/*
			 * The restricted cores the job has been charged tie it
			 * to the devices of this socket, and no large enough
			 * set of those is mutually linked. Both requirements
			 * cannot be met here, and enforce-links is not the one
			 * that gives way, so leave the node to another job
			 * rather than hand this one a device whose restricted
			 * cores it does not hold.
			 */
			log_flag(SELECT_TYPE, "%s: job %u needs %"PRIu64" more linked gres/%s on socket %d of node %s (node_inx %d), which is where its restricted cores are",
				 __func__, args->job_ptr->job_id, gres_needed,
				 sock_gres->gres_state_job->gres_name,
				 socket_inx,
				 node_record_table_ptr[args->node_inx]->name,
				 args->node_inx);
			xfree(links_cnt);
			xfree(sorted_gres);
			xfree(*res_gres_per_sock);
			return ESLURM_INVALID_GRES;
		}
		if (gres_needed) {
			(*res_gres_per_sock)[socket_inx] -= gres_needed;
			*total_res_gres -= gres_needed;
			if (!(*res_gres_per_sock)[socket_inx])
				(*sock_with_res_cnt)--;
			log_flag(SELECT_TYPE, "%s: %pJ on node %s (node_inx %d) holds restricted cores of %"PRIu64" more gres/%s than are free on socket %d, leaving them to be picked elsewhere",
				 __func__, args->job_ptr,
				 node_record_table_ptr[args->node_inx]->name,
				 args->node_inx, gres_needed,
				 sock_gres->gres_state_job->gres_name,
				 socket_inx);
		}
	}
	xfree(links_cnt);
	xfree(sorted_gres);

	return SLURM_SUCCESS;
}

/*
 * Count the devices this job is to be given for this GRES on this node.
 *
 * enforce-links needs this before the first device is picked, to know the size
 * of the linked set to look for and whether the job takes more than one device
 * here at all. The selection loops below divide the node's request between the
 * sockets holding the job's cores, so neither can be derived from what any one
 * of their calls asks for. Mirrors the request-specific dispatch further down.
 * IN sock_gres - job/node request specifications for this node
 * IN args - per-node selection arguments
 * IN node_inx - global node index
 * IN rem_node_cnt - count of nodes remaining to place resources on
 * IN used_sock_cnt - sockets the job is to be given devices on, as settled by
 *                    _settle_used_socks()
 * IN tasks_per_node_socket - per node task count for each socket, only built
 *                            for a per-task request so NULL for the others
 * RET device count, 0 when the request names no GRES counter
 */
static uint64_t _node_gres_cnt(sock_gres_t *sock_gres,
			       select_and_set_args_t *args, int node_inx,
			       int rem_node_cnt, uint32_t used_sock_cnt,
			       uint32_t **tasks_per_node_socket)
{
	gres_job_state_t *gres_js = sock_gres->gres_state_job->gres_data;

	if (gres_js->gres_per_node)
		return gres_js->gres_per_node;
	if (gres_js->gres_per_socket)
		return used_sock_cnt * gres_js->gres_per_socket;
	if (gres_js->gres_per_task) {
		if (!tasks_per_node_socket || !tasks_per_node_socket[node_inx])
			return 0;
		return _get_task_cnt_node(tasks_per_node_socket[node_inx],
					  sock_gres->sock_cnt) *
		       gres_js->gres_per_task;
	}
	if (gres_js->gres_per_job) {
		/*
		 * The share of the per-job request this node is to carry,
		 * worked out the way _set_job_bits1() will hand it out.
		 */
		int max_gres = _job_max_gres(sock_gres, args->tres_mc_ptr,
					     args->node_ptr->tpc,
					     args->used_core_cnt, rem_node_cnt);
		/* Can fall below 1 when gres_per_job < the node count */
		return MAX(max_gres, 0);
	}

	return 0;
}

static int _select_and_set_node(void *x, void *arg)
{
	gres_job_state_t *gres_js;
	gres_node_state_t *gres_ns;
	struct job_resources *job_res;
	int node_cnt, gres_cnt;
	uint32_t job_id;
	bool enforce_binding;
	gres_links_mode_t links_mode;

	node_record_t *node_ptr;
	job_record_t *job_ptr;
	gres_mc_data_t *tres_mc_ptr;
	uint32_t **tasks_per_node_socket;
	uint32_t *res_gres_per_sock = NULL;
	uint32_t *settled_sock = NULL, *used_sock;
	uint32_t used_sock_cnt;
	uint32_t total_res_gres = 0;
	int sock_with_res_cnt = 0;
	int node_inx, job_node_inx, rem_node_cnt;
	int *job_fini, *rc;

	sock_gres_t *sock_gres = x;
	select_and_set_args_t *args = arg;

	node_ptr = args->node_ptr;
	job_ptr = args->job_ptr;
	tres_mc_ptr = args->tres_mc_ptr;
	node_inx = args->node_inx;
	job_node_inx = args->job_node_inx;
	rem_node_cnt = args->rem_node_cnt;
	job_fini = args->job_fini;
	rc = args->rc;

	job_res = job_ptr->job_resrcs;
	job_id = job_ptr->job_id;
	node_cnt = bit_size(job_res->node_bitmap);
	enforce_binding = job_ptr->bit_flags & GRES_ENFORCE_BIND;
	links_mode = gres_select_filter_links_mode(job_ptr->bit_flags);
	/* Shared GRES are slices of one device and have no links */
	if (gres_id_shared(sock_gres->gres_state_job->config_flags))
		links_mode = GRES_LINKS_PREFER;
	gres_js = sock_gres->gres_state_job->gres_data;
	gres_ns = sock_gres->gres_state_node->gres_data;
	if (!gres_js || !gres_ns)
		return 0;
	/* Chunks replace links */
	if (gres_chunks_apply(gres_js, gres_ns))
		links_mode = GRES_LINKS_IGNORE;
	if ((gres_js->gres_per_node ||
	     gres_js->gres_per_socket ||
	     gres_js->gres_per_job) && /* Data needed */
	    !args->used_cores_on_sock) { /* Not built yet */
		*rc = _set_used_cnts(args);
		if (*rc != SLURM_SUCCESS)
			return -1;
	}
	/*
	 * Read the core counts only now that _set_used_cnts() has had the
	 * chance to build them: they are filled in on the first call that
	 * needs them, so taking them at the top of this function would leave
	 * a per-socket request with a socket count of 0, and the node would
	 * hand over no devices at all.
	 */
	used_sock = args->used_cores_on_sock;
	used_sock_cnt = args->used_sock_cnt;
	if (gres_js->gres_per_task && /* Data needed */
	    !*args->tasks_per_node_socket) { /* Not built yet */
		*rc = _build_tasks_per_node_sock(job_res,
						 job_ptr->details->overcommit,
						 tres_mc_ptr,
						 args->tasks_per_node_socket);
		if (*rc != SLURM_SUCCESS)
			return -1;
	}

	tasks_per_node_socket = *args->tasks_per_node_socket;

	if (gres_js->total_node_cnt == 0) {
		gres_js->total_node_cnt = node_cnt;
		gres_js->total_gres = 0;
	}
	if (!gres_js->gres_cnt_node_select) {
		gres_js->gres_cnt_node_select = xcalloc(node_cnt,
							sizeof(uint64_t));
	}

	/* Reinitialize counter */
	if (node_inx == bit_ffs(job_res->node_bitmap))
		gres_js->total_gres = 0;

	if (gres_ns->topo_cnt == 0) {
		/* No topology, just set a count */
		if (gres_js->gres_per_node) {
			gres_js->gres_cnt_node_select[node_inx] =
				gres_js->gres_per_node;
		} else if (gres_js->gres_per_socket) {
			gres_js->gres_cnt_node_select[node_inx] =
				gres_js->gres_per_socket;
			gres_js->gres_cnt_node_select[node_inx] *=
				args->used_sock_cnt;
		} else if (gres_js->gres_per_task) {
			gres_js->gres_cnt_node_select[node_inx] =
				gres_js->gres_per_task;
			gres_js->gres_cnt_node_select[node_inx] *=
				_get_task_cnt_node(
					tasks_per_node_socket[node_inx],
					node_ptr->tot_sockets);
		} else if (gres_js->gres_per_job) {
			gres_js->gres_cnt_node_select[node_inx] = _get_job_cnt(
				sock_gres, gres_ns, rem_node_cnt);
		}
		/*
		 * No per-device topology, so nothing here can be shown linked.
		 * _foreach_remove_unusable() rejects the requests that name a
		 * per-node count; catch the rest here.
		 */
		if ((links_mode == GRES_LINKS_ENFORCE) &&
		    (gres_js->gres_cnt_node_select[node_inx] > 1)) {
			log_flag(SELECT_TYPE, "%s: job %u needs %"PRIu64" gres/%s on node %s (node_inx %d), which has no device topology to enforce links against",
				 __func__, job_id,
				 gres_js->gres_cnt_node_select[node_inx],
				 sock_gres->gres_state_job->gres_name,
				 node_record_table_ptr[node_inx]->name,
				 node_inx);
			gres_js->gres_cnt_node_select[node_inx] = 0;
			*rc = ESLURM_INVALID_GRES;
			return -1;
		}
		gres_js->total_gres += gres_js->gres_cnt_node_select[node_inx];
		return 0;
	}

	/* Working with topology, need to pick specific GRES */
	if (!gres_js->gres_bit_select) {
		gres_js->gres_bit_select = xcalloc(node_cnt,
						   sizeof(bitstr_t *));
	}
	gres_cnt = _get_gres_node_cnt(gres_ns, job_node_inx);
	FREE_NULL_BITMAP(gres_js->gres_bit_select[node_inx]);
	gres_js->gres_bit_select[node_inx] = bit_alloc(gres_cnt);
	gres_js->gres_cnt_node_select[node_inx] = 0;

	*rc = gres_chunks_select(
		sock_gres, job_ptr, node_ptr,
		gres_js->gres_per_task ?
			_get_task_cnt_node(tasks_per_node_socket[node_inx],
					   node_ptr->tot_sockets) :
			0,
		args->used_cores_on_sock);
	if (*rc != SLURM_SUCCESS)
		return -1;

	/*
	 * A per-socket request has its socket count reconciled against the
	 * sockets the job's allocation actually holds cores on, which changes
	 * how many devices this node is to hand over. Settle that first, so
	 * that the count recorded below and the restricted cores pass that
	 * follows both work from the node's real allocation.
	 */
	if (!gres_id_shared(sock_gres->gres_state_job->config_flags) &&
	    !gres_js->gres_per_node && gres_js->gres_per_socket)
		settled_sock =
			_settle_used_socks(sock_gres, tres_mc_ptr, job_id,
					   node_inx, args->used_cores_on_sock,
					   &used_sock_cnt);
	if (settled_sock)
		used_sock = settled_sock;

	/*
	 * Record what this node is to end up with before any device is picked,
	 * so that the enforce-links passes below can size the linked set they
	 * look for against the node rather than against their own share of it.
	 */
	if (links_mode == GRES_LINKS_ENFORCE)
		sock_gres->links_node_gres =
			_node_gres_cnt(sock_gres, args, node_inx, rem_node_cnt,
				       used_sock_cnt, tasks_per_node_socket);

	if (gres_js->res_gpu_cores && gres_js->res_gpu_cores[node_inx] &&
	    !gres_id_shared(sock_gres->gres_state_job->config_flags) &&
	    !(job_ptr->details &&
	      (job_ptr->details->whole_node & WHOLE_NODE_REQUIRED))) {
		*rc = _set_res_core_bits(&res_gres_per_sock, &total_res_gres,
					 &sock_with_res_cnt, args, sock_gres);
		if (*rc != SLURM_SUCCESS) {
			xfree(settled_sock);
			return SLURM_ERROR;
		}
	}

	if (gres_id_shared(sock_gres->gres_state_job->config_flags)) {
		_init_gres_per_bit_select(gres_js, node_inx);
		if (gres_js->gres_per_node) {
			*rc = _set_shared_node_bits(
				node_inx, job_node_inx, sock_gres, job_id,
				enforce_binding, args->used_cores_on_sock);
		} else if (gres_js->gres_per_task) {
			*rc = _set_shared_task_bits(
				node_inx, sock_gres, job_id, enforce_binding,
				(job_ptr->bit_flags &
				 GRES_ONE_TASK_PER_SHARING),
				tasks_per_node_socket[node_inx]);
		} else {
			error("%s job %u job_spec lacks valid shared GRES counter",
			      __func__, job_id);
			*rc = ESLURM_INVALID_GRES;
		}
	} else if (gres_js->gres_per_node) {
		*rc = _set_node_bits(node_inx, job_node_inx, sock_gres, job_id,
				     args->used_cores_on_sock,
				     args->used_core_cnt, total_res_gres,
				     enforce_binding, links_mode);
	} else if (gres_js->gres_per_socket) {
		*rc = _set_sock_bits(node_inx, job_node_inx, sock_gres, job_id,
				     tres_mc_ptr, used_sock, res_gres_per_sock,
				     total_res_gres, used_sock_cnt,
				     enforce_binding, links_mode);
	} else if (gres_js->gres_per_task) {
		*rc = _set_task_bits(node_inx, sock_gres, job_id,
				     tasks_per_node_socket[node_inx],
				     total_res_gres, enforce_binding,
				     links_mode);
	} else if (gres_js->gres_per_job) {
		int tmp =
			_set_job_bits1(node_inx, job_node_inx, rem_node_cnt,
				       sock_gres, job_id, tres_mc_ptr,
				       node_ptr->tpc, args->used_cores_on_sock,
				       args->used_core_cnt, total_res_gres,
				       enforce_binding, links_mode);
		if (*job_fini != 0)
			*job_fini = tmp;
	} else {
		error("%s job %u job_spec lacks GRES counter", __func__,
		      job_id);
	}
	if ((*job_fini) == -1) {
		/*
		 * _set_job_bits1() updates total_gres counter,
		 * this handle other cases.
		 */
		gres_js->total_gres += gres_js->gres_cnt_node_select[node_inx];
	}
	xfree(res_gres_per_sock);
	xfree(settled_sock);
	return 0;
}

static int _foreach_set_job_bits2(void *x, void *arg)
{
	sock_gres_t *sock_gres = x;
	set_job_bits2_args_t *args = arg;
	gres_links_mode_t links_mode = args->links_mode;
	bool tmp;

	if (!sock_gres->gres_state_job->gres_data ||
	    !sock_gres->gres_state_node->gres_data)
		return 0;
	/* Shared GRES have no links */
	if (gres_id_shared(sock_gres->gres_state_job->config_flags))
		links_mode = GRES_LINKS_PREFER;
	/* Chunks replace links */
	else if (gres_chunks_apply(sock_gres->gres_state_job->gres_data,
				   sock_gres->gres_state_node->gres_data))
		links_mode = GRES_LINKS_IGNORE;
	tmp = _set_job_bits2(args->node_inx, args->job_node_inx, sock_gres,
			     args->job_id, args->tres_mc_ptr,
			     args->used_cores_on_sock, args->enforce_binding,
			     links_mode);
	if (args->job_fini != 0)
		args->job_fini = tmp;

	return 0;
}

/*
 * Make final GRES selection for the job
 * sock_gres_list IN - per-socket GRES details, one record per allocated node
 * IN job_ptr - job's pointer
 * tres_mc_ptr IN - job's multi-core options
 * RET SLURM_SUCCESS or error code
 */
extern int gres_select_filter_select_and_set(list_t **sock_gres_list,
					     job_record_t *job_ptr,
					     gres_mc_data_t *tres_mc_ptr)
{
	int i, job_node_inx = 0;
	int node_cnt, rem_node_cnt;
	int job_fini = -1;	/* -1: not applicable, 0: more work, 1: fini */
	uint32_t **tasks_per_node_socket = NULL, job_id;
	int rc = SLURM_SUCCESS;
	node_record_t *node_ptr;
	struct job_resources *job_res = job_ptr->job_resrcs;
	select_and_set_args_t select_and_set_args = {
		.job_ptr = job_ptr,
		.tres_mc_ptr = tres_mc_ptr,
		.tasks_per_node_socket = &tasks_per_node_socket,
		.job_fini = &job_fini,
		.rc = &rc,
	};

	if (!job_res || !job_res->node_bitmap)
		return SLURM_ERROR;

	job_id = job_ptr->job_id;
	node_cnt = bit_size(job_res->node_bitmap);
	rem_node_cnt = bit_set_count(job_res->node_bitmap);
	for (i = 0;
	     ((node_ptr = next_node_bitmap(job_res->node_bitmap, &i)) &&
	      (rc == SLURM_SUCCESS));
	     i++) {
		select_and_set_args.job_node_inx = job_node_inx;
		select_and_set_args.node_inx = i;
		select_and_set_args.node_ptr = node_ptr;
		select_and_set_args.rem_node_cnt = rem_node_cnt;

		/*
		 * These variables are set and used in _select_and_set_node().
		 * We xfree used_cores_on_sock after the list_for_each().
		 */
		select_and_set_args.used_cores_on_sock = NULL;
		select_and_set_args.used_core_cnt = 0;
		select_and_set_args.used_sock_cnt = 0;
		select_and_set_args.sock_cnt = 0;

		(void) list_for_each(sock_gres_list[job_node_inx],
				     _select_and_set_node,
				     &select_and_set_args);
		job_node_inx++;
		rem_node_cnt--;
		xfree(select_and_set_args.used_cores_on_sock);
	}

	if (job_fini == 0) {
		gres_links_mode_t links_mode =
			gres_select_filter_links_mode(job_ptr->bit_flags);
		bool enforce_binding = job_ptr->bit_flags & GRES_ENFORCE_BIND;
		/*
		 * Need more GRES to satisfy gres-per-job option with bitmaps.
		 * This logic will make use of GRES that are not on allocated
		 * sockets and are thus generally less desirable to use, unless
		 * enforce_binding forbids them.
		 */
		job_node_inx = -1;
		for (i = 0; next_node_bitmap(job_res->node_bitmap, &i); i++) {
			select_and_set_args_t used_args = {
				.job_ptr = job_ptr,
				.job_node_inx = ++job_node_inx,
			};
			set_job_bits2_args_t set_job_bits2_args = {
				.enforce_binding = enforce_binding,
				.job_fini = -1,
				.job_id = job_id,
				.job_node_inx = job_node_inx,
				.links_mode = links_mode,
				.node_inx = i,
				.tres_mc_ptr = tres_mc_ptr,
			};

			/*
			 * The first pass frees its per-socket core counts
			 * node by node, so build them again here. Do not let
			 * a success overwrite an error the first pass left in
			 * rc.
			 */
			if (enforce_binding) {
				int used_rc = _set_used_cnts(&used_args);

				if (used_rc != SLURM_SUCCESS) {
					rc = used_rc;
					xfree(used_args.used_cores_on_sock);
					break;
				}
				set_job_bits2_args.used_cores_on_sock =
					used_args.used_cores_on_sock;
			}

			(void) list_for_each(sock_gres_list[job_node_inx],
					     _foreach_set_job_bits2,
					     &set_job_bits2_args);
			xfree(used_args.used_cores_on_sock);
			job_fini = set_job_bits2_args.job_fini;
			if (job_fini == 1)
				break;
		}
		if (job_fini == 0) {
			error("%s job %u failed to satisfy gres-per-job counter",
			      __func__, job_id);
			rc = ESLURM_NODE_NOT_AVAIL;
		}
	}
	_free_tasks_per_node_sock(tasks_per_node_socket, node_cnt);

	return rc;
}
