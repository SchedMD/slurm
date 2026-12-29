/*****************************************************************************\
 *  forward.c - forward RPCs through hierarchical slurmd communications
 *****************************************************************************
 *  Copyright (C) 2006-2007 The Regents of the University of California.
 *  Copyright (C) 2008 Lawrence Livermore National Security.
 *  Produced at Lawrence Livermore National Laboratory (cf, DISCLAIMER).
 *  Written by Danny Auble <auble1@llnl.gov>.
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

#include <errno.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/types.h>
#include <unistd.h>

#include "slurm/slurm.h"

#include "src/common/events.h"
#include "src/common/forward.h"
#include "src/common/hostlist.h"
#include "src/common/macros.h"
#include "src/common/probes.h"
#include "src/common/read_config.h"
#include "src/common/slurm_protocol_defs.h"
#include "src/common/slurm_protocol_pack.h"
#include "src/common/slurm_protocol_socket.h"
#include "src/common/slurm_time.h"
#include "src/common/threadpool.h"
#include "src/common/timers.h"
#include "src/common/xmalloc.h"
#include "src/common/xstring.h"

#include "src/interfaces/auth.h"
#include "src/interfaces/conn.h"
#include "src/interfaces/topology.h"

#define HIGH_LOAD_FORWARD_THREAD_COUNT 256

static pthread_mutex_t global_forward_mutex = PTHREAD_MUTEX_INITIALIZER;
static event_signal_t event_fini = EVENT_INITIALIZER("FWD-TREE-FINISH");
static bool enabled = false;
static bool shutdown_requested = false;
static int thread_count = 0;

static struct {
	/* histogram of the latency from request to run */
	latency_histogram_t request;
	/* histogram of the time to run _forward_thread() */
	latency_histogram_t run;
} forward_stats = {
	.request = LATENCY_HISTOGRAM_INITIALIZER,
	.run = LATENCY_HISTOGRAM_INITIALIZER,
};

static slurm_node_alias_addrs_t *last_alias_addrs = NULL;
static pthread_mutex_t alias_addrs_mutex = PTHREAD_MUTEX_INITIALIZER;

typedef struct {
	pthread_cond_t *notify;
	int            *p_thr_count;
	slurm_msg_t *orig_msg;
	list_t *ret_list;
	int timeout;
	int tree_depth;
	hostlist_t *tree_hl;
	pthread_mutex_t *tree_mutex;
} fwd_tree_t;

static void _start_msg_tree_internal(hostlist_t *hl, hostlist_t **sp_hl,
				     fwd_tree_t *fwd_tree_in,
				     int hl_count);
static void _forward_msg_internal(hostlist_t *hl, hostlist_t **sp_hl,
				  forward_struct_t *fwd_struct,
				  header_t *header, int timeout,
				  int hl_count);
static void _destroy_forward_struct(forward_struct_t *forward_struct);

static void _destroy_tree_fwd(fwd_tree_t *fwd_tree)
{
	if (fwd_tree) {
		FREE_NULL_HOSTLIST(fwd_tree->tree_hl);

		/*
		 * Lock and decrease thread counter, start_msg_tree is waiting
		 * for a null thread count to exit its main loop
		 */
		slurm_mutex_lock(fwd_tree->tree_mutex);
		(*(fwd_tree->p_thr_count))--;
		slurm_cond_signal(fwd_tree->notify);
		slurm_mutex_unlock(fwd_tree->tree_mutex);

		slurm_mutex_lock(&global_forward_mutex);
		thread_count--;
		xassert(thread_count >= 0);
		EVENT_BROADCAST(&event_fini);
		slurm_mutex_unlock(&global_forward_mutex);

		xfree(fwd_tree);
	}
}

/*
 * slurmctld wrote resolve_nodes for other hosts, so it keeps its own
 * addresses. So does a host in another cluster.
 */
static hostlist_t *_resolve_hl_create(slurm_node_alias_addrs_t *alias_addrs)
{
	if (!alias_addrs || !alias_addrs->resolve_nodes ||
	    running_in_slurmctld() || !slurm_conf_resolve_locally_allowed())
		return NULL;

	return hostlist_create(alias_addrs->resolve_nodes);
}

static int _alias_addrs_get_addr(slurm_node_alias_addrs_t *alias_addrs,
				 hostlist_t *resolve_hl, int n, char *name,
				 slurm_addr_t *address, uint16_t flags)
{
	if (!resolve_hl || (hostlist_find(resolve_hl, name) < 0)) {
		*address = alias_addrs->node_addrs[n];
		return SLURM_SUCCESS;
	}

	if (slurm_conf_get_resolved_addr(name, &alias_addrs->node_addrs[n],
					 address, flags))
		return SLURM_ERROR;

	return SLURM_SUCCESS;
}

/*
 * Fall back to slurm.conf only for a name the controller did not list. A
 * listed name that failed to resolve would repeat the same failed lookup.
 */
static int _forward_get_addr(forward_struct_t *fwd_struct,
			     hostlist_t *resolve_hl, char *name,
			     slurm_addr_t *address, uint16_t flags)
{
	int n = -1;

	if (flags & SLURM_PACK_ADDRS) {
		hostlist_t *hl =
			hostlist_create(fwd_struct->alias_addrs->node_list);
		n = hostlist_find(hl, name);
		hostlist_destroy(hl);
	}

	if (n < 0)
		return slurm_conf_get_addr(name, address, flags);

	return _alias_addrs_get_addr(fwd_struct->alias_addrs, resolve_hl, n,
				     name, address, flags);
}

static void _fwd_msg_free(forward_msg_t *fwd_msg)
{
	if (!fwd_msg)
		return;

	/*
	 * alias_addrs members are borrowed from fwd_struct->alias_addrs in the
	 * _forward_thread() path and must not be freed here; NULL them before
	 * destroy_forward(). In the cancel path they are already NULL.
	 */
	fwd_msg->header.forward.alias_addrs.net_cred = NULL;
	fwd_msg->header.forward.alias_addrs.node_addrs = NULL;
	fwd_msg->header.forward.alias_addrs.node_list = NULL;
	fwd_msg->header.forward.alias_addrs.resolve_nodes = NULL;
	destroy_forward(&fwd_msg->header.forward);
	xfree(fwd_msg);
}

static void *_forward_thread(void *arg)
{
	forward_msg_t *fwd_msg = arg;
	forward_struct_t *fwd_struct = fwd_msg->fwd_struct;
	forward_t *fwd_ptr = &fwd_msg->header.forward;
	buf_t *buffer = init_buf(INFINITE);
	list_t *ret_list = NULL;
	conn_t *conn = NULL;
	ret_data_info_t *ret_data_info = NULL;
	char *name = NULL;
	hostlist_t *hl = hostlist_create(fwd_ptr->nodelist);
	hostlist_t *resolve_hl = NULL;
	slurm_addr_t addr;
	char *buf = NULL;
	timespec_t ts_start = timespec_now();

	HISTOGRAM_ADD_DURATION(&forward_stats.request, fwd_msg->ts_requested);

	if (fwd_msg->header.flags & SLURM_PACK_ADDRS)
		resolve_hl = _resolve_hl_create(fwd_struct->alias_addrs);

	/* repeat until we are sure the message was sent */
	while ((name = hostlist_shift(hl))) {
		if (_forward_get_addr(fwd_struct, resolve_hl, name, &addr,
				      fwd_msg->header.flags)) {
			error("%s: can't find address for host %s, check slurm.conf",
			      __func__, name);
			slurm_mutex_lock(&fwd_struct->forward_mutex);
			mark_as_failed_forward(&fwd_struct->ret_list, name,
					       SLURM_UNKNOWN_FORWARD_ADDR);
			xfree(name);
			if (hostlist_count(hl) > 0) {
				slurm_mutex_unlock(&fwd_struct->forward_mutex);
				continue;
			}
			goto cleanup;
		}

		if (!(conn = slurm_open_msg_conn(&addr, NULL))) {
			error("%s: failed to %s (%pA): %m",
			      __func__, name, &addr);

			slurm_mutex_lock(&fwd_struct->forward_mutex);
			mark_as_failed_forward(
				&fwd_struct->ret_list, name,
				SLURM_COMMUNICATIONS_CONNECTION_ERROR);
			xfree(name);
			if (hostlist_count(hl) > 0) {
				slurm_mutex_unlock(&fwd_struct->forward_mutex);
				/* Abandon tree. This way if all the
				 * nodes in the branch are down we
				 * don't have to time out for each
				 * node serially.
				 */
				_forward_msg_internal(hl, NULL, fwd_struct,
						      &fwd_msg->header, 0,
						      hostlist_count(hl));
				continue;
			}
			goto cleanup;
		}

		buf = hostlist_ranged_string_xmalloc(hl);

		xfree(fwd_ptr->nodelist);
		fwd_ptr->nodelist = buf;
		fwd_ptr->cnt = hostlist_count(hl);

		if (fwd_msg->header.flags & SLURM_PACK_ADDRS)
			fwd_ptr->alias_addrs = *(fwd_struct->alias_addrs);

#if 0
		info("sending %d forwards (%s) to %s",
		     fwd_ptr->cnt, fwd_ptr->nodelist, name);
#endif
		if (fwd_ptr->nodelist[0]) {
			debug3("forward: send to %s along with %s",
			       name, fwd_ptr->nodelist);
		} else
			debug3("forward: send to %s ", name);

		pack_header(&fwd_msg->header, buffer);

		/* add forward data to buffer */
		if (remaining_buf(buffer) < fwd_struct->buf_len) {
			int new_size = buffer->processed + fwd_struct->buf_len;
			new_size += 1024; /* padded for paranoia */
			xrealloc_nz(buffer->head, new_size);
			buffer->size = new_size;
		}
		if (fwd_struct->buf_len) {
			memcpy(&buffer->head[buffer->processed],
			       fwd_struct->buf, fwd_struct->buf_len);
			buffer->processed += fwd_struct->buf_len;
		}

		/*
		 * forward message
		 */
		if (slurm_msg_sendto(conn, get_buf_data(buffer),
				     get_buf_offset(buffer)) < 0) {
			error("%s: slurm_msg_sendto: %m", __func__);

			slurm_mutex_lock(&fwd_struct->forward_mutex);
			mark_as_failed_forward(&fwd_struct->ret_list, name,
					       errno);
			xfree(name);
			if (hostlist_count(hl) > 0) {
				FREE_NULL_BUFFER(buffer);
				buffer = init_buf(fwd_struct->buf_len);
				slurm_mutex_unlock(&fwd_struct->forward_mutex);
				conn_g_destroy(conn, true);
				conn = NULL;
				/* Abandon tree. This way if all the
				 * nodes in the branch are down we
				 * don't have to time out for each
				 * node serially.
				 */
				_forward_msg_internal(hl, NULL, fwd_struct,
						      &fwd_msg->header, 0,
						      hostlist_count(hl));
				continue;
			}
			goto cleanup;
		}

		/* These messages don't have a return message, but if
		 * we got here things worked out so make note of the
		 * list of nodes as success.
		 */
		if ((fwd_msg->header.msg_type == REQUEST_SHUTDOWN) ||
		    (fwd_msg->header.msg_type == REQUEST_RECONFIGURE) ||
		    (fwd_msg->header.msg_type == REQUEST_REBOOT_NODES)) {
			slurm_mutex_lock(&fwd_struct->forward_mutex);
			ret_data_info = xmalloc(sizeof(ret_data_info_t));
			list_push(fwd_struct->ret_list, ret_data_info);
			ret_data_info->node_name = name;
			while ((name = hostlist_shift(hl))) {
				ret_data_info =
					xmalloc(sizeof(ret_data_info_t));
				list_push(fwd_struct->ret_list, ret_data_info);
				ret_data_info->node_name = name;
			}
			goto cleanup;
		}

		ret_list = slurm_receive_resp_msgs(conn, fwd_ptr->tree_depth,
						   fwd_ptr->timeout);
		/* info("sent %d forwards got %d back", */
		/*      fwd_ptr->cnt, list_count(ret_list)); */

		if (!ret_list || (fwd_ptr->cnt && list_count(ret_list) <= 1)) {
			slurm_mutex_lock(&fwd_struct->forward_mutex);
			mark_as_failed_forward(&fwd_struct->ret_list, name,
					       errno);
			xfree(name);
			FREE_NULL_LIST(ret_list);
			if (hostlist_count(hl) > 0) {
				FREE_NULL_BUFFER(buffer);
				buffer = init_buf(fwd_struct->buf_len);
				slurm_mutex_unlock(&fwd_struct->forward_mutex);
				conn_g_destroy(conn, true);
				conn = NULL;
				continue;
			}
			goto cleanup;
		} else if ((fwd_ptr->cnt + 1) != list_count(ret_list)) {
			/* this should never be called since the above
			   should catch the failed forwards and pipe
			   them back down, but this is here so we
			   never have to worry about a locked
			   forward_mutex */
			list_itr_t *itr = NULL;
			char *tmp = NULL;
			int first_node_found = 0;
			hostlist_iterator_t *host_itr
				= hostlist_iterator_create(hl);
			error("We shouldn't be here.  We forwarded to %d but only got %d back",
			      (fwd_ptr->cnt + 1), list_count(ret_list));
			while ((tmp = hostlist_next(host_itr))) {
				int node_found = 0;
				itr = list_iterator_create(ret_list);
				while ((ret_data_info = list_next(itr))) {
					if (!ret_data_info->node_name) {
						first_node_found = 1;
						ret_data_info->node_name =
							xstrdup(name);
					}
					if (!xstrcmp(tmp,
						   ret_data_info->node_name)) {
						node_found = 1;
						break;
					}
				}
				list_iterator_destroy(itr);
				if (!node_found) {
					slurm_mutex_lock(&fwd_struct->forward_mutex);
					mark_as_failed_forward(
						&fwd_struct->ret_list,
						tmp,
						SLURM_COMMUNICATIONS_CONNECTION_ERROR);
					slurm_mutex_unlock(&fwd_struct->forward_mutex);
				}
				xfree(tmp);
			}
			hostlist_iterator_destroy(host_itr);
			if (!first_node_found) {
				slurm_mutex_lock(&fwd_struct->forward_mutex);
				mark_as_failed_forward(
					&fwd_struct->ret_list,
					name,
					SLURM_COMMUNICATIONS_CONNECTION_ERROR);
				slurm_mutex_unlock(&fwd_struct->forward_mutex);
			}
		}
		break;
	}
	slurm_mutex_lock(&fwd_struct->forward_mutex);
	if (ret_list) {
		while ((ret_data_info = list_pop(ret_list)) != NULL) {
			if (!ret_data_info->node_name) {
				ret_data_info->node_name = xstrdup(name);
			}
			list_push(fwd_struct->ret_list, ret_data_info);
			debug3("got response from %s",
			       ret_data_info->node_name);
		}
		FREE_NULL_LIST(ret_list);
	}
	xfree(name);
cleanup:
	log_flag(NET, "%s: END: tree forwarding %s from %pA to %s",
		 __func__, rpc_num2string(fwd_msg->header.msg_type),
		 &fwd_msg->header.orig_addr, buf);

	conn_g_destroy(conn, true);
	hostlist_destroy(hl);
	hostlist_destroy(resolve_hl);
	FREE_NULL_BUFFER(buffer);
	fwd_struct->thread_count--;
	xassert(fwd_struct->thread_count >= 0);
	slurm_cond_signal(&fwd_struct->notify);
	slurm_mutex_unlock(&fwd_struct->forward_mutex);

	_fwd_msg_free(fwd_msg);

	HISTOGRAM_ADD_DURATION(&forward_stats.run, ts_start);

	/*
	 * Decrement last: forward_fini() returns once thread_count is 0, and
	 * the caller may then unload the conn plugin used above.
	 */
	slurm_mutex_lock(&global_forward_mutex);
	thread_count--;
	xassert(thread_count >= 0);
	EVENT_BROADCAST(&event_fini);
	slurm_mutex_unlock(&global_forward_mutex);

	return (NULL);
}

static int _fwd_tree_get_addr(fwd_tree_t *fwd_tree, hostlist_t *resolve_hl,
			      char *name, slurm_addr_t *address, uint16_t flags)
{
	slurm_node_alias_addrs_t *alias_addrs =
		&fwd_tree->orig_msg->forward.alias_addrs;

	if ((fwd_tree->orig_msg->flags & SLURM_PACK_ADDRS) &&
	    alias_addrs->node_addrs) {
		hostlist_t *hl = hostlist_create(alias_addrs->node_list);
		int n = hostlist_find(hl, name);
		hostlist_destroy(hl);
		if (n < 0) {
			error("%s: can't find address for host %s in alias_addrs",
			      __func__, name);
			slurm_mutex_lock(fwd_tree->tree_mutex);
			mark_as_failed_forward(&fwd_tree->ret_list, name,
					       SLURM_UNKNOWN_FORWARD_ADDR);
			slurm_cond_signal(fwd_tree->notify);
			slurm_mutex_unlock(fwd_tree->tree_mutex);
			return SLURM_ERROR;
		}
		if (_alias_addrs_get_addr(alias_addrs, resolve_hl, n, name,
					  address, flags)) {
			slurm_mutex_lock(fwd_tree->tree_mutex);
			mark_as_failed_forward(&fwd_tree->ret_list, name,
					       SLURM_UNKNOWN_FORWARD_ADDR);
			slurm_cond_signal(fwd_tree->notify);
			slurm_mutex_unlock(fwd_tree->tree_mutex);
			return SLURM_ERROR;
		}
	} else if (slurm_conf_get_addr(name, address,
				       fwd_tree->orig_msg->flags) ==
		   SLURM_ERROR) {
		error("%s: can't find address for host %s, check slurm.conf",
		      __func__, name);
		slurm_mutex_lock(fwd_tree->tree_mutex);
		mark_as_failed_forward(&fwd_tree->ret_list, name,
				       SLURM_UNKNOWN_FORWARD_ADDR);
		slurm_cond_signal(fwd_tree->notify);
		slurm_mutex_unlock(fwd_tree->tree_mutex);

		return SLURM_ERROR;
	}

	return SLURM_SUCCESS;
}

static void *_fwd_tree_thread(void *arg)
{
	fwd_tree_t *fwd_tree = arg;
	slurm_node_alias_addrs_t *alias_addrs =
		&fwd_tree->orig_msg->forward.alias_addrs;
	hostlist_t *resolve_hl = NULL;
	list_t *ret_list = NULL;
	char *name = NULL;
	char *buf = NULL;
	slurm_msg_t send_msg;

	slurm_msg_t_init(&send_msg);
	send_msg.msg_type = fwd_tree->orig_msg->msg_type;
	send_msg.flags = fwd_tree->orig_msg->flags;
	send_msg.data = fwd_tree->orig_msg->data;
	send_msg.protocol_version = fwd_tree->orig_msg->protocol_version;
	if (fwd_tree->orig_msg->restrict_uid_set)
		slurm_msg_set_r_uid(&send_msg,
				    fwd_tree->orig_msg->restrict_uid);

	resolve_hl = _resolve_hl_create(alias_addrs);

	/* repeat until we are sure the message was sent */
	while ((name = hostlist_shift(fwd_tree->tree_hl))) {
		if (_fwd_tree_get_addr(fwd_tree, resolve_hl, name,
				       &send_msg.address,
				       fwd_tree->orig_msg->flags)) {
			xfree(name);

			continue;
		}

		/*
		 * Tell additional message forwarding to use the same
		 * tree_width; without this, additional message forwarding
		 * defaults to slurm_conf.tree_width (see _forward_thread).
		 */
		send_msg.forward.tree_width =
			fwd_tree->orig_msg->forward.tree_width;
		send_msg.forward.tree_depth = fwd_tree->tree_depth;
		send_msg.forward.timeout = fwd_tree->timeout;
		if ((send_msg.forward.cnt = hostlist_count(fwd_tree->tree_hl))){
			buf = hostlist_ranged_string_xmalloc(
					fwd_tree->tree_hl);
			send_msg.forward.nodelist = buf;
			if (send_msg.flags & SLURM_PACK_ADDRS) {
				send_msg.forward.alias_addrs =
					fwd_tree->orig_msg->forward.alias_addrs;
			}
		} else
			send_msg.forward.nodelist = NULL;

		if (send_msg.forward.nodelist && send_msg.forward.nodelist[0]) {
			debug3("Tree sending to %s along with %s",
			       name, send_msg.forward.nodelist);
		} else
			debug3("Tree sending to %s", name);

		ret_list = slurm_send_addr_recv_msgs(&send_msg, name,
						     fwd_tree->timeout);

		xfree(send_msg.forward.nodelist);

		if (ret_list) {
			int ret_cnt = list_count(ret_list);
			/* This is most common if a slurmd is running
			   an older version of Slurm than the
			   originator of the message.
			*/
			if ((ret_cnt <= send_msg.forward.cnt) &&
			    (errno != SLURM_COMMUNICATIONS_CONNECTION_ERROR)) {
				error("%s: %s failed to forward the message, expecting %d ret got only %d",
				      __func__, name, send_msg.forward.cnt + 1,
				      ret_cnt);
				if (ret_cnt > 1) { /* not likely */
					ret_data_info_t *ret_data_info = NULL;
					list_itr_t *itr =
						list_iterator_create(ret_list);
					while ((ret_data_info =
						list_next(itr))) {
						if (xstrcmp(ret_data_info->
							    node_name, name))
							hostlist_delete_host(
								fwd_tree->
								tree_hl,
								ret_data_info->
								node_name);
					}
					list_iterator_destroy(itr);
				}
			}

			slurm_mutex_lock(fwd_tree->tree_mutex);
			list_transfer(fwd_tree->ret_list, ret_list);
			slurm_cond_signal(fwd_tree->notify);
			slurm_mutex_unlock(fwd_tree->tree_mutex);
			FREE_NULL_LIST(ret_list);
			/* try next node */
			if (ret_cnt <= send_msg.forward.cnt) {
				error("%s: Abandon tree forward by %s, ret_cnt:%u forward.cnt:%u",
				      __func__, name, ret_cnt, send_msg.forward.cnt);
				xfree(name);
				/* Abandon tree. This way if all the
				 * nodes in the branch are down we
				 * don't have to time out for each
				 * node serially.
				 */
				_start_msg_tree_internal(
					fwd_tree->tree_hl, NULL,
					fwd_tree,
					hostlist_count(fwd_tree->tree_hl));
				break;
			}
		} else {
			/* This should never happen (when this was
			 * written slurm_send_addr_recv_msgs always
			 * returned a list */
			error("%s: no return list given from slurm_send_addr_recv_msgs spawned for %s",
			      __func__, name);
			slurm_mutex_lock(fwd_tree->tree_mutex);
			mark_as_failed_forward(
				&fwd_tree->ret_list, name,
				SLURM_COMMUNICATIONS_CONNECTION_ERROR);
 			slurm_cond_signal(fwd_tree->notify);
			slurm_mutex_unlock(fwd_tree->tree_mutex);
			xfree(name);

			continue;
		}

		xfree(name);

		/* check for error and try again */
		if (errno == SLURM_COMMUNICATIONS_CONNECTION_ERROR)
 			continue;

		break;
	}

	hostlist_destroy(resolve_hl);
	_destroy_tree_fwd(fwd_tree);

	return NULL;
}

/*
 * Mark every host in the iterations after j (each sp_hl[] sublist, or one
 * host per remaining hl entry) as a failed forward on ret_list, then signal
 * waiters. Used by the cancel paths once forwarding is shutting down.
 *
 * IN/OUT ret_list - list the failed entries are appended to
 * IN     mutex    - mutex guarding ret_list/notify
 * IN     notify   - condition signaled after the entries are recorded
 * IN     hl       - non-split hostlist (NULL if sp_hl is used)
 * IN/OUT sp_hl    - split hostlist array (NULL if hl is used); entries
 *                   [j+1, hl_count) are drained and freed
 * IN     j        - index of the iteration that hit the shutdown branch
 * IN     hl_count - total number of iterations
 */
static void _fail_remaining_fwds(list_t **ret_list, pthread_mutex_t *mutex,
				 pthread_cond_t *notify, hostlist_t *hl,
				 hostlist_t **sp_hl, int j, int hl_count)
{
	char *name = NULL;

	slurm_mutex_lock(mutex);
	for (j++; j < hl_count; j++) {
		if (sp_hl) {
			while ((name = hostlist_shift(sp_hl[j]))) {
				mark_as_failed_forward(ret_list, name,
						       SLURM_SHUTTING_DOWN);
				xfree(name);
			}
			hostlist_destroy(sp_hl[j]);
			sp_hl[j] = NULL;
		} else if (hl) {
			name = hostlist_shift(hl);
			mark_as_failed_forward(ret_list, name,
					       SLURM_SHUTTING_DOWN);
			xfree(name);
		}
	}
	slurm_cond_signal(notify);
	slurm_mutex_unlock(mutex);
}

/*
 * forward_fini() already completed. Mark every host owned by the current
 * iteration (fwd_tree->tree_hl) and every remaining iteration after j as
 * failed on fwd_tree_in->ret_list so the caller does not wait forever for
 * responses that will never arrive. Frees fwd_tree.
 *
 * IN     fwd_tree    - per-iteration fwd_tree that was going to be handed
 *                      to _fwd_tree_thread; freed by this call
 * IN/OUT fwd_tree_in - caller's fwd_tree; its ret_list is extended with
 *                      failed entries and notify is signaled
 * IN     hl          - non-split hostlist (NULL if sp_hl is used)
 * IN/OUT sp_hl       - split hostlist array (NULL if hl is used); entries
 *                      [j+1, hl_count) are drained and freed
 * IN     j           - index of the iteration that hit the disabled
 *                      branch; iterations after j are drained
 * IN     hl_count    - total number of iterations
 */
static void _cancel_fwd(fwd_tree_t *fwd_tree, fwd_tree_t *fwd_tree_in,
			hostlist_t *hl, hostlist_t **sp_hl, int j, int hl_count)
{
	char *name = NULL;

	slurm_mutex_lock(fwd_tree->tree_mutex);
	while ((name = hostlist_shift(fwd_tree->tree_hl))) {
		mark_as_failed_forward(&fwd_tree->ret_list, name,
				       SLURM_SHUTTING_DOWN);
		xfree(name);
	}
	slurm_cond_signal(fwd_tree->notify);
	slurm_mutex_unlock(fwd_tree->tree_mutex);

	_destroy_tree_fwd(fwd_tree);

	_fail_remaining_fwds(&fwd_tree_in->ret_list, fwd_tree_in->tree_mutex,
			     fwd_tree_in->notify, hl, sp_hl, j, hl_count);
}

/*
 * forward_fini() already completed. Mark the current iteration's host
 * (fwd_msg->header.forward.nodelist) and every remaining iteration after
 * j as failed on fwd_struct->ret_list so the caller does not wait forever
 * for responses that will never arrive. Frees fwd_msg.
 *
 * IN     fwd_msg    - per-iteration forward_msg that was going to be
 *                     handed to _forward_thread; freed by this call
 * IN/OUT fwd_struct - caller's forward_struct; its ret_list is extended
 *                     with failed entries
 * IN     hl         - non-split hostlist (NULL if sp_hl is used)
 * IN/OUT sp_hl      - split hostlist array (NULL if hl is used); entries
 *                     [j+1, hl_count) are drained and freed
 * IN     j          - index of the iteration that hit the disabled
 *                     branch; iterations after j are drained
 * IN     hl_count   - total number of iterations
 */
static void _cancel_fwd_msg(forward_msg_t *fwd_msg,
			    forward_struct_t *fwd_struct, hostlist_t *hl,
			    hostlist_t **sp_hl, int j, int hl_count)
{
	hostlist_t *cur_hl = hostlist_create(fwd_msg->header.forward.nodelist);
	char *name = NULL;

	slurm_mutex_lock(&fwd_struct->forward_mutex);
	while ((name = hostlist_shift(cur_hl))) {
		mark_as_failed_forward(&fwd_struct->ret_list, name,
				       SLURM_SHUTTING_DOWN);
		xfree(name);
	}
	slurm_mutex_unlock(&fwd_struct->forward_mutex);
	FREE_NULL_HOSTLIST(cur_hl);

	_fwd_msg_free(fwd_msg);

	_fail_remaining_fwds(&fwd_struct->ret_list, &fwd_struct->forward_mutex,
			     &fwd_struct->notify, hl, sp_hl, j, hl_count);
}

static void _start_msg_tree_internal(hostlist_t *hl, hostlist_t **sp_hl,
				     fwd_tree_t *fwd_tree_in,
				     int hl_count)
{
	xassert((hl || sp_hl) && !(hl && sp_hl));
	xassert(fwd_tree_in);
	xassert(fwd_tree_in->p_thr_count);
	xassert(fwd_tree_in->tree_mutex);
	xassert(fwd_tree_in->notify);
	xassert(fwd_tree_in->ret_list);

	if (hl)
		xassert(hl_count == hostlist_count(hl));

	if (fwd_tree_in->timeout <= 0)
		/* convert secs to msec */
		fwd_tree_in->timeout = slurm_conf.msg_timeout * 1000;

	for (int j = 0; j < hl_count; j++) {
		fwd_tree_t *fwd_tree = xmalloc(sizeof(*fwd_tree));
		memcpy(fwd_tree, fwd_tree_in, sizeof(fwd_tree_t));

		if (sp_hl) {
			fwd_tree->tree_hl = sp_hl[j];
			sp_hl[j] = NULL;
		} else if (hl) {
			char *name = hostlist_shift(hl);
			fwd_tree->tree_hl = hostlist_create(name);
			xfree(name);
		}

		/* Always track forwarding in thread_count. */
		slurm_mutex_lock(&global_forward_mutex);
		thread_count++;
		xassert(thread_count > 0);
		if (shutdown_requested) {
			slurm_mutex_unlock(&global_forward_mutex);

			slurm_mutex_lock(fwd_tree->tree_mutex);
			(*fwd_tree->p_thr_count)++;
			slurm_mutex_unlock(fwd_tree->tree_mutex);

			_cancel_fwd(fwd_tree, fwd_tree_in, hl, sp_hl, j,
				    hl_count);
			return;
		}
		slurm_mutex_unlock(&global_forward_mutex);

		slurm_mutex_lock(fwd_tree->tree_mutex);
		(*fwd_tree->p_thr_count)++;
		slurm_mutex_unlock(fwd_tree->tree_mutex);

		slurm_thread_create_detached(NULL, _fwd_tree_thread, fwd_tree);
	}
}

static void _forward_msg_internal(hostlist_t *hl, hostlist_t **sp_hl,
				  forward_struct_t *fwd_struct,
				  header_t *header, int timeout,
				  int hl_count)
{
	int j;
	forward_msg_t *fwd_msg = NULL;
	char *buf = NULL;
	const timespec_t ts_requested = timespec_now();

	if (timeout <= 0)
		/* convert secs to msec */
		timeout = slurm_conf.msg_timeout * 1000;

	for (j = 0; j < hl_count; j++) {
		fwd_msg = xmalloc(sizeof(forward_msg_t));

		fwd_msg->ts_requested = ts_requested;
		fwd_msg->fwd_struct = fwd_struct;

		fwd_msg->timeout = timeout;

		memcpy(&fwd_msg->header.orig_addr,
		       &header->orig_addr,
		       sizeof(slurm_addr_t));

		fwd_msg->header.version = header->version;
		fwd_msg->header.flags = header->flags;
		fwd_msg->header.msg_type = header->msg_type;
		fwd_msg->header.body_length = header->body_length;
		fwd_msg->header.ret_list = NULL;
		fwd_msg->header.ret_cnt = 0;

		if (sp_hl) {
			buf = hostlist_ranged_string_xmalloc(sp_hl[j]);
			hostlist_destroy(sp_hl[j]);
		} else {
			buf = hostlist_shift(hl);
		}

		fwd_msg->header.forward = FORWARD_INITIALIZER;
		fwd_msg->header.forward.nodelist = buf;
		fwd_msg->header.forward.tree_width = header->forward.tree_width;
		fwd_msg->header.forward.tree_depth = header->forward.tree_depth;
		fwd_msg->header.forward.timeout = header->forward.timeout;

		slurm_mutex_lock(&global_forward_mutex);
		if (shutdown_requested) {
			slurm_mutex_unlock(&global_forward_mutex);

			_cancel_fwd_msg(fwd_msg, fwd_struct, hl, sp_hl, j,
					hl_count);
			return;
		}
		thread_count++;
		xassert(thread_count > 0);
		slurm_mutex_unlock(&global_forward_mutex);

		/*
		 * Track the new thread on fwd_struct so forward_wait() can tell
		 * when it is safe to destroy it
		 */
		slurm_mutex_lock(&fwd_struct->forward_mutex);
		fwd_struct->thread_count++;
		slurm_mutex_unlock(&fwd_struct->forward_mutex);

		log_flag(NET, "%s: BEGIN: tree forwarding %s from %pA to %s",
			 __func__, rpc_num2string(fwd_msg->header.msg_type),
			 &fwd_msg->header.orig_addr, buf);

		slurm_thread_create_detached(NULL, _forward_thread, fwd_msg);
	}
}

/*
 * No forward thread was started, so nothing else will record a reply.
 * Mark every node in hl as failed so forward_wait() gets the replies it
 * expects and the sender learns which nodes were not reached.
 */
static void _fail_all_fwds(forward_struct_t *fwd_struct, hostlist_t *hl)
{
	char *name = NULL;

	slurm_mutex_lock(&fwd_struct->forward_mutex);
	while ((name = hostlist_shift(hl))) {
		mark_as_failed_forward(&fwd_struct->ret_list, name,
				       SLURM_COMMUNICATIONS_SEND_ERROR);
		xfree(name);
	}
	slurm_mutex_unlock(&fwd_struct->forward_mutex);
}

/*
 * forward_msg        - logic to forward a message which has been received and
 *                      accumulate the return codes from processes getting the
 *                      forwarded message
 *
 * IN: forward_struct - forward_struct_t *   - holds information about message
 *                                             that needs to be forwarded to
 *                                             children processes
 * IN: header         - header_t             - header from message that came in
 *                                             needing to be forwarded.
 * RET: SLURM_SUCCESS - int
 */
extern int forward_msg(forward_struct_t *forward_struct, header_t *header)
{
	hostlist_t *hl = NULL;
	hostlist_t **sp_hl;
	int hl_count = 0, depth, check_hl_cnt;

#ifndef NDEBUG
	slurm_mutex_lock(&global_forward_mutex);
	xassert(enabled);
	slurm_mutex_unlock(&global_forward_mutex);
#endif

	if (!forward_struct->ret_list) {
		error("didn't get a ret_list from forward_struct");
		/* Nowhere to record replies, so there are none to wait for */
		forward_struct->fwd_cnt = 0;
		return SLURM_ERROR;
	}
	if (!(hl = hostlist_create(header->forward.nodelist))) {
		error("%s: unable to parse the forward list", __func__);
		forward_struct->fwd_cnt = 0;
		return SLURM_ERROR;
	}
	hostlist_uniq(hl);

	/*
	 * The count in the header is untrusted and can be higher than the
	 * number of nodes in the list, which would make forward_wait() wait
	 * forever. Each unique entry in the list is forwarded to once and
	 * produces exactly one reply, so expect that many.
	 * Use int check_hl_cnt for the check since fwd_cnt is a uint16_t that
	 * may overflow when the hostlist is long.
	 */
	check_hl_cnt = hostlist_count(hl);
	forward_struct->fwd_cnt = check_hl_cnt;

	/*
	 * Senders count the unique nodes in the list, so these must agree. The
	 * list did not come from a Slurm sender and can be arbitrarily long, so
	 * don't enumerate it. Nothing was started that needs replies.
	 */
	if (check_hl_cnt != header->forward.cnt) {
		error("%s: forward count %u in the header doesn't match the %d nodes in the forward list",
		      __func__, header->forward.cnt, check_hl_cnt);
		forward_struct->fwd_cnt = 0;
		hostlist_destroy(hl);
		return SLURM_ERROR;
	}

	/*
	 * The header count is the number of nodes to forward to, which can't be
	 * known if an entry is a hostlist function such as switch{} that the
	 * topology plugin would expand. Forward lists only hold node names.
	 */
	if (xstrchr(header->forward.nodelist, '{')) {
		error("%s: hostlist functions are not allowed in a forward list",
		      __func__);
		forward_struct->fwd_cnt = 0;
		hostlist_destroy(hl);
		return SLURM_ERROR;
	}

	/* The new timeout is scaled by the received tree depth */
	if (!header->forward.tree_depth) {
		error("%s: invalid forward tree depth of zero", __func__);
		forward_struct->fwd_cnt = 0;
		hostlist_destroy(hl);
		return SLURM_ERROR;
	}

	if (header->flags & SLURM_PACK_ADDRS) {
		forward_struct->alias_addrs = extract_net_cred(
			header->forward.alias_addrs.net_cred, header->version);
		if (!forward_struct->alias_addrs) {
			error("unable to extract net_cred");
			_fail_all_fwds(forward_struct, hl);
			hostlist_destroy(hl);
			return SLURM_ERROR;
		}
		forward_struct->alias_addrs->net_cred =
			header->forward.alias_addrs.net_cred;
		header->forward.alias_addrs.net_cred = NULL;
	}

	if ((depth = topology_g_split_hostlist(hl, &sp_hl, &hl_count,
					       header->forward.tree_width)) ==
	    SLURM_ERROR) {
		error("unable to split forward hostlist");
		_fail_all_fwds(forward_struct, hl);
		hostlist_destroy(hl);
		return SLURM_ERROR;
	}

	/* Calculate the new timeout based on the original timeout */
	header->forward.timeout = (header->forward.timeout * depth) /
		header->forward.tree_depth;
	header->forward.tree_depth = depth;
	forward_struct->timeout = header->forward.timeout;

	log_flag(NET, "%s: forwarding messages to %u nodes with timeout of %d",
		 __func__, forward_struct->fwd_cnt, forward_struct->timeout);

	_forward_msg_internal(NULL, sp_hl, forward_struct, header,
			      forward_struct->timeout, hl_count);

	xfree(sp_hl);
	hostlist_destroy(hl);
	return SLURM_SUCCESS;
}

static void _get_alias_addrs(hostlist_t *hl, slurm_msg_t *msg, int *cnt)
{
	hostlist_iterator_t *hi;
	char *node_name, *resolve_nodes = NULL;
	int addr_index = 0;
	forward_t *forward = &(msg->forward);

	if (!(msg->flags & SLURM_PACK_ADDRS))
		return;

	/*
	 * resolve_nodes comes from the caller, which is the only side that
	 * knows the node records, so carry it across the rebuild below.
	 */
	resolve_nodes = forward->alias_addrs.resolve_nodes;
	forward->alias_addrs.resolve_nodes = NULL;
	slurm_free_node_alias_addrs_members(&forward->alias_addrs);
	forward->alias_addrs.resolve_nodes = resolve_nodes;

	forward->alias_addrs.node_addrs = xcalloc(*cnt, sizeof(slurm_addr_t));

	hi = hostlist_iterator_create(hl);
	while ((node_name = hostlist_next(hi))) {
		slurm_addr_t *addr =
			&forward->alias_addrs.node_addrs[addr_index];
		/* Keep the controller's address for locally resolved nodes */
		if (!slurm_conf_get_ctld_addr(node_name, addr) ||
		    !slurm_conf_get_addr(node_name, addr, msg->flags)) {
			++addr_index;
		} else {
			hostlist_remove(hi);
			(*cnt)--;
		}
		xfree(node_name);
	}
	hostlist_iterator_destroy(hi);

	forward->alias_addrs.node_list = hostlist_ranged_string_xmalloc(hl);
	forward->alias_addrs.node_cnt = *cnt;

	forward->alias_addrs.net_cred =
		create_net_cred(&forward->alias_addrs, msg->protocol_version);
}

/*
 * Get dynamic addrs if forwarding to a unknown/unresolvable nodes.
 */
static void _get_dynamic_addrs(hostlist_t *hl, slurm_msg_t *msg)
{
	char *name;
	hostlist_iterator_t *itr;
	bool try_last = false;
	hostlist_t *hl_last = NULL;

	xassert(hl);
	xassert(msg);

	if (running_in_daemon())
		return;

	if (msg->flags & SLURM_PACK_ADDRS)
		return;

	itr = hostlist_iterator_create(hl);
	slurm_mutex_lock(&alias_addrs_mutex);
	if (last_alias_addrs &&
	    (last_alias_addrs->expiration - time(NULL)) > 10) {
		try_last = true;
		hl_last = hostlist_create(last_alias_addrs->node_list);
	}

	while ((name = hostlist_next(itr))) {
		slurm_node_alias_addrs_t *alias_addrs = NULL;
		char *nodelist;
		bool dynamic;

		if (!slurm_conf_check_addr(name, &dynamic) && !dynamic) {
			xfree(name);
			continue;
		}

		if (try_last && (hostlist_find(hl_last, name) >= 0)) {
			msg->flags |= SLURM_PACK_ADDRS;
			xfree(name);
			continue;
		}
		try_last = false;
		nodelist = hostlist_ranged_string_xmalloc(hl);
		/* Do not hold the cache lock across the controller RPC. */
		slurm_mutex_unlock(&alias_addrs_mutex);
		if (!slurm_get_node_alias_addrs(nodelist, &alias_addrs)) {
			msg->flags |= SLURM_PACK_ADDRS;
		}
		slurm_mutex_lock(&alias_addrs_mutex);
		slurm_free_node_alias_addrs(last_alias_addrs);
		last_alias_addrs = alias_addrs;
		xfree(name);
		xfree(nodelist);
		break;
	}
	hostlist_iterator_destroy(itr);
	hostlist_destroy(hl_last);

	if (last_alias_addrs && (msg->flags & SLURM_PACK_ADDRS)) {
		slurm_copy_node_alias_addrs_members(&(msg->forward.alias_addrs),
						    last_alias_addrs);
	}
	slurm_mutex_unlock(&alias_addrs_mutex);
}

/*
 * start_msg_tree  - logic to begin the forward tree and
 *                   accumulate the return codes from processes getting the
 *                   forwarded message
 *
 * IN: hl          - hostlist_t   - list of every node to send message to
 * IN: msg         - slurm_msg_t  - message to send.
 * IN: timeout     - int          - how long to wait in milliseconds.
 * RET list_t *    - list containing the responses of the children
 *		     (if any) we forwarded the message to. list
 *		     containing type (ret_data_info_t).
 */
extern list_t *start_msg_tree(hostlist_t *hl, slurm_msg_t *msg, int timeout)
{
	fwd_tree_t fwd_tree;
	pthread_mutex_t tree_mutex;
	pthread_cond_t notify;
	int count = 0;
	list_t *ret_list = NULL;
	int thr_count = 0;
	int host_count = 0;
	hostlist_t **sp_hl;
	int hl_count = 0, depth;

	xassert(hl);
	xassert(msg);

	if (timeout <= 0) {
		/* convert secs to msec */
		timeout = slurm_conf.msg_timeout * MSEC_IN_SEC;
	}

	hostlist_uniq(hl);
	host_count = hostlist_count(hl);

	_get_alias_addrs(hl, msg, &host_count);
	_get_dynamic_addrs(hl, msg);

	if (running_in_slurmctld())
		depth = topology_g_split_hostlist(hl, &sp_hl, &hl_count,
						  msg->forward.tree_width);
	else
		depth = hostlist_split_treewidth(hl, &sp_hl, &hl_count,
						 msg->forward.tree_width);

	if (depth == SLURM_ERROR) {
		error("unable to split forward hostlist");
		return NULL;
	}
	slurm_mutex_init(&tree_mutex);
	slurm_cond_init(&notify, NULL);

	ret_list = list_create(destroy_data_info);

	memset(&fwd_tree, 0, sizeof(fwd_tree));
	fwd_tree.orig_msg = msg;
	fwd_tree.ret_list = ret_list;
	fwd_tree.tree_depth = depth;
	fwd_tree.timeout = 2 * depth * timeout;
	fwd_tree.notify = &notify;
	fwd_tree.p_thr_count = &thr_count;
	fwd_tree.tree_mutex = &tree_mutex;

	_start_msg_tree_internal(NULL, sp_hl, &fwd_tree, hl_count);

	xfree(sp_hl);

	slurm_mutex_lock(&tree_mutex);

	count = list_count(ret_list);
	debug2("Tree head got back %d looking for %d", count, host_count);
	while (thr_count > 0) {
		slurm_cond_wait(&notify, &tree_mutex);
		count = list_count(ret_list);
		debug2("Tree head got back %d", count);
	}
	xassert(count >= host_count);	/* Tree head did not get all responses,
					 * but no more active fwd threads!*/
	slurm_mutex_unlock(&tree_mutex);

	slurm_mutex_destroy(&tree_mutex);
	slurm_cond_destroy(&notify);

	return ret_list;
}

/*
 * mark_as_failed_forward- mark a node as failed and add it to "ret_list"
 *
 * IN: ret_list       - list_t ** - ret_list to put ret_data_info
 * IN: node_name      - char *   - node name that failed
 * IN: err            - int      - error message from attempt
 *
 */
extern void mark_as_failed_forward(list_t **ret_list, char *node_name, int err)
{
	ret_data_info_t *ret_data_info = NULL;

	log_flag(NET, "%s: forward to %s failed: %s",
		 __func__, node_name, slurm_strerror(err));

	if (!*ret_list)
		*ret_list = list_create(destroy_data_info);

	ret_data_info = xmalloc(sizeof(ret_data_info_t));
	ret_data_info->node_name = xstrdup(node_name);
	ret_data_info->type = RESPONSE_FORWARD_FAILED;
	ret_data_info->err = err;
	list_push(*ret_list, ret_data_info);
}

extern void forward_wait(slurm_msg_t * msg)
{
	int count = 0;

	/* wait for all the other messages on the tree under us */
	if (msg->forward_struct) {
		debug2("looking for %d", msg->forward_struct->fwd_cnt);
		slurm_mutex_lock(&msg->forward_struct->forward_mutex);
		count = 0;
		if (msg->ret_list != NULL)
			count = list_count(msg->ret_list);

		debug2("Got back %d", count);

		/*
		 * Wait for the expected number of returns and for all the
		 * threads with a reference to forward_struct to exit
		 */
		while ((count < msg->forward_struct->fwd_cnt) ||
		       (msg->forward_struct->thread_count > 0)) {
			log_flag(NET, "%s: [%pA] %s RPC waiting on %d/%d replies forwarded by %d threads",
				 __func__, &msg->address,
				 rpc_num2string(msg->msg_type), count,
				 msg->forward_struct->fwd_cnt,
				 msg->forward_struct->thread_count);

			slurm_cond_wait(&msg->forward_struct->notify,
					&msg->forward_struct->forward_mutex);

			if (msg->ret_list != NULL) {
				count = list_count(msg->ret_list);
			}
			debug2("Got back %d", count);
		}
		debug2("Got them all");
		slurm_mutex_unlock(&msg->forward_struct->forward_mutex);
	}
}

extern void forward_free(slurm_msg_t *msg)
{
	forward_wait(msg);
	_destroy_forward_struct(msg->forward_struct);
	msg->forward_struct = NULL;
}

extern void fwd_set_alias_addrs(slurm_node_alias_addrs_t *alias_addrs)
{
	if (!alias_addrs)
		return;

	slurm_mutex_lock(&alias_addrs_mutex);

	if (!last_alias_addrs)
		last_alias_addrs = xmalloc(sizeof(*last_alias_addrs));
	slurm_copy_node_alias_addrs_members(last_alias_addrs, alias_addrs);

	slurm_mutex_unlock(&alias_addrs_mutex);
}

extern void destroy_data_info(void *object)
{
	ret_data_info_t *ret_data_info = object;
	if (ret_data_info) {
		slurm_free_msg_data(ret_data_info->type,
				    ret_data_info->data);
		xfree(ret_data_info->node_name);
		xfree(ret_data_info);
	}
}

extern void destroy_forward(forward_t *forward)
{
	if (forward->init == FORWARD_INIT) {
		slurm_free_node_alias_addrs_members(&forward->alias_addrs);
		xfree(forward->nodelist);
		forward->init = 0;
	} else {
		error("%s: no init", __func__);
	}
}

static void _destroy_forward_struct(forward_struct_t *forward_struct)
{
	if (forward_struct) {
		xfree(forward_struct->buf);
		slurm_mutex_destroy(&forward_struct->forward_mutex);
		slurm_cond_destroy(&forward_struct->notify);
		slurm_free_node_alias_addrs(forward_struct->alias_addrs);
		xfree(forward_struct);
	}
}

static void _probe_verbose(probe_log_t *log)
{
	char histogram[LATENCY_METRIC_HISTOGRAM_STR_LEN] = { 0 };

	probe_log(log, "state: enabled:%c thread_count:%d",
		  BOOL_CHARIFY(enabled), thread_count);

	(void) latency_histogram_print_labels(histogram, sizeof(histogram));
	probe_log(log, "histogram: %s", histogram);

	(void) latency_histogram_print(&forward_stats.request, histogram,
				       sizeof(histogram));
	probe_log(log, "request histogram: %s", histogram);

	(void) latency_histogram_print(&forward_stats.run, histogram,
				       sizeof(histogram));
	probe_log(log, "run histogram: %s", histogram);
}

static probe_status_t _probe(probe_log_t *log, void *arg)
{
	probe_status_t status = PROBE_RC_UNKNOWN;

	slurm_mutex_lock(&global_forward_mutex);

	if (log)
		_probe_verbose(log);

	if (!enabled)
		status = PROBE_RC_ONLINE;
	else if (thread_count >= HIGH_LOAD_FORWARD_THREAD_COUNT)
		status = PROBE_RC_BUSY;
	else
		status = PROBE_RC_READY;

	slurm_mutex_unlock(&global_forward_mutex);

	return status;
}

extern void forward_init(void)
{
	slurm_mutex_lock(&global_forward_mutex);

	if (!enabled) {
		log_flag(NET, "%s: tree forwarding enabled", __func__);
		probe_register("tree-forward", _probe, NULL);
		enabled = true;
		shutdown_requested = false;
	}

	slurm_mutex_unlock(&global_forward_mutex);
}

extern void forward_fini(void)
{
	DEF_TIMERS;

	START_TIMER;

	slurm_mutex_lock(&global_forward_mutex);

	if (!enabled) {
		xassert(!thread_count);
		slurm_mutex_unlock(&global_forward_mutex);
		return;
	}

	enabled = false;
	shutdown_requested = true;

	while (thread_count > 0) {
		log_flag(NET, "%s: tree forwarding waiting for %d threads for %s",
			 __func__, thread_count, TIMER_STR());

		EVENT_WAIT(&event_fini, &global_forward_mutex);
	}

	slurm_mutex_unlock(&global_forward_mutex);

	END_TIMER2(__func__);

	log_flag(NET, "%s: tree forwarding shutdown complete after %s",
		 __func__, TIMER_STR());
}
