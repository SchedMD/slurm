/*****************************************************************************\
 *  probes.c - Daemon liveness and readiness probes
 *****************************************************************************
 *  Copyright (C) SchedMD LLC.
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

#include <stdarg.h>
#include <stddef.h>
#include <string.h>

/*
 * mallinfo2() was added in glibc 2.33. Gate on the libc headers so the probe
 * is never compiled against any other libc. <string.h> must be included first
 * as it pulls in <features.h> which defines __GLIBC__ under glibc.
 */
#if defined(__GLIBC__) && !defined(__UCLIBC__) && defined(__GLIBC_PREREQ)
#if __GLIBC_PREREQ(2, 33)
#define PROBE_MALLINFO2
#endif
#endif

#ifdef PROBE_MALLINFO2
#include <dlfcn.h>
#include <malloc.h>
#endif

#include "slurm/slurm_errno.h"

#include "src/common/list.h"
#include "src/common/log.h"
#include "src/common/pack.h"
#include "src/common/probes.h"
#include "src/common/xassert.h"
#include "src/common/xmalloc.h"
#include "src/common/xstring.h"

#define PROBE_MAGIC 0x3afabfaf

typedef struct {
	int magic; /* PROBE_MAGIC */
	char *name;
	probe_query_t query;
	void *arg;
} probe_t;

#define PROBE_RUN_MAGIC 0xaaa3bfa9

typedef struct {
	int magic; /* PROBE_RUN_MAGIC */
	const char *caller;
	const char *name;
	buf_t *output;
	probe_status_t status; /* Lowest status encountered */
	const bool verbose;
} probe_run_t;

#define PROBE_LOG_MAGIC 0xfff3bfa9

typedef struct probe_log_s {
	int magic; /* PROBE_LOG_MAGIC */
	const probe_t *probe;
	probe_run_t *run;
} probe_log_t;

/* list_t* of probe_t* */
static list_t *probes = NULL;

#ifdef PROBE_MALLINFO2
/*
 * Resolved at runtime instead of called directly. A binary built against
 * glibc may run on another libc (e.g. musl through a compatibility layer, or
 * one loaded with LD_PRELOAD) which provides the common glibc symbols but not
 * mallinfo2(). A direct reference would then fail to resolve at startup.
 */
static struct mallinfo2 (*mallinfo2_f)(void) = NULL;
#endif

static void _free_probe(void *ptr)
{
	probe_t *probe = ptr;

	xassert(probe->magic == PROBE_MAGIC);
	probe->magic = ~PROBE_MAGIC;
	xfree(probe->name);
	xfree(probe);
}

#ifdef PROBE_MALLINFO2
static probe_status_t _probe_mallinfo2(probe_log_t *log, void *arg)
{
	struct mallinfo2 mi = { 0 };

	/* Only verbose: mallinfo2() must lock and walk every malloc arena */
	if (!log)
		return PROBE_RC_READY;

	mi = mallinfo2_f();

	probe_log(log, "mallinfo2: arena:%zu ordblks:%zu smblks:%zu hblks:%zu hblkhd:%zu usmblks:%zu fsmblks:%zu uordblks:%zu fordblks:%zu keepcost:%zu",
		  mi.arena, mi.ordblks, mi.smblks, mi.hblks, mi.hblkhd,
		  mi.usmblks, mi.fsmblks, mi.uordblks, mi.fordblks,
		  mi.keepcost);

	return PROBE_RC_READY;
}

/*
 * Only register the probe when mallinfo2() can be resolved at runtime, as the
 * running libc may not be the glibc compiled against.
 */
static void _register_mallinfo2(void)
{
	void *self = dlopen(NULL, RTLD_LAZY);

	if (self) {
		mallinfo2_f = dlsym(self, "mallinfo2");
		dlclose(self);
	}

	debug2("%s: mallinfo2 %sfound", __func__, (mallinfo2_f ? "" : "not "));

	if (mallinfo2_f)
		probe_register("mallinfo2", _probe_mallinfo2, NULL);
}
#endif /* PROBE_MALLINFO2 */

extern void probe_init(void)
{
	xassert(!probes);

	probes = list_create(_free_probe);

#ifdef PROBE_MALLINFO2
	_register_mallinfo2();
#endif
}

extern void probe_fini(void)
{
	FREE_NULL_LIST(probes);
}

extern void probe_register(const char *name, probe_query_t query, void *arg)
{
	probe_t *probe = NULL;

	if (!probes)
		return;

	probe = xmalloc(sizeof(*probe));
	*probe = (probe_t) {
		.magic = PROBE_MAGIC,
		.name = xstrdup(name),
		.query = query,
		.arg = arg,
	};

	xassert(name && name[0]);
	xassert(query);

	list_append(probes, probe);
}

static int _run(void *x, void *arg)
{
	probe_t *probe = x;
	probe_run_t *run = arg;
	probe_status_t status = PROBE_RC_INVALID;

	xassert(probe->magic == PROBE_MAGIC);
	xassert(run->magic == PROBE_RUN_MAGIC);

	if (run->verbose) {
		probe_log_t log = {
			.magic = PROBE_LOG_MAGIC,
			.probe = probe,
			.run = run,
		};

		status = probe->query(&log, probe->arg);
	} else {
		status = probe->query(NULL, probe->arg);
	}

	xassert(status > PROBE_RC_INVALID);
	xassert(status < PROBE_RC_INVALID_MAX);

	if (status < run->status)
		run->status = status;

	return SLURM_SUCCESS;
}

extern probe_status_t probe_run(bool verbose, const char *name, buf_t *output,
				const char *caller)
{
	probe_run_t run = {
		.magic = PROBE_RUN_MAGIC,
		.name = name,
		.output = output,
		.verbose = verbose,
		.status = PROBE_RC_INVALID_MAX,
		.caller = caller,
	};

	(void) list_for_each_ro(probes, _run, &run);

	xassert(run.status > PROBE_RC_INVALID);
	xassert(run.status <= PROBE_RC_INVALID_MAX);

	if ((run.status <= PROBE_RC_INVALID) ||
	    (run.status > PROBE_RC_INVALID_MAX))
		return PROBE_RC_UNKNOWN;

	return run.status;
}

extern void probe_logger(probe_log_t *log, const char *caller, const char *fmt,
			 ...)
{
	va_list ap;
	char *str = NULL;
	const probe_t *probe = log->probe;
	probe_run_t *run = log->run;
	buf_t *output = run->output;
	int bytes = -1;

	xassert(log->magic == PROBE_LOG_MAGIC);

	if (!run->verbose)
		return;

	xassert(fmt && fmt[0]);

	va_start(ap, fmt);
	str = vxstrfmt(fmt, ap);
	va_end(ap);

	if (!(bytes = strlen(str))) {
		/* do nothing when nothing is getting logged */
	} else if (output && !try_grow_buf_remaining(output, (bytes + 2))) {
		uint8_t *dst = (((void *) get_buf_data(output)) +
				get_buf_offset(output));

		xassert(output->magic == BUF_MAGIC);

		memcpy(dst, str, bytes);
		dst[bytes] = '\n';
		dst[bytes + 1] = '\0';

		set_buf_offset(output, (get_buf_offset(output) + bytes + 1));
	} else {
		info("%s->%s->%s: [%s] %s",
		     run->caller, caller, __func__, probe->name, str);
	}

	xfree(str);
}
