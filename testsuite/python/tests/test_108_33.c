/*****************************************************************************\
 *  test_108_33.c - Send one REQUEST_NODE_INFO with a given last_update.
 *****************************************************************************
 *  Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
\*****************************************************************************/

/*
 * Usage: test_108_33 <last_update>
 *
 * Asks slurmctld for the node table if it changed since <last_update>, a Unix
 * time in seconds, the same way a client with cached node data does.
 *
 * Prints "NO_CHANGE" if slurmctld replied SLURM_NO_CHANGE_IN_DATA, or
 * "CHANGED <time>" if it sent the node table, where <time> is the update time
 * slurmctld stamped on the reply, and exits 0. Exits 1 on any other error.
 */

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#include "slurm/slurm.h"
#include "slurm/slurm_errno.h"

int main(int argc, char **argv)
{
	node_info_msg_t *node_info = NULL;
	char *endptr = NULL;
	time_t last_update;

	if (argc != 2) {
		fprintf(stderr, "Usage: %s <last_update>\n", argv[0]);
		return 1;
	}

	last_update = (time_t) strtoll(argv[1], &endptr, 10);
	if (!argv[1][0] || *endptr) {
		fprintf(stderr, "Invalid last_update: %s\n", argv[1]);
		return 1;
	}

	slurm_init(NULL);

	if (slurm_load_node(last_update, &node_info, SHOW_ALL)) {
		int err = errno;

		if (err == SLURM_NO_CHANGE_IN_DATA) {
			printf("NO_CHANGE\n");
			slurm_fini();
			return 0;
		}
		fprintf(stderr, "slurm_load_node: %s\n", slurm_strerror(err));
		slurm_fini();
		return 1;
	}

	printf("CHANGED %lld\n", (long long) node_info->last_update);
	slurm_free_node_info_msg(node_info);
	slurm_fini();
	return 0;
}
