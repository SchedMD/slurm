/*****************************************************************************\
 *  conmgr.c - definitions for connection manager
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

#include <errno.h>
#include <limits.h>
#include <signal.h>
#include <stdlib.h>

#include "slurm/slurm_errno.h"

#include "src/common/atomic.h"
#include "src/common/log.h"
#include "src/common/macros.h"
#include "src/common/parse_time.h"
#include "src/common/probes.h"
#include "src/common/read_config.h"
#include "src/common/slurm_time.h"
#include "src/common/threadpool.h"
#include "src/common/xassert.h"
#include "src/common/xmalloc.h"
#include "src/common/xstring.h"

#include "src/conmgr/conmgr.h"
#include "src/conmgr/delayed.h"
#include "src/conmgr/mgr.h"
#include "src/conmgr/polling.h"
#include "src/conmgr/signals.h"

#include "src/interfaces/tls.h"
#include "src/interfaces/url_parser.h"

#define MAX_CONNECTIONS_DEFAULT 150
#define MAX_CONNECTIONS_MIN 10
#define CTIME_STR_LEN 72

conmgr_t mgr = CONMGR_DEFAULT;

static sig_atomic_t enabled_init = 0;
static bool enabled_status = false;

const conmgr_timeouts_t conmgr_timeouts_disabled = {
	.read = TIMESPEC_INFINITE,
	.write = TIMESPEC_INFINITE,
	.connect = TIMESPEC_INFINITE,
	.quiesce = TIMESPEC_INFINITE,
	.write_complete = TIMESPEC_INFINITE,
};

extern const conmgr_timeouts_t *const conmgr_timeouts(void)
{
	return &mgr.timeouts;
}

extern void conmgr_timeouts_init_default(conmgr_timeouts_t *timeouts)
{
	xassert(timeouts);

	if (timespec_is_zero(timeouts->read))
		timeouts->read.tv_sec = slurm_conf.msg_timeout;
	if (timespec_is_zero(timeouts->write))
		timeouts->write.tv_sec = slurm_conf.msg_timeout;
	if (timespec_is_zero(timeouts->connect))
		timeouts->connect.tv_sec = slurm_conf.msg_timeout;
	if (timespec_is_zero(timeouts->write_complete))
		timeouts->write_complete.tv_sec = slurm_conf.msg_timeout;
	if (timespec_is_zero(timeouts->quiesce))
		timeouts->quiesce.tv_sec = (2 * slurm_conf.msg_timeout);
}

static void _atfork_child(void)
{
	/* Do nothing if conmgr was not running or already cleaned up */
	if (!mgr.initialized || !mgr.connections)
		return;

	/*
	 * fork() while conmgr was running which means mgr's state is invalid
	 * and must not be used. Set mgr to same state as if conmgr_init() and
	 * conmgr_fini() was already called while being in an error state.
	 */
	mgr = CONMGR_DEFAULT;
	mgr.initialized = true;
	mgr.shutdown_requested = true;
}

static void _at_exit(void)
{
	/* Skip locking mgr.mutex to avoid a deadlock */
	mgr.shutdown_requested = true;
}

/* Caller must hold mgr.mutex lock */
static void _probe_verbose(probe_log_t *log)
{
	probe_log(log, "config: max_connections:%d delay_write_complete:%s read_timeout:%s write_timeout:%s connect_timeout:%s quiesce_timeout:%s",
	     mgr.conf_max_connections,
	     TIMESPEC_STR(mgr.timeouts.write_complete, false),
	     TIMESPEC_STR(mgr.timeouts.read, false),
	     TIMESPEC_STR(mgr.timeouts.write, false),
	     TIMESPEC_STR(mgr.timeouts.connect, false),
	     TIMESPEC_STR(mgr.timeouts.quiesce, false));

	probe_log(log, "status: initialized:%c shutdown_requested:%c work:%d",
		  BOOL_CHARIFY(mgr.initialized),
		  BOOL_CHARIFY(mgr.shutdown_requested), mgr.work_count);

	probe_log(log, "watch: max_sleep:%s polling:%c inspecting:%c waiting_on_work:%c",
		  TIMESPEC_STR(mgr.watch_max_sleep, true),
		  BOOL_CHARIFY(mgr.poll_active), BOOL_CHARIFY(mgr.inspecting),
		  BOOL_CHARIFY(mgr.waiting_on_work));

	probe_log(log, "quiesce: requested:%c%s%s active:%c",
	     BOOL_CHARIFY(mgr.quiesce.requested),
	     (mgr.quiesce.requested ? "@" : ""),
	     (mgr.quiesce.requested ? TIMESPEC_STR(mgr.quiesce.start, true) :
	      ""), BOOL_CHARIFY(mgr.quiesce.active));
}

static probe_status_t _probe(probe_log_t *log, void *arg)
{
	probe_status_t status = PROBE_RC_UNKNOWN;

	slurm_mutex_lock(&mgr.mutex);

	if (log)
		_probe_verbose(log);

	if (!mgr.initialized)
		status = PROBE_RC_UNKNOWN;
	else if (!mgr.watch_thread)
		status = PROBE_RC_DOWN;
	else if (mgr.shutdown_requested)
		status = PROBE_RC_ONLINE;
	else if (mgr.quiesce.requested)
		status = PROBE_RC_BUSY;
	else
		status = PROBE_RC_READY;

	slurm_mutex_unlock(&mgr.mutex);

	return status;
}

extern void conmgr_init(int max_connections)
{
	int rc = EINVAL;

	(void) url_parser_g_init();

	/* The configured value takes the highest precedence */
	if (mgr.conf_max_connections > 0)
		max_connections = mgr.conf_max_connections;
	else if (max_connections < 1)
		max_connections = MAX_CONNECTIONS_DEFAULT;
	xassert(max_connections > 0);

	slurm_mutex_lock(&mgr.mutex);

	if (mgr.initialized) {
		slurm_mutex_unlock(&mgr.mutex);
		debug5("%s: skipping - already initialized", __func__);
		return;
	}

	enabled_status = true;
	mgr.shutdown_requested = false;

	if ((rc = pthread_atfork(NULL, NULL, _atfork_child)))
		fatal_abort("%s: pthread_atfork() failed: %s",
			    __func__, slurm_strerror(rc));

	add_work(true, NULL,
		 (conmgr_callback_t) {
			 .func = on_signal_alarm,
			 .func_name = XSTRINGIFY(on_signal_alarm),
		 },
		 (conmgr_work_control_t) {
			 .depend_type = CONMGR_WORK_DEP_SIGNAL,
			 .on_signal_number = SIGALRM,
			 .schedule_type = CONMGR_WORK_SCHED_FIFO,
		 },
		 0, __func__);

	conmgr_timeouts_init_default(&mgr.timeouts);

	if (timespec_is_infinite(mgr.timeouts.quiesce))
		warning("%s%s could result in this process hanging during a quiesce due to slow network I/O",
			CONMGR_PARAM_QUIESCE_TIMEOUT,
			TIMESPEC_STR(mgr.timeouts.quiesce, false));

	if (max_connections < MAX_CONNECTIONS_MIN) {
		warning("%s: raising max connections from %d to minimum of %d",
			__func__, max_connections, MAX_CONNECTIONS_MIN);
		max_connections = MAX_CONNECTIONS_MIN;
	}

	mgr.max_connections = max_connections;
	mgr.connections = list_create(NULL);
	mgr.listen_conns = list_create(NULL);
	mgr.complete_conns = list_create(NULL);
	init_delayed_work();
	slurm_mutex_unlock(&mgr.mutex);

	pollctl_init(max_connections);

	slurm_mutex_lock(&mgr.mutex);
	xassert(!mgr.initialized);
	mgr.initialized = true;
	slurm_mutex_unlock(&mgr.mutex);

	/* Hook into atexit() in always clean shutdown if exit() called */
	(void) atexit(_at_exit);

	atomic_log_features();

	probe_register("conmgr", _probe, NULL);
	probe_register("conmgr->connections", probe_connections, NULL);
}

extern void conmgr_fini(void)
{
	slurm_mutex_lock(&mgr.mutex);

	if (!mgr.initialized)
		fatal_abort("%s: shutdown but never initialized", __func__);

	mgr.shutdown_requested = true;

	/* wake up watch to shutdown */
	EVENT_SIGNAL(&mgr.watch_sleep);

	if (mgr.watch_thread) {
		slurm_mutex_unlock(&mgr.mutex);
		wait_for_watch();
		slurm_mutex_lock(&mgr.mutex);
	}

	if (!mgr.connections) {
		log_flag(CONMGR, "%s: skipping clean up", __func__);
		slurm_mutex_unlock(&mgr.mutex);
		return;
	}

	log_flag(CONMGR, "%s: connection manager shutting down", __func__);

	/* stop and cleanup signal manager */
	signal_mgr_fini();

	/* processing may still be running at this point in a thread */
	close_all_connections();

	/* tell all timers about being canceled */
	cancel_delayed_work(false);

	/* Wait for all outstanding work to finish */
	while (mgr.work_count) {
		log_flag(CONMGR, "%s: waiting for %d outstanding work to drain before shutdown",
			 __func__, mgr.work_count);
		EVENT_WAIT(&mgr.watch_sleep, &mgr.mutex);
	}

	/*
	 * At this point, there should be no threads running.
	 * It should be safe to shutdown the mgr.
	 */
	FREE_NULL_LIST(mgr.connections);
	FREE_NULL_LIST(mgr.listen_conns);
	FREE_NULL_LIST(mgr.complete_conns);

	free_delayed_work();

	xassert(!mgr.quiesce.requested);
	xassert(!mgr.quiesce.active);
	xassert(!mgr.quiesce.start.tv_sec);

	/*
	 * Do not destroy the mutex or cond so that this function does not
	 * crash when it tries to lock mgr.mutex if called more than once.
	 */
	/* slurm_mutex_destroy(&mgr.mutex); */

	slurm_mutex_unlock(&mgr.mutex);

	pollctl_fini();

	(void) tls_g_fini();
	url_parser_g_fini();
}

extern int conmgr_run(bool blocking)
{
	bool running = false;

	slurm_mutex_lock(&mgr.mutex);

	if (mgr.shutdown_requested) {
		log_flag(CONMGR, "%s: refusing to run when conmgr is shutdown",
			 __func__);

		slurm_mutex_unlock(&mgr.mutex);
		return ESHUTDOWN;
	}

	signal_mgr_run();

	if (mgr.watch_thread)
		running = true;
	else if (!blocking)
		slurm_thread_create("watch", &mgr.watch_thread, watch, NULL);
	else
		mgr.watch_thread = pthread_self();

	slurm_mutex_unlock(&mgr.mutex);

	pollctl_run();

	if (blocking) {
		if (running)
			wait_for_watch();
		else
			(void) watch(NULL);
	}

	return SLURM_SUCCESS;
}

extern void conmgr_request_shutdown(void)
{
	log_flag(CONMGR, "%s: shutdown requested", __func__);

	slurm_mutex_lock(&mgr.mutex);
	if (mgr.initialized) {
		mgr.shutdown_requested = true;
		EVENT_SIGNAL(&mgr.watch_sleep);
	}
	slurm_mutex_unlock(&mgr.mutex);
}

extern bool conmgr_enabled(void)
{
	if (enabled_init)
		return enabled_status;

	slurm_mutex_lock(&mgr.mutex);
	enabled_status = mgr.initialized;
	slurm_mutex_unlock(&mgr.mutex);

	log_flag(CONMGR, "%s: enabled=%c",
		 __func__, BOOL_CHARIFY(enabled_status));

	enabled_init = true;
	return enabled_status;
}

extern int conmgr_set_params(const char *params)
{
	int rc = EINVAL;
	char *tmp_str = NULL, *tok = NULL, *saveptr = NULL;

	slurm_mutex_lock(&mgr.mutex);
	/*
	 * This should be called before conmgr is initialized so that params
	 * are applied on initialization.
	 */
	xassert(!mgr.initialized);

	tmp_str = xstrdup(params);
	tok = strtok_r(tmp_str, ",", &saveptr);
	while (tok) {
		if (!xstrncasecmp(tok, CONMGR_PARAM_MAX_CONN,
				  strlen(CONMGR_PARAM_MAX_CONN))) {
			const unsigned long count =
				slurm_atoul(tok + strlen(CONMGR_PARAM_MAX_CONN));

			if (count < 1) {
				error("%s: Ignoring invalid %s: max connections must be >= 1; using default",
				      __func__, tok);
			} else {
				mgr.conf_max_connections = count;

				log_flag(CONMGR, "%s: %s activated with %lu max connections",
					 __func__, tok, count);
			}
		} else if (
			!xstrncasecmp(tok, CONMGR_PARAM_QUIESCE_TIMEOUT,
				      strlen(CONMGR_PARAM_QUIESCE_TIMEOUT))) {
			const char *value =
				(tok + strlen(CONMGR_PARAM_QUIESCE_TIMEOUT));

			if ((rc = parse_timespec(value, false,
						 &mgr.timeouts.quiesce)))
				error("%s: Ignoring invalid timeout %s: %s; using default",
				      __func__, tok, slurm_strerror(rc));
			else
				log_flag(CONMGR, "%s: %s activated with %s",
					 __func__, tok,
					 TIMESPEC_STR(mgr.timeouts.quiesce,
						      false));
		} else if (!xstrcasecmp(tok, CONMGR_PARAM_POLL_ONLY)) {
			log_flag(CONMGR, "%s: %s activated", __func__, tok);
			pollctl_set_mode(POLL_MODE_POLL);
		} else if (
			!xstrncasecmp(tok, CONMGR_PARAM_WAIT_WRITE_DELAY,
				      strlen(CONMGR_PARAM_WAIT_WRITE_DELAY))) {
			const char *value =
				(tok + strlen(CONMGR_PARAM_WAIT_WRITE_DELAY));

			if ((rc = parse_timespec(value, false,
						 &mgr.timeouts.write_complete)))
				error("%s: Ignoring invalid timeout %s: %s; using default",
				      __func__, tok, slurm_strerror(rc));
			else
				log_flag(CONMGR, "%s: %s activated with %s",
					 __func__, tok,
					 TIMESPEC_STR(mgr.timeouts.write_complete,
						      false));
		} else if (!xstrncasecmp(tok, CONMGR_PARAM_READ_TIMEOUT,
					 strlen(CONMGR_PARAM_READ_TIMEOUT))) {
			const char *value =
				(tok + strlen(CONMGR_PARAM_READ_TIMEOUT));

			if ((rc = parse_timespec(value, false,
						 &mgr.timeouts.read)))
				error("%s: Ignoring invalid timeout %s: %s; using default",
				      __func__, tok, slurm_strerror(rc));
			else
				log_flag(CONMGR, "%s: %s activated with %s",
					 __func__, tok,
					 TIMESPEC_STR(mgr.timeouts.read, false));
		} else if (!xstrncasecmp(tok, CONMGR_PARAM_WRITE_TIMEOUT,
					 strlen(CONMGR_PARAM_WRITE_TIMEOUT))) {
			const char *value =
				(tok + strlen(CONMGR_PARAM_WRITE_TIMEOUT));

			if ((rc = parse_timespec(value, false,
						 &mgr.timeouts.write)))
				error("%s: Ignoring invalid timeout %s: %s; using default",
				      __func__, tok, slurm_strerror(rc));
			else
				log_flag(CONMGR, "%s: %s activated with %s",
					 __func__, tok,
					 TIMESPEC_STR(mgr.timeouts.write, false));
		} else if (
			!xstrncasecmp(tok, CONMGR_PARAM_CONNECT_TIMEOUT,
				      strlen(CONMGR_PARAM_CONNECT_TIMEOUT))) {
			const char *value =
				(tok + strlen(CONMGR_PARAM_CONNECT_TIMEOUT));

			if ((rc = parse_timespec(value, false,
						 &mgr.timeouts.connect)))
				error("%s: Ignoring invalid timeout %s: %s; using default",
				      __func__, tok, slurm_strerror(rc));
			else
				log_flag(CONMGR, "%s: %s activated with %s",
					 __func__, tok,
					 TIMESPEC_STR(mgr.timeouts.connect,
						      false));
		} else {
			log_flag(CONMGR, "%s: Ignoring parameter %s",
				 __func__, tok);
		}

		tok = strtok_r(NULL, ",", &saveptr);
	}

	slurm_mutex_unlock(&mgr.mutex);
	xfree(tmp_str);
	return SLURM_SUCCESS;
}

extern void conmgr_quiesce(const char *caller)
{
	slurm_mutex_lock(&mgr.mutex);

	log_flag(CONMGR, "%s->%s: quiesce requested", caller, __func__);

	/* wait until other request has completed */
	while (mgr.quiesce.requested)
		EVENT_WAIT(&mgr.quiesce.on_stop_quiesced, &mgr.mutex);

	xassert(!mgr.quiesce.active);
	mgr.quiesce.requested = true;
	xassert(!mgr.quiesce.start.tv_sec);
	mgr.quiesce.start = timespec_now();

	while (!mgr.quiesce.active) {
		EVENT_SIGNAL(&mgr.watch_sleep);
		EVENT_WAIT(&mgr.quiesce.on_start_quiesced, &mgr.mutex);
	}

	slurm_mutex_unlock(&mgr.mutex);

	/* poller locks mgr.mutex before it returns */
	pollctl_quiesce();
}

static int _foreach_clear_on_quiesce_complete(void *x, void *arg)
{
	conmgr_fd_t *con = x;

	xassert(con->magic == MAGIC_CON_MGR_FD);

	/* Connection quiesced individually stays quiesced until unquiesced */
	if (!con_flag(con, FLAG_QUIESCE)) {
		/* Quiesce only became active once it stopped waiting on con */
		xassert(!con_flag(con, FLAG_WAIT_ON_QUIESCE));
		con_unset_flag(con, FLAG_ON_QUIESCE_COMPLETE);
	}

	return 1;
}

extern void conmgr_unquiesce(const char *caller)
{
	/* Another conmgr_quiesce() may start once mgr.quiesce is cleared */
	pollctl_unquiesce();

	slurm_mutex_lock(&mgr.mutex);

	xassert(mgr.quiesce.requested);
	xassert(mgr.quiesce.active);
	xassert(mgr.quiesce.start.tv_sec);

	mgr.quiesce.requested = false;
	mgr.quiesce.active = false;
	mgr.quiesce.start.tv_sec = 0;

	/* Next conmgr_quiesce() must call on_quiesce() again */
	(void) list_for_each(mgr.connections,
			     _foreach_clear_on_quiesce_complete, NULL);
	(void) list_for_each(mgr.listen_conns,
			     _foreach_clear_on_quiesce_complete, NULL);

	EVENT_BROADCAST(&mgr.quiesce.on_stop_quiesced);

	/*
	 * If watch() never gets to an active quiesce then watch() may not be
	 * waiting on on_stop_quiesced event before conmgr_unquiesce() is
	 * called. Then watch() could still be waiting for a watch_sleep event
	 * and not a on_stop_quiesced event which could result it in never
	 * waking up.
	 */
	EVENT_SIGNAL(&mgr.watch_sleep);

	slurm_mutex_unlock(&mgr.mutex);
}

extern bool conmgr_is_quiesced(void)
{
	bool quiesced;

	slurm_mutex_lock(&mgr.mutex);
	quiesced = mgr.quiesce.requested;
	slurm_mutex_unlock(&mgr.mutex);

	return quiesced;
}

extern bool conmgr_is_shutdown(void)
{
	bool shutdown_requested;

	slurm_mutex_lock(&mgr.mutex);
	/*
	 * mgr.shutdown_requested defaults to true (CONMGR_DEFAULT) and is only
	 * cleared by conmgr_init(), so gate on mgr.initialized to report a real
	 * request rather than the pre-init default (conmgr_request_shutdown()
	 * likewise only takes effect once initialized).
	 */
	shutdown_requested = (mgr.initialized && mgr.shutdown_requested);
	slurm_mutex_unlock(&mgr.mutex);

	return shutdown_requested;
}
