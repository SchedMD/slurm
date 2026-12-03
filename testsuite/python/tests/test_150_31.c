/*****************************************************************************\
 *  test_150_31.c - Send a request with a forward list to a slurmd.
 *****************************************************************************
 *  Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 *
 *  This file is part of Slurm, a resource management program.
 *  For details, see <https://slurm.schedmd.com/>.
\*****************************************************************************/

/*
 * Usage: test_150_31 <mode> <node_name> [forward_nodelist]
 *
 * Sends one request to the slurmd of <node_name> and asks it to forward the
 * request to <forward_nodelist>, as a Slurm client does for the nodes behind
 * the first one of a tree. The forward list is sent as given, so it may name
 * nodes that do not exist. Without a list nothing is forwarded.
 *
 * <mode> is one of:
 *   ping    REQUEST_PING with a valid credential
 *   notify  REQUEST_JOB_NOTIFY for a job that does not exist, which the
 *           slurmd handles without sending a reply
 *
 * Prints one line per reply and exits 0, or exits 1 if the request could not
 * be sent:
 *   "REPLY RC=<n>"                the answer of <node_name> itself
 *   "FORWARDED NODE=<name> ..."   the answer of a node it forwarded to
 *   "FAILED NODE=<name> ..."      a node the request was not forwarded to
 *   "NO REPLY ..."                <node_name> did not answer
 */

#include <errno.h>
#include <stdio.h>

#include "slurm/slurm.h"
#include "slurm/slurm_errno.h"

#include "src/common/forward.h"
#include "src/common/hostlist.h"
#include "src/common/list.h"
#include "src/common/read_config.h"
#include "src/common/slurm_protocol_api.h"
#include "src/common/slurm_protocol_defs.h"
#include "src/common/xmalloc.h"
#include "src/common/xstring.h"
#include "src/interfaces/conn.h"

/* Above any MaxJobId, so no job has it */
#define NO_SUCH_JOB_ID 0x7ffffff0
/* How long to wait for the reply, in milliseconds */
#define REPLY_TIMEOUT 10000

int main(int argc, char **argv)
{
	job_notify_msg_t notify = {
		.message = "test_150_31",
		.step_id = SLURM_STEP_ID_INITIALIZER,
	};
	slurm_msg_t req;
	conn_t *conn = NULL;
	list_t *ret_list = NULL;
	ret_data_info_t *ret_data_info = NULL;
	char *mode = NULL, *node_name = NULL;

	if ((argc != 3) && (argc != 4)) {
		fprintf(stderr,
			"Usage: %s <mode> <node_name> [forward_nodelist]\n",
			argv[0]);
		return 1;
	}
	mode = argv[1];
	node_name = argv[2];

	slurm_init(NULL);

	slurm_msg_t_init(&req);
	req.msg_type = REQUEST_PING;
	req.forward = FORWARD_INITIALIZER;
	req.forward.tree_depth = 1;
	slurm_msg_set_r_uid(&req, SLURM_AUTH_UID_ANY);

	if (!xstrcmp(mode, "notify")) {
		notify.step_id.job_id = NO_SUCH_JOB_ID;
		req.msg_type = REQUEST_JOB_NOTIFY;
		req.data = &notify;
	} else if (xstrcmp(mode, "ping")) {
		fprintf(stderr, "Invalid mode '%s'\n", mode);
		return 1;
	}

	if (argc == 4) {
		hostlist_t *hl = hostlist_create(argv[3]);

		if (!hl) {
			fprintf(stderr, "Invalid forward list '%s'\n", argv[3]);
			return 1;
		}
		req.forward.cnt = hostlist_count(hl);
		req.forward.nodelist = xstrdup(argv[3]);
		req.forward.timeout = REPLY_TIMEOUT;
		req.forward.tree_width = slurm_conf.tree_width;
		hostlist_destroy(hl);
	}

	if (slurm_conf_get_addr(node_name, &req.address, 0) != SLURM_SUCCESS) {
		fprintf(stderr, "Unable to get the address of %s\n", node_name);
		return 1;
	}

	if (!(conn = slurm_open_msg_conn(&req.address, NULL))) {
		fprintf(stderr, "Unable to connect to %s: %s\n", node_name,
			slurm_strerror(errno));
		return 1;
	}

	if (slurm_send_node_msg(conn, &req) < 0) {
		fprintf(stderr, "Unable to send the request to %s: %s\n",
			node_name, slurm_strerror(errno));
		return 1;
	}

	if (!(ret_list = slurm_receive_msgs(conn, req.forward.tree_depth,
					    REPLY_TIMEOUT))) {
		printf("NO REPLY ERR=%s\n", slurm_strerror(errno));
	}

	while (ret_list && (ret_data_info = list_pop(ret_list))) {
		if (ret_data_info->type == RESPONSE_FORWARD_FAILED) {
			printf("FAILED NODE=%s ERR=%s\n",
			       ret_data_info->node_name,
			       slurm_strerror(ret_data_info->err));
		} else if (ret_data_info->node_name) {
			printf("FORWARDED NODE=%s RC=%u\n",
			       ret_data_info->node_name,
			       slurm_get_return_code(ret_data_info->type,
						     ret_data_info->data));
		} else {
			printf("REPLY RC=%u\n",
			       slurm_get_return_code(ret_data_info->type,
						     ret_data_info->data));
		}
		destroy_data_info(ret_data_info);
	}

	FREE_NULL_LIST(ret_list);
	conn_g_destroy(conn, true);
	xfree(req.forward.nodelist);
	slurm_fini();
	return 0;
}
