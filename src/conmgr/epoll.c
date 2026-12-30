/*****************************************************************************\
 *  epoll.c - Definitions for epoll_*() handlers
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

#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdlib.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>

#include "slurm/slurm.h"
#include "slurm/slurm_errno.h"

#include "src/common/events.h"
#include "src/common/fd.h"
#include "src/common/list.h"
#include "src/common/log.h"
#include "src/common/macros.h"
#include "src/common/probes.h"
#include "src/common/read_config.h"
#include "src/common/slurm_time.h"
#include "src/common/workerpool.h"
#include "src/common/xassert.h"
#include "src/common/xmalloc.h"
#include "src/common/xstring.h"

#include "src/conmgr/mgr.h"
#include "src/conmgr/polling.h"

/*
 * Size event count for 1 input and 1 output per connection and
 * interrupt eventfd. Allocated once to avoid calling
 * xrecalloc() every time epoll_wait() is called.
 */
#define MAX_POLL_EVENTS(max_connections) ((max_connections * 2) + 1)

/* Flags to be used for each type of fd */
#define T(type, events) { type, XSTRINGIFY(type), events, XSTRINGIFY(events) }
static const struct {
	pollctl_fd_type_t type;
	const char *type_string;
	uint32_t events;
	const char *events_string;
} fd_types[] = {
	T(PCTL_TYPE_INVALID, 0),
	T(PCTL_TYPE_UNSUPPORTED, 0),
	T(PCTL_TYPE_NONE, 0),
	T(PCTL_TYPE_CONNECTED, (EPOLLHUP | EPOLLERR | EPOLLET)),
	T(PCTL_TYPE_READ_ONLY, (EPOLLIN | EPOLLRDHUP | EPOLLHUP | EPOLLERR |
				EPOLLET)),
	T(PCTL_TYPE_READ_WRITE,
	  (EPOLLIN | EPOLLOUT | EPOLLRDHUP | EPOLLHUP | EPOLLERR | EPOLLET)),
	T(PCTL_TYPE_WRITE_ONLY, (EPOLLOUT | EPOLLHUP | EPOLLERR | EPOLLET)),
	T(PCTL_TYPE_LISTEN, (EPOLLIN | EPOLLHUP | EPOLLERR | EPOLLET)),
	T(PCTL_TYPE_INVALID_MAX, 0),
};
#undef T

#define T(event, flag) { event, XSTRINGIFY(event), flag }
static const struct {
	uint32_t event;
	const char *event_string;
	poll_flags_t flag;
} epoll_events[] = {
	T(EPOLLIN, POLL_FLAG_IN),          T(EPOLLOUT, POLL_FLAG_OUT),
	T(EPOLLPRI, POLL_FLAG_NONE),       T(EPOLLERR, POLL_FLAG_ERR),
	T(EPOLLHUP, POLL_FLAG_HUP),        T(EPOLLRDHUP, POLL_FLAG_RD_HUP),
	T(EPOLLET, POLL_FLAG_NONE),        T(EPOLLONESHOT, POLL_FLAG_NONE),
	T(EPOLLWAKEUP, POLL_FLAG_NONE),
#ifdef EPOLLEXCLUSIVE
	T(EPOLLEXCLUSIVE, POLL_FLAG_NONE),
#endif
};
#undef T

#define MAGIC_EPOLL_FILE 0x6e5a1c3f

typedef struct {
	int magic; /* MAGIC_EPOLL_FILE */
	/* registered file descriptor or -1 once unlinked */
	int fd;
	/* reference to connection that owns fd (or NULL) */
	conmgr_fd_ref_t *ref;
	pollctl_fd_type_t type;
} epoll_file_t;

typedef struct {
	conmgr_fd_t *con;
	int fd;
} find_file_t;

#define PCTL_INITIALIZER \
	{ \
		.mutex = PTHREAD_MUTEX_INITIALIZER, \
		.poll_return = EVENT_INITIALIZER("POLL_RETURN"), \
		.epoll = -1, \
		.interrupt = -1, \
	}

static struct pctl_s {
	/* Lock order: mgr.mutex before pctl.mutex */
	pthread_mutex_t mutex;

	/* Is currently initialized */
	bool initialized;
	bool shutdown_requested;
	/* True while poller must not run */
	bool quiesced;

	/* event to wait on poller to return */
	event_signal_t poll_return;

	/* True while poller is running */
	bool polling;
	/* True while poller is in epoll_wait() */
	bool waiting;
	/* file descriptor for epoll */
	int epoll;
	int max_connections;
	/* eventfd() used to break out of epoll() */
	int interrupt;

	/* list of epoll_file_t currently registered with epoll */
	list_t *files;
	/*
	 * list of unlinked epoll_file_t that epoll_wait() may have returned.
	 * Only the poller frees them.
	 */
	list_t *released;
} pctl = PCTL_INITIALIZER;

static int _unlink_fd(conmgr_fd_t *con, int fd, const char *con_name,
		      const char *caller);

static const char *_type_to_string(pollctl_fd_type_t type)
{
	for (int i = 0; i < ARRAY_SIZE(fd_types); i++)
		if (fd_types[i].type == type)
			return fd_types[i].type_string;

	fatal_abort("should never execute");
}

static poll_flags_t _epoll_events_to_flags(uint32_t events)
{
	poll_flags_t flags = POLL_FLAG_NONE;

	if (!events)
		return flags;

	for (int i = 0; i < ARRAY_SIZE(epoll_events); i++) {
		if ((epoll_events[i].event & events) == epoll_events[i].event)
			flags |= epoll_events[i].flag;
	}

	return flags;
}

static char *_epoll_events_to_string(uint32_t events)
{
	char *str = NULL, *at = NULL;
	uint32_t matched = 0;

	if (!events)
		return xstrdup_printf("0");

	for (int i = 0; i < ARRAY_SIZE(epoll_events); i++) {
		if ((epoll_events[i].event & events) == epoll_events[i].event) {
			xstrfmtcatat(str, &at, "%s%s", (str ? "|" : ""),
				     epoll_events[i].event_string);
			matched |= epoll_events[i].event;
		}
	}

	if (events ^ matched)
		xstrfmtcatat(str, &at, "%s0x%08"PRIx32, (str ? "|" : ""),
			     (events ^ matched));

	return str;
}

static uint32_t _fd_type_to_events(pollctl_fd_type_t type)
{
	for (int i = 0; i < ARRAY_SIZE(fd_types); i++)
		if (fd_types[i].type == type)
			return fd_types[i].events;

	fatal_abort("should never happen");
}

static const char *_fd_type_to_type_string(pollctl_fd_type_t type)
{
	for (int i = 0; i < ARRAY_SIZE(fd_types); i++)
		if (fd_types[i].type == type)
			return fd_types[i].type_string;

	fatal_abort("should never happen");
}

static const char *_fd_type_to_events_string(pollctl_fd_type_t type)
{
	for (int i = 0; i < ARRAY_SIZE(fd_types); i++)
		if (fd_types[i].type == type)
			return fd_types[i].events_string;

	fatal_abort("should never happen");
}

static void _check_pctl_magic(void)
{
	xassert(pctl.initialized);
	xassert(pctl.epoll >= 0);
	xassert(pctl.interrupt >= 0);
	xassert(pctl.epoll != pctl.interrupt);
}

static void _atfork_child(void)
{
	/*
	 * Force pctl to return to default state before it was initialized at
	 * forking as all of the prior state is completely unusable.
	 */
	pctl = (struct pctl_s) PCTL_INITIALIZER;
}

static void _destroy_file(void *x)
{
	epoll_file_t *file = x;

	if (!file)
		return;

	xassert(file->magic == MAGIC_EPOLL_FILE);
	xassert(!file->ref);

	file->magic = ~MAGIC_EPOLL_FILE;
	xfree(file);
}

/* Match connection too as another connection may reuse a closed fd */
static int _find_file(void *x, void *key)
{
	epoll_file_t *file = x;
	find_file_t *find = key;

	xassert(file->magic == MAGIC_EPOLL_FILE);

	if (fd_get_ref(file->ref) != find->con)
		return false;

	return (file->fd == find->fd);
}

/* Caller must hold mgr.mutex */
static int _free_file_ref(void *x, void *arg)
{
	epoll_file_t *file = x;

	xassert(file->magic == MAGIC_EPOLL_FILE);

	if (file->ref)
		fd_free_ref(&file->ref);

	return SLURM_SUCCESS;
}

/*
 * Handle a single event from epoll_wait()
 * RET true if event was the interrupt eventfd
 * NOTE: Caller must hold mgr.mutex and pctl.mutex
 */
static bool _handle_event(const struct epoll_event *event)
{
	bool interrupted = false;
	char *events_str = NULL;
	const poll_flags_t flags = _epoll_events_to_flags(event->events);
	epoll_file_t *file = event->data.ptr;
	conmgr_fd_t *con = NULL;

	if (slurm_conf.debug_flags & DEBUG_FLAG_CONMGR)
		events_str = _epoll_events_to_string(event->events);

	xassert(!file || (file->magic == MAGIC_EPOLL_FILE));

	if (!file) {
		log_flag(CONMGR, "%s: [EPOLL] interrupted by (%s)", __func__,
			 events_str);
		interrupted = true;
	} else if (file->fd == -1) {
		log_flag(CONMGR, "%s: [EPOLL] dropping events (%s) of unlinked fd",
			 __func__, events_str);
	} else if (!(con = fd_get_ref(file->ref))) {
		log_flag(CONMGR, "%s: [EPOLL->fd:%d] dropping events (%s) without connection",
			 __func__, file->fd, events_str);
	} else {
		xassert(con->magic == MAGIC_CON_MGR_FD);

		if ((con->input_fd == file->fd) &&
		    (con->output_fd == file->fd)) {
			log_flag(CONMGR, "%s: [EPOLL->%s] input_fd and output_fd:%d events (%s)",
				 __func__, con->name, file->fd, events_str);
			con->polled_input |= (flags & ~POLL_FLAG_OUT);
			con->polled_output |= (flags & POLL_FLAG_OUT);
		} else if (con->input_fd == file->fd) {
			log_flag(CONMGR, "%s: [EPOLL->%s] input_fd:%d events (%s)",
				 __func__, con->name, file->fd, events_str);
			con->polled_input |= flags;
		} else if (con->output_fd == file->fd) {
			log_flag(CONMGR, "%s: [EPOLL->%s] output_fd:%d events (%s)",
				 __func__, con->name, file->fd, events_str);
			con->polled_output |= flags;
		}

		EVENT_SIGNAL(&mgr.watch_sleep);
	}

	xfree(events_str);

	return interrupted;
}

static void _poll(int epoll, int events_count, struct epoll_event *events)
{
	int nfds = 0, interrupt = -1;
	const timespec_t ts = timespec_now();

	xassert(events_count > 0);
	xassert(events);
	xassert(epoll >= 0);

	log_flag(CONMGR, "%s: [EPOLL] BEGIN: epoll_wait()", __func__);

	if ((nfds = epoll_wait(epoll, events, events_count, -1)) < 0) {
		if (errno != EINTR)
			fatal("epoll_wait() failed: %m");

		log_flag(CONMGR, "%s: [EPOLL] END: epoll_wait() interrupted after %s",
			 __func__, TIMESPEC_ELAPSED_STR(ts));
		return;
	}

	xassert(nfds <= events_count);
	if (!nfds)
		return;

	slurm_mutex_lock(&mgr.mutex);
	slurm_mutex_lock(&pctl.mutex);

	for (int i = 0; i < nfds; i++) {
		if (_handle_event(&events[i]))
			interrupt = pctl.interrupt;
	}

	slurm_mutex_unlock(&pctl.mutex);
	slurm_mutex_unlock(&mgr.mutex);

	if (interrupt >= 0) {
		uint64_t val;

		/* eventfd is only closed after the poller has returned */
		while (read(interrupt, &val, sizeof(val)) < 0) {
			if ((errno != EAGAIN) && (errno != EWOULDBLOCK) &&
			    (errno != EINTR))
				fatal("read() on eventfd:%d failed: %m",
				      interrupt);
		}
	}

	log_flag(CONMGR, "%s: [EPOLL] END: epoll_wait() with events for %d file descriptors after %s",
		 __func__, nfds, TIMESPEC_ELAPSED_STR(ts));
}

static void _poller(const bool shutdown, void *arg)
{
	int events_count = 0, epoll = -1;
	struct epoll_event *events = NULL;

	log_flag(CONMGR, "%s: poller starting", __func__);

	events_count = MAX_POLL_EVENTS(pctl.max_connections);
	events = xcalloc(events_count, sizeof(*events));

	slurm_mutex_lock(&pctl.mutex);

	_check_pctl_magic();
	xassert(pctl.polling);

	epoll = pctl.epoll;

	while (!shutdown) {
		pctl.waiting = true;
		slurm_mutex_unlock(&pctl.mutex);
		_poll(epoll, events_count, events);
		slurm_mutex_lock(&pctl.mutex);
		pctl.waiting = false;

		_check_pctl_magic();
		xassert(pctl.polling);
		xassert(pctl.epoll == epoll);

		/* No event can still point to a released file */
		list_flush(pctl.released);

		if (pctl.shutdown_requested || pctl.quiesced)
			break;
	}

	xassert(epoll == pctl.epoll);
	xassert(pctl.polling);
	pctl.polling = false;

	EVENT_BROADCAST(&pctl.poll_return);
	slurm_mutex_unlock(&pctl.mutex);

	xfree(events);

	log_flag(CONMGR, "%s: poller shutdown", __func__);
}

static void _init(const int max_connections)
{
	int rc = EINVAL;

	xassert(max_connections > 1);
	xassert(max_connections < NO_VAL);

	slurm_mutex_lock(&pctl.mutex);

	if (pctl.initialized) {
		log_flag(CONMGR, "%s: Skipping. Already initialized", __func__);
		slurm_mutex_unlock(&pctl.mutex);
		return;
	}

	if ((rc = pthread_atfork(NULL, NULL, _atfork_child)))
		fatal_abort("%s: pthread_atfork() failed: %s",
			    __func__, slurm_strerror(rc));

	if ((pctl.epoll = epoll_create1(EPOLL_CLOEXEC)) < 0)
		fatal_abort("%s: epoll_create1(FD_CLOEXEC) failed which should never happen: %m",
			    __func__);

	if ((pctl.interrupt = eventfd(0, (EFD_NONBLOCK | EFD_CLOEXEC))) < 0) {
		fatal("eventfd() failed: %m");
	} else {
		struct epoll_event ev = {
			.events = EPOLLIN,
		};

		if (epoll_ctl(pctl.epoll, EPOLL_CTL_ADD, pctl.interrupt, &ev))
			fatal("epoll_ctl() failed: %m");
	}

	pctl.max_connections = max_connections;
	xassert(!pctl.files);
	xassert(!pctl.released);
	pctl.files = list_create(_destroy_file);
	pctl.released = list_create(_destroy_file);
	xassert(!pctl.shutdown_requested);
	pctl.initialized = true;

	_check_pctl_magic();

	slurm_mutex_unlock(&pctl.mutex);
}

/* conmgr_run() may be called more than once */
static void _run(void)
{
	slurm_mutex_lock(&pctl.mutex);

	if (!pctl.initialized || pctl.shutdown_requested || pctl.quiesced ||
	    pctl.polling) {
		slurm_mutex_unlock(&pctl.mutex);
		return;
	}

	pctl.polling = true;

	slurm_mutex_unlock(&pctl.mutex);

	workerpool_enqueue_idle(_poller, NULL);
}

/* Caller must hold pctl.mutex */
static void _send_interrupt(void)
{
	uint64_t one = 1;

	_check_pctl_magic();

	while (write(pctl.interrupt, &one, sizeof(one)) <= 0)
		if ((errno != EAGAIN) && (errno != EWOULDBLOCK) &&
		    (errno != EINTR))
			fatal("write() on eventfd:%d failed: %m",
			      pctl.interrupt);
}

static void _quiesce(void)
{
	slurm_mutex_lock(&pctl.mutex);

	pctl.quiesced = true;

	if (pctl.polling)
		_send_interrupt();

	while (pctl.polling)
		EVENT_WAIT(&pctl.poll_return, &pctl.mutex);

	slurm_mutex_unlock(&pctl.mutex);
}

static void _unquiesce(void)
{
	slurm_mutex_lock(&pctl.mutex);
	pctl.quiesced = false;
	slurm_mutex_unlock(&pctl.mutex);

	_run();
}

static void _fini(void)
{
	list_t *files = NULL, *released = NULL;

	slurm_mutex_lock(&pctl.mutex);

	if (!pctl.initialized) {
		slurm_mutex_unlock(&pctl.mutex);
		return;
	}

	_send_interrupt();

	pctl.shutdown_requested = true;

	while (pctl.polling)
		EVENT_WAIT(&pctl.poll_return, &pctl.mutex);

	fd_close(&pctl.interrupt);
	fd_close(&pctl.epoll);
	pctl.initialized = false;
	pctl.shutdown_requested = false;

	files = pctl.files;
	released = pctl.released;
	pctl.files = NULL;
	pctl.released = NULL;

	slurm_mutex_unlock(&pctl.mutex);

	slurm_mutex_lock(&mgr.mutex);
	list_for_each(files, _free_file_ref, NULL);
	slurm_mutex_unlock(&mgr.mutex);

	FREE_NULL_LIST(files);
	FREE_NULL_LIST(released);
}

/*
 * caller must hold pctl.mutex lock
 * On success, file is owned by pctl.files. On failure, caller must release
 * file.
 */
static int _link_fd(epoll_file_t *file, pollctl_fd_type_t type,
		    const char *con_name, const char *caller)
{
	struct epoll_event ev = {
		.events = (_fd_type_to_events(type) | EPOLLET),
		.data.ptr = file,
	};

	xassert(file->magic == MAGIC_EPOLL_FILE);

	if (epoll_ctl(pctl.epoll, EPOLL_CTL_ADD, file->fd, &ev)) {
		int rc = errno;

		log_flag(CONMGR, "%s->%s: [EPOLL:%s] epoll_ctl(EPOLL_CTL_ADD, %d, %s) failed: %s",
			 caller, __func__, con_name, file->fd,
			 _fd_type_to_events_string(type), slurm_strerror(rc));

		return rc;
	} else if (slurm_conf.debug_flags & DEBUG_FLAG_CONMGR)
		log_flag(CONMGR, "%s->%s: [EPOLL:%s] registered fd[%s]:%d for %s events",
			 caller, __func__, con_name,
			 _fd_type_to_type_string(type), file->fd,
			 _fd_type_to_events_string(type));

	/* Linking the same connection and fd twice leaks the older file */
	xassert(!list_find_first_ro(pctl.files, _find_file,
				    &(find_file_t) {
					    .con = fd_get_ref(file->ref),
					    .fd = file->fd,
				    }));

	list_append(pctl.files, file);

	return SLURM_SUCCESS;
}

static int _lock_link_fd(conmgr_fd_t *con, int fd, pollctl_fd_type_t type,
			 const char *con_name, const char *caller)
{
	int rc = EINVAL;
	epoll_file_t *file = xmalloc(sizeof(*file));

	*file = (epoll_file_t) {
		.magic = MAGIC_EPOLL_FILE,
		.fd = fd,
		.type = type,
	};

	if (con)
		fd_new_ref(con, &file->ref);

	slurm_mutex_lock(&pctl.mutex);
	_check_pctl_magic();
	rc = _link_fd(file, type, con_name, caller);
	slurm_mutex_unlock(&pctl.mutex);

	if (rc) {
		if (file->ref)
			fd_free_ref(&file->ref);
		xfree(file);
	}

	return rc;
}

static int _relink_fd(conmgr_fd_t *con, int fd, pollctl_fd_type_t type,
		      const char *con_name, const char *caller)
{
	epoll_file_t *file = NULL;
	find_file_t find = { .con = con, .fd = fd };
	struct epoll_event ev = {
		.events = (_fd_type_to_events(type) | EPOLLET),
	};
	int rc = SLURM_SUCCESS;

	slurm_mutex_lock(&pctl.mutex);
	_check_pctl_magic();

	if (!(file = list_find_first(pctl.files, _find_file, &find))) {
		rc = ENOENT;
		log_flag(CONMGR, "%s->%s: [EPOLL:%s] fd:%d is not linked",
			 caller, __func__, con_name, fd);
		slurm_mutex_unlock(&pctl.mutex);
		return rc;
	}

	ev.data.ptr = file;
	file->type = type;

	if (epoll_ctl(pctl.epoll, EPOLL_CTL_MOD, fd, &ev)) {
		rc = errno;
		log_flag(CONMGR, "%s->%s: [EPOLL:%s] epoll_ctl(EPOLL_CTL_MOD, %d, %s) failed: %m",
			 caller, __func__, con_name, fd,
			 _fd_type_to_events_string(type));

		(void) _unlink_fd(con, fd, con_name, caller);
	} else if (slurm_conf.debug_flags & DEBUG_FLAG_CONMGR)
		log_flag(CONMGR, "%s->%s: [EPOLL:%s] Modified fd[%s]:%d for %s events",
			 caller, __func__, con_name,
			 _fd_type_to_type_string(type), fd,
			 _fd_type_to_events_string(type));

	slurm_mutex_unlock(&pctl.mutex);

	return rc;
}

/* caller must hold pctl.mutex */
static int _unlink_fd(conmgr_fd_t *con, int fd, const char *con_name,
		      const char *caller)
{
	int rc = SLURM_SUCCESS;
	epoll_file_t *file = NULL;
	find_file_t find = { .con = con, .fd = fd };

	_check_pctl_magic();

	if (epoll_ctl(pctl.epoll, EPOLL_CTL_DEL, fd, NULL)) {
		rc = errno;
		log_flag(CONMGR, "%s->%s: [EPOLL:%s] epoll_ctl(EPOLL_CTL_DEL, %d) failed: %m",
			    caller, __func__, con_name, fd);
	} else if (slurm_conf.debug_flags & DEBUG_FLAG_CONMGR)
		log_flag(CONMGR, "%s->%s: [EPOLL:%s] deregistered fd:%d events",
			 caller, __func__, con_name, fd);

	/* Reference is no longer needed even if epoll_ctl() failed */
	if ((file = list_remove_first(pctl.files, _find_file, &find))) {
		xassert(file->magic == MAGIC_EPOLL_FILE);

		_free_file_ref(file, NULL);
		file->fd = -1;
		list_append((rc ? pctl.files : pctl.released), file);
	}

	return rc;
}

static int _lock_unlink_fd(conmgr_fd_t *con, int fd, const char *con_name,
			   const char *caller)
{
	int rc = EINVAL;

	slurm_mutex_lock(&pctl.mutex);
	_check_pctl_magic();

	rc = _unlink_fd(con, fd, con_name, caller);

	slurm_mutex_unlock(&pctl.mutex);

	return rc;
}

static int _foreach_probe_file(void *x, void *arg)
{
	epoll_file_t *file = x;
	probe_log_t *log = arg;
	const conmgr_fd_t *con = fd_get_ref(file->ref);

	xassert(file->magic == MAGIC_EPOLL_FILE);

	probe_log(log, "fd: [%s] fd=%d type=%s events=%s",
		  (con ? con->name : "none"), file->fd,
		  _fd_type_to_type_string(file->type),
		  _fd_type_to_events_string(file->type));

	return SLURM_SUCCESS;
}

/* Caller must hold mgr.mutex and pctl.mutex */
static void _probe_verbose(probe_log_t *log)
{
	probe_log(log, "state: initialized=%c shutdown=%c poller=%c epoll=%d interrupt=%d fds=%d",
		  BOOL_CHARIFY(pctl.initialized),
		  BOOL_CHARIFY(pctl.shutdown_requested),
		  BOOL_CHARIFY(pctl.polling), pctl.epoll, pctl.interrupt,
		  (pctl.files ? list_count(pctl.files) : 0));

	probe_log(log, "epoll_wait(): %s",
		  (pctl.waiting ? "running" : "not running"));

	if (pctl.files)
		(void) list_for_each_ro(pctl.files, _foreach_probe_file, log);
}

static probe_status_t _probe(probe_log_t *log)
{
	probe_status_t status = PROBE_RC_UNKNOWN;

	slurm_mutex_lock(&mgr.mutex);
	slurm_mutex_lock(&pctl.mutex);

	if (log)
		_probe_verbose(log);

	if (!pctl.initialized)
		status = PROBE_RC_UNKNOWN;
	else if (pctl.quiesced)
		status = PROBE_RC_BUSY;
	else if (!pctl.polling)
		status = PROBE_RC_DOWN;
	else if (pctl.shutdown_requested)
		status = PROBE_RC_ONLINE;
	else
		status = PROBE_RC_READY;

	slurm_mutex_unlock(&pctl.mutex);
	slurm_mutex_unlock(&mgr.mutex);

	return status;
}

const poll_funcs_t epoll_funcs = {
	.mode = POLL_MODE_EPOLL,
	.init = _init,
	.run = _run,
	.quiesce = _quiesce,
	.unquiesce = _unquiesce,
	.fini = _fini,
	.type_to_string = _type_to_string,
	.link_fd = _lock_link_fd,
	.relink_fd = _relink_fd,
	.unlink_fd = _lock_unlink_fd,
	.probe = _probe,
};
