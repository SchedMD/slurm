/*****************************************************************************\
 *  poll.c - Definitions for poll() handlers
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
#include <poll.h>
#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>

#include "slurm/slurm.h"
#include "slurm/slurm_errno.h"

#include "src/common/events.h"
#include "src/common/fd.h"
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
 * Size event count for 1 input and 1 output per connection and interrupt pipe
 * fd. Add 35% buffer of extra events to account for non-listener creating
 * connections. Allocated once to avoid calling xrecalloc() every time poll() is
 * called.
 */
#define MAX_POLL_EVENTS(max_connections) (((max_connections * 2) + 1) * 1.35)
/* Increase poll events by amount when not enough slots available */
#define POLL_EVENTS_INCREASE(old) ((old) * 2)

/* Bytes to read() at once while flushing the interrupt pipe */
#define FLUSH_BUFFER_BYTES 128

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
	T(PCTL_TYPE_CONNECTED, (POLLHUP | POLLERR)),
	T(PCTL_TYPE_READ_ONLY, (POLLIN | POLLHUP | POLLERR)),
	T(PCTL_TYPE_READ_WRITE, (POLLIN | POLLOUT | POLLHUP | POLLERR)),
	T(PCTL_TYPE_WRITE_ONLY, (POLLOUT | POLLHUP | POLLERR)),
	T(PCTL_TYPE_LISTEN, (POLLIN | POLLHUP | POLLERR)),
	T(PCTL_TYPE_INVALID_MAX, 0),
};

#undef T

#define T(event, flag) { event, XSTRINGIFY(event), flag }

static const struct {
	uint32_t event;
	const char *event_string;
	poll_flags_t flag;
} poll_events[] = {
	T(POLLIN, POLL_FLAG_IN),
	T(POLLPRI, POLL_FLAG_NONE),
	T(POLLOUT, POLL_FLAG_OUT),
	T(POLLERR, POLL_FLAG_ERR),
	T(POLLHUP, POLL_FLAG_HUP),
	/* fd was closed while still linked */
	T(POLLNVAL, POLL_FLAG_ERR),
#ifdef _XOPEN_SOURCE
#ifdef __linux__
	T(POLLRDHUP, POLL_FLAG_RD_HUP),
#endif /* __linux__ */
	T(POLLRDNORM, POLL_FLAG_NONE),
	T(POLLRDBAND, POLL_FLAG_NONE),
	T(POLLWRNORM, POLL_FLAG_NONE),
	T(POLLWRBAND, POLL_FLAG_NONE),
#endif /* _XOPEN_SOURCE */
};
#undef T

#define PCTL_INITIALIZER \
	{ \
		.mutex = PTHREAD_MUTEX_INITIALIZER, \
		.poll_return = EVENT_INITIALIZER("POLL_RETURN"), \
		.interrupt = { \
			.send = -1, \
			.receive = -1, \
		}, \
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
	/* True while poller is in poll() */
	bool waiting;

	/* number of elements in fds array */
	int events_count;

	/* array of file descriptors and polling type to poll() */
	struct {
		pollctl_fd_type_t type;
		int fd;
		/* connection that owns fd (or NULL) */
		conmgr_fd_t *con;
		/* incremented every time slot is linked or relinked */
		uint32_t seq;
		/* events last requested from poll() or 0 if fd was skipped */
		short events;
	} *fds;

	/* number of file descriptors currently registered */
	int fd_count;

	/* pipe() used to break out of poll() */
	struct {
		int send;
		int receive;
	} interrupt;
} pctl = PCTL_INITIALIZER;

/* Snapshot of pctl.fds slot for each pollfd */
typedef struct {
	/* index into pctl.fds or -1 for interrupt */
	int index;
	uint32_t seq;
} pfd_slot_t;

static const char *_type_to_string(pollctl_fd_type_t type)
{
	for (int i = 0; i < ARRAY_SIZE(fd_types); i++)
		if (fd_types[i].type == type)
			return fd_types[i].type_string;

	fatal_abort("should never execute");
}

static poll_flags_t _poll_events_to_flags(uint32_t events)
{
	poll_flags_t flags = POLL_FLAG_NONE;

	for (int i = 0; i < ARRAY_SIZE(poll_events); i++) {
		if ((poll_events[i].event & events) == poll_events[i].event)
			flags |= poll_events[i].flag;
	}

	return flags;
}

static char *_poll_events_to_string(uint32_t events)
{
	char *str = NULL, *at = NULL;
	uint32_t matched = 0;

	if (!events)
		return xstrdup_printf("0");

	for (int i = 0; i < ARRAY_SIZE(poll_events); i++) {
		if ((poll_events[i].event & events) == poll_events[i].event) {
			xstrfmtcatat(str, &at, "%s%s", (str ? "|" : ""),
				     poll_events[i].event_string);
			matched |= poll_events[i].event;
		}
	}

	if (events ^ matched)
		xstrfmtcatat(str, &at, "%s0x%08" PRIx32, (str ? "|" : ""),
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
#ifndef NDEBUG
	/* check file descriptors are not sane */
	xassert(pctl.initialized);
	xassert(pctl.interrupt.send >= 0);
	xassert(pctl.interrupt.receive >= 0);
	xassert(pctl.interrupt.send != pctl.interrupt.receive);
	xassert(pctl.fd_count >= 0);
#endif /* !NDEBUG */
}

static void _atfork_child(void)
{
	/*
	 * Force pctl to return to default state before it was initialized at
	 * forking as all of the prior state is completely unusable.
	 */
	pctl = (struct pctl_s) PCTL_INITIALIZER;
}

static void _init_events(void)
{
	for (int i = 0; i < pctl.events_count; i++) {
		pctl.fds[i].fd = -1;
		pctl.fds[i].type = PCTL_TYPE_NONE;
	}
}

/* Caller must hold pctl.mutex */
static void _send_interrupt(const char *caller)
{
	const char byte = 1;

	_check_pctl_magic();

	while (write(pctl.interrupt.send, &byte, sizeof(byte)) < 0) {
		/* pipe is already full which will wake poller */
		if ((errno == EAGAIN) || (errno == EWOULDBLOCK))
			break;

		if (errno != EINTR)
			fatal_abort("%s->%s: [POLL] write() on interrupt pipe fd:%d failed: %m",
				    caller, __func__, pctl.interrupt.send);
	}

	log_flag(CONMGR, "%s->%s: [POLL] interrupt sent", caller, __func__);
}

static void _interrupt(const char *caller)
{
	slurm_mutex_lock(&pctl.mutex);

	if (!pctl.initialized)
		log_flag(CONMGR, "%s->%s: [POLL] skipping interrupt while not initialized",
			 caller, __func__);
	else
		_send_interrupt(caller);

	slurm_mutex_unlock(&pctl.mutex);
}

static void _flush_interrupt(const int fd)
{
	char buf[FLUSH_BUFFER_BYTES];
	ssize_t rc = 0, bytes = 0;

	while ((rc = read(fd, buf, sizeof(buf)))) {
		if (rc > 0) {
			bytes += rc;
			continue;
		}

		if ((errno == EAGAIN) || (errno == EWOULDBLOCK))
			break;

		if (errno != EINTR)
			fatal_abort("%s: [POLL] read() on interrupt pipe fd:%d failed: %m",
				    __func__, fd);
	}

	log_flag(CONMGR, "%s: [POLL] flushed %zd interrupt requests",
		 __func__, bytes);
}

/*
 * Get connection that still owns the pctl.fds slot of pollfd.
 * Caller must hold pctl.mutex.
 * IN pfd - pollfd populated by _set_pfds()
 * IN slot - snapshot of slot when pfd was populated
 * RET connection or NULL if fd was unlinked or relinked since
 */
static conmgr_fd_t *_slot_con(const struct pollfd *pfd, const pfd_slot_t *slot)
{
	if ((pctl.fds[slot->index].fd != pfd->fd) ||
	    (pctl.fds[slot->index].seq != slot->seq))
		return NULL;

	return pctl.fds[slot->index].con;
}

/*
 * Populate pollfd array from the linked file descriptors
 * IN/OUT pfds_ptr - pointer to pollfd array (grown as needed)
 * IN/OUT slots_ptr - pointer to pctl.fds slot of each pollfd (grown as needed)
 * IN/OUT count_ptr - pointer to number of elements in both arrays
 * RET number of pollfds to poll() or 0 when poller must stop
 */
static int _set_pfds(struct pollfd **pfds_ptr, pfd_slot_t **slots_ptr,
		     int *count_ptr)
{
	struct pollfd *pfds = NULL;
	pfd_slot_t *slots = NULL;
	int nfds = 0;

	slurm_mutex_lock(&pctl.mutex);
	pctl.waiting = false;

	while (!pctl.shutdown_requested && (*count_ptr < (pctl.fd_count + 1))) {
		const int count = (pctl.fd_count + 1);

		slurm_mutex_unlock(&pctl.mutex);
		xrecalloc(*pfds_ptr, count, sizeof(**pfds_ptr));
		xrecalloc(*slots_ptr, count, sizeof(**slots_ptr));
		*count_ptr = count;
		slurm_mutex_lock(&pctl.mutex);
	}

	_check_pctl_magic();
	xassert(pctl.polling);

	if (pctl.shutdown_requested || pctl.quiesced) {
		slurm_mutex_unlock(&pctl.mutex);
		return 0;
	}

	pfds = *pfds_ptr;
	slots = *slots_ptr;

	pfds[0] = (struct pollfd) {
		.fd = pctl.interrupt.receive,
		.events = POLLIN,
	};
	slots[0] = (pfd_slot_t) { .index = -1 };
	nfds = 1;

	for (int i = 0; i < pctl.events_count; i++) {
		if (pctl.fds[i].fd < 0)
			continue;

		/* Events can only be recorded into a connection */
		if (!pctl.fds[i].con)
			continue;

		xassert(pctl.fds[i].type > PCTL_TYPE_INVALID);
		xassert(pctl.fds[i].type < PCTL_TYPE_INVALID_MAX);
		xassert(pctl.fds[i].type != PCTL_TYPE_NONE);
		xassert(pctl.fds[i].type != PCTL_TYPE_UNSUPPORTED);
		xassert(nfds < *count_ptr);

		pfds[nfds] = (struct pollfd) {
			.fd = pctl.fds[i].fd,
			.events = _fd_type_to_events(pctl.fds[i].type),
		};
		slots[nfds] = (pfd_slot_t) {
			.index = i,
			.seq = pctl.fds[i].seq,
		};
		nfds++;
	}

	slurm_mutex_unlock(&pctl.mutex);

	return nfds;
}

/* Connection must interrupt poller after clearing recorded events */
static void _mask_recorded(struct pollfd *pfds, const pfd_slot_t *slots,
			   const int nfds)
{
	slurm_mutex_lock(&mgr.mutex);
	slurm_mutex_lock(&pctl.mutex);

	for (int i = 1; i < nfds; i++) {
		const int fd = pfds[i].fd;
		poll_flags_t flags = POLL_FLAG_NONE;
		conmgr_fd_t *con = NULL;

		/* Interrupt rebuilds pfds for fd unlinked or relinked since */
		if (!(con = _slot_con(&pfds[i], &slots[i])))
			continue;

		xassert(con->magic == MAGIC_CON_MGR_FD);

		if (con->input_fd == fd)
			flags |= con->polled_input;
		if (con->output_fd == fd)
			flags |= con->polled_output;

		if (flags & (POLL_FLAG_ERR | POLL_FLAG_HUP)) {
			/* poll() always reports POLLERR and POLLHUP */
			pfds[i].fd = -1;
			pctl.fds[slots[i].index].events = 0;
			continue;
		}

		if (flags & POLL_FLAG_IN)
			pfds[i].events &= ~POLLIN;
		if (flags & POLL_FLAG_OUT)
			pfds[i].events &= ~POLLOUT;

		pctl.fds[slots[i].index].events = pfds[i].events;
	}

	/* poll() is always called next */
	pctl.waiting = true;

	slurm_mutex_unlock(&pctl.mutex);
	slurm_mutex_unlock(&mgr.mutex);
}

static void _poll(struct pollfd *pfds, const pfd_slot_t *slots, const int nfds)
{
	int rc = -1;
	const timespec_t ts = timespec_now();

	xassert(nfds > 0);
	xassert(slots[0].index < 0);

	log_flag(CONMGR, "%s: [POLL] BEGIN: poll() with %d file descriptors",
		 __func__, nfds);

	if ((rc = poll(pfds, nfds, -1)) < 0) {
		if (errno != EINTR)
			fatal_abort("%s: [POLL] poll() failed: %m", __func__);

		log_flag(CONMGR, "%s: [POLL] END: poll() interrupted by signal after %s",
			 __func__, TIMESPEC_ELAPSED_STR(ts));
		return;
	}

	xassert(rc <= nfds);

	slurm_mutex_lock(&mgr.mutex);
	slurm_mutex_lock(&pctl.mutex);

	for (int i = 1; i < nfds; i++) {
		const int fd = pfds[i].fd;
		poll_flags_t flags = POLL_FLAG_NONE;
		conmgr_fd_t *con = NULL;
		char *events_str = NULL;

		if (!pfds[i].revents)
			continue;

		if (!(con = _slot_con(&pfds[i], &slots[i])))
			continue;

		xassert(con->magic == MAGIC_CON_MGR_FD);

		flags = _poll_events_to_flags(pfds[i].revents);

		if (slurm_conf.debug_flags & DEBUG_FLAG_CONMGR)
			events_str = _poll_events_to_string(pfds[i].revents);

		if ((con->input_fd == fd) && (con->output_fd == fd)) {
			log_flag(CONMGR, "%s: [POLL->fd:%d]: input_fd and output_fd events (%s)",
				 __func__, fd, events_str);

			con->polled_input |= (flags & ~POLL_FLAG_OUT);
			con->polled_output |= (flags & POLL_FLAG_OUT);
		} else if (con->input_fd == fd) {
			log_flag(CONMGR, "%s: [POLL->fd:%d]: input_fd events (%s)",
				 __func__, fd, events_str);
			con->polled_input |= flags;
		} else if (con->output_fd == fd) {
			log_flag(CONMGR, "%s: [POLL->fd:%d]: output_fd events (%s)",
				 __func__, fd, events_str);
			con->polled_output |= flags;
		}

		EVENT_SIGNAL(&mgr.watch_sleep);

		xfree(events_str);
	}

	slurm_mutex_unlock(&pctl.mutex);
	slurm_mutex_unlock(&mgr.mutex);

	if (pfds[0].revents)
		_flush_interrupt(pfds[0].fd);

	log_flag(CONMGR, "%s: [POLL] END: poll() with events for %d/%d file descriptors after %s",
		 __func__, rc, nfds, TIMESPEC_ELAPSED_STR(ts));
}

static void _poller(const bool shutdown, void *arg)
{
	struct pollfd *pfds = NULL;
	pfd_slot_t *slots = NULL;
	int count = 0;

	log_flag(CONMGR, "%s: poller starting", __func__);

	while (!shutdown) {
		const int nfds = _set_pfds(&pfds, &slots, &count);

		if (!nfds)
			break;

		_mask_recorded(pfds, slots, nfds);
		_poll(pfds, slots, nfds);
	}

	slurm_mutex_lock(&pctl.mutex);
	xassert(pctl.polling);
	pctl.polling = false;
	EVENT_BROADCAST(&pctl.poll_return);
	slurm_mutex_unlock(&pctl.mutex);

	xfree(pfds);
	xfree(slots);

	log_flag(CONMGR, "%s: poller shutdown", __func__);
}

static void _init(const int max_connections)
{
	int rc = EINVAL;

	slurm_mutex_lock(&pctl.mutex);

	if (pctl.initialized) {
		log_flag(CONMGR, "%s: Skipping. Already initialized", __func__);
		slurm_mutex_unlock(&pctl.mutex);
		return;
	}

	pctl.events_count = MAX_POLL_EVENTS(max_connections);

	if ((rc = pthread_atfork(NULL, NULL, _atfork_child)))
		fatal_abort("%s: pthread_atfork() failed: %s", __func__,
			    slurm_strerror(rc));

	{
		int fd[2] = { -1, -1 };

		if (pipe(fd))
			fatal("%s: unable to open unnamed pipe: %m", __func__);

		fd_set_nonblocking(fd[0]);
		fd_set_close_on_exec(fd[0]);
		pctl.interrupt.receive = fd[0];

		/* Never block in write() while holding pctl.mutex */
		fd_set_nonblocking(fd[1]);
		fd_set_close_on_exec(fd[1]);
		pctl.interrupt.send = fd[1];
	}

	pctl.fds = xcalloc(pctl.events_count, sizeof(*pctl.fds));
	_init_events();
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

static void _quiesce(void)
{
	slurm_mutex_lock(&pctl.mutex);

	pctl.quiesced = true;

	if (pctl.polling)
		_send_interrupt(__func__);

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
	slurm_mutex_lock(&pctl.mutex);

	if (!pctl.initialized) {
		slurm_mutex_unlock(&pctl.mutex);
		return;
	}

	_check_pctl_magic();

	pctl.shutdown_requested = true;
	_send_interrupt(__func__);

	while (pctl.polling)
		EVENT_WAIT(&pctl.poll_return, &pctl.mutex);

	fd_close(&pctl.interrupt.receive);
	fd_close(&pctl.interrupt.send);
	xfree(pctl.fds);
	pctl.events_count = 0;
	pctl.fd_count = 0;
	pctl.initialized = false;
	pctl.shutdown_requested = false;

	slurm_mutex_unlock(&pctl.mutex);

	/*
	 * lock is never destroyed
	 * slurm_mutex_destroy(&pctl.mutex);
	 */
}

/* caller must hold pctl.mutex lock */
static int _link_fd(conmgr_fd_t *con, int fd, pollctl_fd_type_t type,
		    const char *con_name, const char *caller)
{
	const int old_count = pctl.events_count;

	for (int i = 0; i < pctl.events_count; i++) {
		xassert(pctl.fds[i].fd != fd);

		if (pctl.fds[i].fd != -1)
			continue;

		log_flag(CONMGR, "%s->%s: [POLL:%s] registered fd[%s]:%d for %s events",
			 caller, __func__, con_name,
			 _fd_type_to_type_string(type), fd,
			 _fd_type_to_events_string(type));

		xassert(!con || (con->magic == MAGIC_CON_MGR_FD));
		pctl.fds[i].fd = fd;
		pctl.fds[i].type = type;
		pctl.fds[i].con = con;
		pctl.fds[i].seq++;
		pctl.fds[i].events = 0;
		pctl.fd_count++;
		return SLURM_SUCCESS;
	}

	/* No empty slots found -> need to increase events_count */
	xassert(pctl.events_count > 0);

	log_flag(CONMGR, "%s->%s: [POLL] Increasing max events: %d -> %d",
		 caller, __func__, pctl.events_count,
		 POLL_EVENTS_INCREASE(pctl.events_count));

	pctl.events_count = POLL_EVENTS_INCREASE(pctl.events_count);
	xrecalloc(pctl.fds, pctl.events_count, sizeof(*pctl.fds));

	/* xrecalloc() zeroes the new slots which would be fd 0 */
	for (int i = old_count; i < pctl.events_count; i++) {
		pctl.fds[i].fd = -1;
		pctl.fds[i].type = PCTL_TYPE_NONE;
	}

	/* Run again as there will be enough slots available */
	return _link_fd(con, fd, type, con_name, caller);
}

static int _lock_link_fd(conmgr_fd_t *con, int fd, pollctl_fd_type_t type,
			 const char *con_name, const char *caller)
{
	int rc = EINVAL;

	slurm_mutex_lock(&pctl.mutex);
	_check_pctl_magic();
	rc = _link_fd(con, fd, type, con_name, caller);
	slurm_mutex_unlock(&pctl.mutex);
	_interrupt(caller);

	return rc;
}

static int _relink_fd(conmgr_fd_t *con, int fd, pollctl_fd_type_t type,
		      const char *con_name, const char *caller)
{
	slurm_mutex_lock(&pctl.mutex);
	_check_pctl_magic();

	for (int i = 0; i < pctl.events_count; i++) {
		if (pctl.fds[i].fd != fd)
			continue;

		log_flag(CONMGR, "%s->%s: [POLL:%s] Modified fd[%s]:%d for %s events",
			 caller, __func__, con_name,
			 _fd_type_to_type_string(type), fd,
			 _fd_type_to_events_string(type));

		xassert(!con || (con->magic == MAGIC_CON_MGR_FD));
		pctl.fds[i].type = type;
		pctl.fds[i].con = con;
		pctl.fds[i].seq++;
		pctl.fds[i].events = 0;
		slurm_mutex_unlock(&pctl.mutex);
		_interrupt(caller);
		return SLURM_SUCCESS;
	}

	fatal_abort("should never happen");
}

/* caller must hold pctl.mutex */
static int _unlink_fd(conmgr_fd_t *con, int fd, const char *con_name,
		      const char *caller)
{
	int i = -1;

	_check_pctl_magic();

	for (i = 0; i < pctl.events_count; i++)
		if (pctl.fds[i].fd == fd)
			break;

	if (i >= pctl.events_count)
		fatal_abort("should never happen");

	log_flag(CONMGR, "%s->%s: [POLL:%s] deregistered fd:%d events", caller,
		 __func__, con_name, fd);

	xassert(!pctl.fds[i].con ||
		(pctl.fds[i].con->magic == MAGIC_CON_MGR_FD));
	pctl.fds[i].fd = -1;
	pctl.fds[i].type = PCTL_TYPE_NONE;
	pctl.fds[i].con = NULL;
	pctl.fd_count--;

	return SLURM_SUCCESS;
}

static int _lock_unlink_fd(conmgr_fd_t *con, int fd, const char *con_name,
			   const char *caller)
{
	int rc = EINVAL;

	slurm_mutex_lock(&pctl.mutex);
	_check_pctl_magic();
	rc = _unlink_fd(con, fd, con_name, caller);
	slurm_mutex_unlock(&pctl.mutex);
	_interrupt(caller);

	return rc;
}

/* Caller must hold mgr.mutex and pctl.mutex */
static void _probe_verbose(probe_log_t *log)
{
	probe_log(log, "state: initialized=%c shutdown=%c poller=%c interrupt=%d/%d fds=%d/%d",
		  BOOL_CHARIFY(pctl.initialized),
		  BOOL_CHARIFY(pctl.shutdown_requested),
		  BOOL_CHARIFY(pctl.polling), pctl.interrupt.send,
		  pctl.interrupt.receive, pctl.fd_count, pctl.events_count);

	probe_log(log, "poll(): %s", (pctl.waiting ? "running" : "not running"));

	for (int i = 0; i < pctl.events_count; i++) {
		const conmgr_fd_t *con = pctl.fds[i].con;
		const poll_flags_t flags =
			_poll_events_to_flags(pctl.fds[i].events);
		char flags_str[POLL_FLAGS_STR_BYTES];

		if (pctl.fds[i].fd < 0)
			continue;

		probe_log(log, "fd: [%s] fd=%d type=%s polled=%c events=%s",
			  (con ? con->name : "none"), pctl.fds[i].fd,
			  _fd_type_to_type_string(pctl.fds[i].type),
			  BOOL_CHARIFY(pctl.fds[i].events),
			  pollctl_flags_to_string(flags, flags_str,
						  sizeof(flags_str)));
	}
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

const poll_funcs_t poll_funcs = {
	.mode = POLL_MODE_POLL,
	.init = _init,
	.run = _run,
	.quiesce = _quiesce,
	.unquiesce = _unquiesce,
	.fini = _fini,
	.type_to_string = _type_to_string,
	.link_fd = _lock_link_fd,
	.relink_fd = _relink_fd,
	.unlink_fd = _lock_unlink_fd,
	.clear_events = _interrupt,
	.probe = _probe,
};
