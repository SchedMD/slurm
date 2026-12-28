/*****************************************************************************\
 * src/slurmd/slurmstepd/io.c - Standard I/O handling routines for slurmstepd
 *****************************************************************************
 *  Copyright (C) 2002 The Regents of the University of California.
 *  Produced at Lawrence Livermore National Laboratory (cf, DISCLAIMER).
 *  Written by Mark Grondona <mgrondona@llnl.gov>.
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

#define _GNU_SOURCE /* for setresuid(3) */

#ifdef HAVE_PTY_H
#  include <pty.h>
#endif

#ifdef HAVE_UTMP_H
#  include <utmp.h>
#endif

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <termios.h>
#include <unistd.h>

#include "src/common/cbuf.h"
#include "src/common/eio.h"
#include "src/common/fd.h"
#include "src/common/io_hdr.h"
#include "src/common/list.h"
#include "src/common/log.h"
#include "src/common/macros.h"
#include "src/common/net.h"
#include "src/common/read_config.h"
#include "src/common/slurm_time.h"
#include "src/common/threadpool.h"
#include "src/common/write_labelled_message.h"
#include "src/common/xmalloc.h"
#include "src/common/xstring.h"
#include "src/common/xutf.h"

#include "src/conmgr/conmgr.h"

#include "src/interfaces/conn.h"
#include "src/interfaces/relay_io.h"

#include "src/slurmd/common/fname.h"
#include "src/slurmd/slurmd/slurmd.h"
#include "src/slurmd/slurmstepd/io.h"
#include "src/slurmd/slurmstepd/slurmstepd.h"

/*
 * The message cache uses up free message buffers, so STDIO_MAX_MSG_CACHE
 * must be a number smaller than STDIO_MAX_FREE_BUF.
 */
#define STDIO_MAX_FREE_BUF 1024
#define STDIO_MAX_MSG_CACHE 128

#define STDIO_FILE_RETRIES 10

struct io_buf {
	int ref_count;
	uint32_t length;
	void *data;
};

static struct io_buf *_alloc_io_buf(void);
static void _free_io_buf(struct io_buf *buf);

/**********************************************************************
 * IO client socket declarations
 **********************************************************************/
static bool _client_readable(eio_obj_t *);
static bool _client_writable(eio_obj_t *);
static int _client_read(eio_obj_t *, list_t *);
static int _client_write(eio_obj_t *, list_t *);

struct io_operations client_ops = {
	.readable = &_client_readable,
	.writable = &_client_writable,
	.handle_read = &_client_read,
	.handle_write = &_client_write,
};

#define CLIENT_IO_MAGIC 0x10102
struct client_io_info {
	int magic;

	/* incoming variables */
	io_hdr_t header;
	struct io_buf *in_msg;
	int32_t in_remaining;
	bool in_eof;

	/* outgoing variables */
	list_t *msg_queue;
	struct io_buf *out_msg;
	int32_t out_remaining;
	bool out_eof;
	/* Count of task stdout/stderr eof messages queued to this client */
	uint32_t eof_msgs_queued;

	/* For clients that only write stdout or stderr, and/or only
	   write for one task. -1 means accept output from any task. */
	int ltaskid_stdout;
	int ltaskid_stderr;
	bool labelio;
	int taskid_width;

	/* true if writing to a file, false if writing to a socket */
	bool is_local_file;

	/*
	 * The sattach client this I/O client was created for by an attach, or
	 * NULL. Used to clear the srun's resp_addr when the client disconnects
	 * so stepd stops sending it messages (e.g. MESSAGE_TASK_EXIT).
	 */
	srun_info_t *srun;
};


static bool _local_file_writable(eio_obj_t *);
static int _local_file_write(eio_obj_t *, list_t *);

struct io_operations local_file_ops = {
	.writable = &_local_file_writable,
	.handle_write = &_local_file_write,
};


/**********************************************************************
 * Task write declarations
 **********************************************************************/
static bool _task_writable(eio_obj_t *);
static int _task_write(eio_obj_t *, list_t *);
static int _task_write_error(eio_obj_t *obj, list_t *objs);

struct io_operations task_write_ops = {
	.writable = &_task_writable,
	.handle_write = &_task_write,
	.handle_error = &_task_write_error,
};

#define TASK_IN_MAGIC 0x10103
struct task_write_info {
	int magic;
	list_t *msg_queue;
	struct io_buf *msg;
	int32_t remaining;
};

/**********************************************************************
 * Task read declarations
 **********************************************************************/
static bool _task_readable(eio_obj_t *);
static int _task_read(eio_obj_t *, list_t *);

struct io_operations task_read_ops = {
	.readable = &_task_readable,
	.handle_read = &_task_read,
};

#define TASK_OUT_MAGIC  0x10103
struct task_read_info {
	int magic;
	uint16_t type;
	uint16_t gtaskid;
	uint16_t ltaskid;
	cbuf_t *buf;
	bool eof;
	bool eof_msg_sent;
	relay_io_src_t *relay; /* NULL unless this stream relays */
	bool relay_eof; /* eof already reported to relay */
};

/**********************************************************************
 * Relay task output declarations
 **********************************************************************/
static void *_relay_on_connection(conmgr_callback_args_t args, void *arg);
static int _relay_on_data(conmgr_callback_args_t args, void *arg);
static int _relay_on_hangup(conmgr_callback_args_t args, conmgr_hangup_t hangup,
			    void *arg);
static void _relay_on_finish(conmgr_callback_args_t args, void *arg);

/*
 * The pipe a relayed task writes to is handed to conmgr rather than eio, so
 * that the copy to the job's own output file is queued rather than written by
 * the thread that just read it.
 */
static const conmgr_events_t relay_con_events = {
	.on_connection = _relay_on_connection,
	.on_data = _relay_on_data,
	.on_finish = _relay_on_finish,
	.on_hangup = _relay_on_hangup,
};

#define RELAY_OUT_MAGIC 0x10105

/* how long io_relay_fini() waits for the relayed pipes to finish */
#define RELAY_CON_DRAIN_SECS 5

/*
 * Relayed pipes outlive the eio thread, so the step has to know when the last
 * one has let go of its source before the relay interface may be unloaded.
 */
static int relay_cons = 0;
static pthread_mutex_t relay_cons_mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t relay_cons_cond = PTHREAD_COND_INITIALIZER;

/*
 * State for one relayed pipe. The output itself is buffered and turned into
 * records by the relay, so nothing is kept here but what conmgr needs.
 */
struct relay_read_info {
	int magic;
	bool eof;
	uint32_t gtaskid;
	relay_io_src_t *src;
	int tee_fd; /* copy bytes here verbatim, -1 to discard */
};

/**********************************************************************
 * Pseudo terminal declarations
 **********************************************************************/
struct window_info {
	stepd_step_task_info_t *task;
	conn_t *conn;
};
#ifdef HAVE_PTY_H
static void _spawn_window_manager(stepd_step_task_info_t *task);
static void *_window_manager(void *arg);
#endif

/**********************************************************************
 * General declarations
 **********************************************************************/
static void *_io_thr(void *ignored);
static int _send_io_init_msg(int sock, conn_t *conn, srun_info_t *srun,
			     bool init);
static void _send_eof_msg(struct task_read_info *out);
static struct io_buf *_task_build_message(struct task_read_info *out,
					  cbuf_t *cbuf);
static void _route_msg_task_to_client(eio_obj_t *obj);
static void _free_outgoing_msg(struct io_buf *msg);
static void _free_incoming_msg(struct io_buf *msg);
static void _free_all_outgoing_msgs(list_t *msg_queue);
static bool _incoming_buf_free(void);
static bool _outgoing_buf_free(void);
static int _send_connection_okay_response(void);
static struct io_buf *_build_connection_okay_message(void);

/**********************************************************************
 * IO client socket functions
 **********************************************************************/

/*
 * Check if every task stdout/stderr eof message has been queued to a client.
 * The client counts these down from the totals in its io init message and
 * closes its I/O connection once all have arrived (see src/api/step_io.c).
 * IN client - client to check
 * RET true if the client has been sent an eof for every task output stream,
 *     false if there are none, as such a client never closes on its own
 */
static bool _client_got_all_eofs(struct client_io_info *client)
{
	uint32_t objs = 0;

	if (step->stdout_eio_objs)
		objs += list_count(step->stdout_eio_objs);
	if (step->stderr_eio_objs)
		objs += list_count(step->stderr_eio_objs);

	return (objs && (client->eof_msgs_queued >= objs));
}

/*
 * An attached (sattach) client closed its I/O connection (socket EOF).
 * Reciprocate its TLS close_notify and stop writing to it. This is the peer's
 * own close, distinct from a stepd-initiated teardown (io_close_all()).
 *
 * If the client closed before getting an eof for every task output stream, it
 * is gone (e.g. sattach killed by a signal): clear its srun's resp_addr so
 * stepd sends it no more messages (e.g. MESSAGE_TASK_EXIT), rather than
 * discovering it is gone via a failed write. Otherwise this is the normal close
 * after all task output, and the client is still waiting for the final
 * MESSAGE_TASK_EXIT, which stepd sends only after its I/O has finished.
 * IN obj - eio client object whose socket reached EOF
 */
static void _attached_client_gone(eio_obj_t *obj)
{
	struct client_io_info *client = obj->arg;

	if (!client->srun || !client->srun->attached || client->out_eof)
		return;

	(void) conn_blocking_g_shutdown(obj->conn);
	if (!_client_got_all_eofs(client))
		memset(&client->srun->resp_addr, 0,
		       sizeof(client->srun->resp_addr));
	client->out_eof = true;
	_free_all_outgoing_msgs(client->msg_queue);
}

static bool
_client_readable(eio_obj_t *obj)
{
	struct client_io_info *client = obj->arg;

	debug5("Called _client_readable");
	xassert(client->magic == CLIENT_IO_MAGIC);

	if (client->in_eof) {
		debug5("  false, in_eof");
		/* We no longer want the _client_read() function to handle
		   errors on write now that the read side of the connection
		   is closed.  Setting handle_read to NULL will result in
		   the _client_write function handling errors, and closing
		   down the write end of the connection. */
		obj->ops->handle_read = NULL;
		return false;
	}

	if (obj->shutdown) {
		debug5("  false, shutdown");
		shutdown(obj->fd, SHUT_RD);
		client->in_eof = true;
		return false;
	}

	if (client->in_msg || _incoming_buf_free())
		return true;

	debug5("  false");
	return false;
}

static bool
_client_writable(eio_obj_t *obj)
{
	struct client_io_info *client = obj->arg;

	debug5("Called _client_writable");
	xassert(client->magic == CLIENT_IO_MAGIC);

	if (client->out_eof == true) {
		debug5("  false, out_eof");
		return false;
	}

	/* If this is a newly attached client its msg_queue needs
	 * to be initialized from the outgoing_cache, and then "obj" needs
	 * to be added to the list of clients.
	 */
	if (client->msg_queue == NULL) {
		list_itr_t *msgs;
		struct io_buf *msg;
		client->msg_queue = list_create(NULL); /* need destructor */
		msgs = list_iterator_create(step->outgoing_cache);
		while ((msg = list_next(msgs))) {
			msg->ref_count++;
			list_enqueue(client->msg_queue, msg);
		}
		list_iterator_destroy(msgs);
		/* and now make this object visible to tasks */
		list_append(step->clients, (void *) obj);
	}

	if (client->out_msg != NULL)
		debug5("  client->out.msg != NULL");
	if (!list_is_empty(client->msg_queue))
		debug5("  client->out.msg_queue queue length = %d",
		       list_count(client->msg_queue));

	if (client->out_msg != NULL
	    || !list_is_empty(client->msg_queue))
		return true;

	debug5("  false");
	return false;
}

static int _client_read(eio_obj_t *obj, list_t *objs)
{
	struct client_io_info *client = obj->arg;
	void *buf;
	int n;

	debug4("Entering _client_read");
	xassert(client->magic == CLIENT_IO_MAGIC);

	/*
	 * Read the header, if a message read is not already in progress
	 */
	if (client->in_msg == NULL) {
		if (_incoming_buf_free()) {
			client->in_msg = list_dequeue(step->free_incoming);
		} else {
			debug5("  _client_read free_incoming is empty");
			return SLURM_SUCCESS;
		}
		n = io_hdr_read_fd(obj->fd, obj->conn, &client->header);
		if (n <= 0) { /* got eof or fatal error */
			debug5("  got eof or error _client_read header, n=%d", n);
			client->in_eof = true;
			_attached_client_gone(obj);
			list_enqueue(step->free_incoming, client->in_msg);
			client->in_msg = NULL;
			return SLURM_SUCCESS;
		}
		debug5("client->header.length = %u", client->header.length);
		client->in_remaining = client->header.length;
		client->in_msg->length = client->header.length;
	}

	/*
	 * Read the body
	 */
	if (client->header.type == SLURM_IO_CONNECTION_TEST) {
		if (client->header.length != 0) {
			debug5("  error in _client_read: bad connection test");
			list_enqueue(step->free_incoming, client->in_msg);
			client->in_msg = NULL;
			return SLURM_ERROR;
		}
		if (_send_connection_okay_response()) {
			/*
			 * If we get here because of a failed
			 * _send_connection_okay_response, it's because of a
			 * lack of buffer space in the output queue.  Just
			 * keep the current input message client->in_msg in
			 * place, and resend on the next call.
			 */
			return SLURM_SUCCESS;
		}
		list_enqueue(step->free_incoming, client->in_msg);
		client->in_msg = NULL;
		return SLURM_SUCCESS;
	} else if (client->header.length == 0) { /* zero length is an eof message */
		debug5("  got stdin eof message!");
	} else {
		buf = client->in_msg->data +
			(client->in_msg->length - client->in_remaining);
	again:
		if (obj->conn) {
			n = conn_g_recv(obj->conn, buf, client->in_remaining);
		} else {
			n = read(obj->fd, buf, client->in_remaining);
		}
		if (n < 0) {
			if (errno == EINTR)
				goto again;
			if (errno == EAGAIN || errno == EWOULDBLOCK) {
				debug5("_client_read returned %s",
					errno == EAGAIN ? "EAGAIN" : "EWOULDBLOCK");
				return SLURM_SUCCESS;
			}
			debug5("  error in _client_read: %m");
		}
		if (n <= 0) { /* got eof (or unhandled error) */
			debug5("  got eof on _client_read body");
			client->in_eof = true;
			_attached_client_gone(obj);
			list_enqueue(step->free_incoming, client->in_msg);
			client->in_msg = NULL;
			return SLURM_SUCCESS;
		}
		client->in_remaining -= n;
		if (client->in_remaining > 0)
			return SLURM_SUCCESS;
/* 		*(char *)(buf + n) = '\0'; */
/* 		debug5("\"%s\"", buf); */
	}

	/*
	 * Route the message to its destination(s)
	 */
	if (client->header.type != SLURM_IO_STDIN
	    && client->header.type != SLURM_IO_ALLSTDIN) {
		error("Input client->header.type is not valid!");
		client->in_msg = NULL;
		return SLURM_ERROR;
	} else {
		int i;
		stepd_step_task_info_t *task;
		struct task_write_info *io;

		client->in_msg->ref_count = 0;
		if (client->header.type == SLURM_IO_ALLSTDIN) {
			for (i = 0; i < step->node_tasks; i++) {
				task = step->task[i];
				io = (struct task_write_info *)task->in->arg;
				client->in_msg->ref_count++;
				list_enqueue(io->msg_queue, client->in_msg);
			}
			debug5("  message ref_count = %d", client->in_msg->ref_count);
		} else {
			for (i = 0; i < step->node_tasks; i++) {
				task = step->task[i];
				if (task->in == NULL)
					continue;
				io = (struct task_write_info *)task->in->arg;
				if (task->gtid != client->header.gtaskid)
					continue;
				client->in_msg->ref_count++;
				list_enqueue(io->msg_queue, client->in_msg);
				break;
			}
		}
	}
	client->in_msg = NULL;
	debug4("Leaving  _client_read");
	return SLURM_SUCCESS;
}

/*
 * Write outgoing packed messages to the client socket.
 */
static int _client_write(eio_obj_t *obj, list_t *objs)
{
	struct client_io_info *client = obj->arg;
	void *buf;
	int n;

	xassert(client->magic == CLIENT_IO_MAGIC);

	debug4("Entering _client_write");

	/*
	 * If we aren't already in the middle of sending a message, get the
	 * next message from the queue.
	 */
	if (client->out_msg == NULL) {
		client->out_msg = list_dequeue(client->msg_queue);
		if (client->out_msg == NULL) {
			debug5("_client_write: nothing in the queue");
			return SLURM_SUCCESS;
		}
		debug5("  dequeue successful, client->out_msg->length = %d",
			client->out_msg->length);
		client->out_remaining = client->out_msg->length;
	}

	debug5("  client->out_remaining = %d", client->out_remaining);

	/*
	 * Write message to socket.
	 */
	buf = client->out_msg->data +
		(client->out_msg->length - client->out_remaining);
again:
	if (obj->conn) {
		n = conn_g_send(obj->conn, buf, client->out_remaining);
	} else {
		n = write(obj->fd, buf, client->out_remaining);
	}
	if (n < 0) {
		if (errno == EINTR) {
			goto again;
		} else if ((errno == EAGAIN) || (errno == EWOULDBLOCK)) {
			debug5("_client_write returned EAGAIN");
			return SLURM_SUCCESS;
		} else {
			client->out_eof = true;
			/*
			 * Backstop for the rare case where a write races ahead
			 * of the socket-EOF detection in _client_read(): a
			 * write failure also means this attached (sattach)
			 * client is gone, so clear its srun's resp_addr to stop
			 * sending it messages (e.g. MESSAGE_TASK_EXIT).
			 */
			if (client->srun && client->srun->attached)
				memset(&client->srun->resp_addr, 0,
				       sizeof(client->srun->resp_addr));
			_free_all_outgoing_msgs(client->msg_queue);
			return SLURM_SUCCESS;
		}
	}
	if (n < client->out_remaining) {
		error("Only wrote %d of %d bytes to socket",
		      n, client->out_remaining);
	} else
		debug5("Wrote %d bytes to socket", n);
	client->out_remaining -= n;
	if (client->out_remaining > 0)
		return SLURM_SUCCESS;

	_free_outgoing_msg(client->out_msg);
	client->out_msg = NULL;

	return SLURM_SUCCESS;
}


static bool
_local_file_writable(eio_obj_t *obj)
{
	struct client_io_info *client = obj->arg;

	xassert(client->magic == CLIENT_IO_MAGIC);

	if (client->out_eof == true)
		return false;

	if (client->out_msg != NULL || !list_is_empty(client->msg_queue))
		return true;

	return false;
}


/*
 * The slurmstepd writes I/O to a file, possibly adding a label.
 */
static int _local_file_write(eio_obj_t *obj, list_t *objs)
{
	struct client_io_info *client = obj->arg;
	void *buf;
	int n;
	io_hdr_t header;
	buf_t *header_tmp_buf;

	xassert(client->magic == CLIENT_IO_MAGIC);
	/*
	 * If we aren't already in the middle of sending a message, get the
	 * next message from the queue.
	 */
	if (client->out_msg == NULL) {
		client->out_msg = list_dequeue(client->msg_queue);
		if (client->out_msg == NULL) {
			return SLURM_SUCCESS;
		}
		client->out_remaining =
			(client->out_msg->length - IO_HDR_PACKET_BYTES);
	}

	/*
	 * This code to make a buffer, fill it, unpack its contents, and free
	 * it is just used to read the header to get the global task id.
	 */
	header_tmp_buf = create_buf(client->out_msg->data,
				    client->out_msg->length);
	if (!header_tmp_buf) {
		fatal("Failure to allocate memory for a message header");
		return SLURM_ERROR;	/* Fix CLANG false positive error */
	}
	io_hdr_unpack(&header, header_tmp_buf);
	header_tmp_buf->head = NULL;	/* CLANG false positive bug here */
	FREE_NULL_BUFFER(header_tmp_buf);

	/*
	 * A zero-length message indicates the end of a stream from one
	 * of the tasks.  Just free the message and return.
	 */
	if (header.length == 0) {
		_free_outgoing_msg(client->out_msg);
		client->out_msg = NULL;
		return SLURM_SUCCESS;
	}

	/* Write the message to the file. */
	buf = client->out_msg->data +
		(client->out_msg->length - client->out_remaining);
	n = write_labelled_message(obj->fd, buf, client->out_remaining,
				   header.gtaskid, step->het_job_offset,
				   step->het_job_task_offset, client->labelio,
				   client->taskid_width);
	if (n < 0) {
		client->out_eof = true;
		_free_all_outgoing_msgs(client->msg_queue);
		return SLURM_ERROR;
	}

	client->out_remaining -= n;
	if (client->out_remaining == 0) {
		_free_outgoing_msg(client->out_msg);
		client->out_msg = NULL;
	}
	return SLURM_SUCCESS;
}




/**********************************************************************
 * Task write functions
 **********************************************************************/
/*
 * Create an eio_obj_t for handling a task's stdin traffic
 */
static eio_obj_t *_create_task_in_eio(int fd)
{
	struct task_write_info *t = xmalloc(sizeof(*t));
	eio_obj_t *eio = NULL;

	t->magic = TASK_IN_MAGIC;
	t->msg_queue = list_create(NULL); /* FIXME! Add destructor */
	t->msg = NULL;
	t->remaining = 0;

	eio = eio_obj_create(fd, &task_write_ops, (void *)t);

	return eio;
}

static bool
_task_writable(eio_obj_t *obj)
{
	struct task_write_info *t = obj->arg;

	debug5("Called _task_writable");

	if (obj->fd == -1) {
		debug5("  false, fd == -1");
		return false;
	}

	if (t->msg != NULL || list_count(t->msg_queue) > 0) {
		debug5("  true, list_count = %d", list_count(t->msg_queue));
		return true;
	}

	debug5("  false (list_count = %d)", list_count(t->msg_queue));
	return false;
}

static int _task_write_error(eio_obj_t *obj, list_t *objs)
{
	debug4("Called _task_write_error, closing fd %d", obj->fd);

	close(obj->fd);
	obj->fd = -1;

	return SLURM_SUCCESS;
}

static int _task_write(eio_obj_t *obj, list_t *objs)
{
	struct task_write_info *in = obj->arg;
	void *buf;
	int n;

	debug4("Entering _task_write");
	xassert(in->magic == TASK_IN_MAGIC);

	/*
	 * If we aren't already in the middle of sending a message, get the
	 * next message from the queue.
	 */
	if (in->msg == NULL) {
		in->msg = list_dequeue(in->msg_queue);
		if (in->msg == NULL) {
			debug5("_task_write: nothing in the queue");
			return SLURM_SUCCESS;
		}
		if (in->msg->length == 0) { /* eof message */
			close(obj->fd);
			obj->fd = -1;
			_free_incoming_msg(in->msg);
			in->msg = NULL;
			return SLURM_SUCCESS;
		}
		in->remaining = in->msg->length;
	}

	/*
	 * Write message to pipe.
	 */
	buf = in->msg->data + (in->msg->length - in->remaining);
again:
	if ((n = write(obj->fd, buf, in->remaining)) < 0) {
		if (errno == EINTR)
			goto again;
		else if (errno == EAGAIN || errno == EWOULDBLOCK)
			return SLURM_SUCCESS;
		else {
			close(obj->fd);
			obj->fd = -1;
			_free_incoming_msg(in->msg);
			in->msg = NULL;
			return SLURM_ERROR;
		}
	}
	in->remaining -= n;
	if (in->remaining > 0)
		return SLURM_SUCCESS;

	_free_incoming_msg(in->msg);
	in->msg = NULL;

	return SLURM_SUCCESS;
}

/**********************************************************************
 * Task read functions
 **********************************************************************/

/*
 * Register one of a task's streams with the relay.
 *
 * The identity is read once here rather than for every line: the relay builds
 * records on its own thread, which must not reach into step state.
 */
static relay_io_src_t *_relay_src_create(stepd_step_task_info_t *task,
					 uint16_t type)
{
	relay_io_ident_t ident = {
		.cluster = slurm_conf.cluster_name,
		.job_id = step->step_id.job_id,
		.node = conf->node_name,
		.restart_count = step->job_restart_cnt,
		.sluid = step->step_id.sluid,
		.user_name = step->user_name,
	};

	return relay_io_g_src_create(&ident, step->step_id.step_id, task->gtid,
				     task->id,
				     ((type == SLURM_IO_STDERR) ?
					      RELAY_IO_STREAM_STDERR :
					      RELAY_IO_STREAM_STDOUT),
				     !(step->batch ||
				       (step->flags & LAUNCH_BUFFERED_IO)));
}

/*
 * Allocate the state a relayed pipe carries.
 *
 * IN task - task the output belongs to
 * IN type - SLURM_IO_STDOUT or SLURM_IO_STDERR
 * IN tee_fd - fd to copy the bytes to verbatim, or -1 to only relay them
 * RET new relay state, free with _relay_destroy()
 */
static struct relay_read_info *_relay_create(stepd_step_task_info_t *task,
					     uint16_t type, int tee_fd)
{
	struct relay_read_info *out = xmalloc(sizeof(*out));

	*out = (struct relay_read_info) {
		.magic = RELAY_OUT_MAGIC,
		.gtaskid = task->gtid,
		.src = _relay_src_create(task, type),
		.tee_fd = tee_fd,
	};

	return out;
}

static void _relay_destroy(struct relay_read_info **out_ptr)
{
	struct relay_read_info *out = NULL;

	if (!out_ptr || !(out = *out_ptr))
		return;

	xassert(out->magic == RELAY_OUT_MAGIC);

	/*
	 * tee_fd is never closed here. Both callers reach this with it owned
	 * by someone else: conmgr closes a fd it was given, and the handover
	 * failure path leaves it with the task, which still has it as its
	 * stdout_fd/stderr_fd.
	 */
	relay_io_g_src_destroy(&out->src);
	xfree(out);
	*out_ptr = NULL;
}

static void *_relay_on_connection(conmgr_callback_args_t args, void *arg)
{
	struct relay_read_info *out = arg;

	xassert(out->magic == RELAY_OUT_MAGIC);

	return out;
}

static int _relay_on_data(conmgr_callback_args_t args, void *arg)
{
	struct relay_read_info *out = arg;
	conmgr_fd_status_t status = { 0 };
	const void *data = NULL;
	size_t len = 0;
	int rc;

	xassert(out->magic == RELAY_OUT_MAGIC);

	if ((rc = conmgr_con_get_input_buffer(args.ref, &data, &len))) {
		error("%s: task %u input buffer: %s", __func__, out->gtaskid,
		      slurm_strerror(rc));
		return SLURM_SUCCESS;
	}

	if (!len)
		return SLURM_SUCCESS;

	/*
	 * conmgr does not call this again once the input is at eof and the
	 * callback consumed nothing, so whatever is left has to be emitted on
	 * the same call that first sees eof.
	 */
	(void) conmgr_con_get_status(args.ref, &status);
	out->eof = status.read_eof;

	/*
	 * Pass the bytes on to where the task's output was always going.
	 * Relaying is supplementary, so a stream slurmstepd had to intercept
	 * still has to reach the file the job asked for. Only a failure to
	 * queue the write is caught here. A write that fails later makes
	 * conmgr close the connection, which ends relaying of this stream, and
	 * the task's next write to it fails with EPIPE.
	 */
	if (out->tee_fd >= 0) {
		rc = conmgr_con_queue_write_data(args.ref, data, len);

		if (rc)
			error("%s: task %u output file write failed, it will be incomplete: %s",
			      __func__, out->gtaskid, slurm_strerror(rc));
	}

	/*
	 * The relay keeps its own buffer per source and turns it into records
	 * on its own thread, so every byte is consumed here rather than left
	 * for conmgr to present again.
	 */
	relay_io_g_src_append(out->src, data, len);

	if (out->eof)
		relay_io_g_src_eof(out->src);

	(void) conmgr_con_mark_consumed_input_buffer(args.ref, len);

	return SLURM_SUCCESS;
}

static int _relay_on_hangup(conmgr_callback_args_t args, conmgr_hangup_t hangup,
			    void *arg)
{
	/* Close the input too so that the task's next write fails with EPIPE */
	if (hangup == CONMGR_HANGUP_OUTPUT)
		return EPIPE;

	return SLURM_SUCCESS;
}

static void _relay_on_finish(conmgr_callback_args_t args, void *arg)
{
	struct relay_read_info *out = arg;

	xassert(out->magic == RELAY_OUT_MAGIC);

	/*
	 * conmgr can finish a connection without a last on_data() reporting
	 * eof, so this is what guarantees a trailing line with no newline is
	 * emitted rather than held for output that is never coming.
	 */
	relay_io_g_src_eof(out->src);

	_relay_destroy(&out);

	slurm_mutex_lock(&relay_cons_mutex);
	xassert(relay_cons > 0);
	relay_cons--;
	if (!relay_cons)
		slurm_cond_broadcast(&relay_cons_cond);
	slurm_mutex_unlock(&relay_cons_mutex);
}

/*
 * Replace a task's output file or client connection with a pipe that the
 * relay reads.
 *
 * Used for the streams a task would otherwise write straight to an opened
 * file, where slurmstepd never sees a byte. A pipe is put in the middle and
 * the bytes are copied on to that same file, so the relay gets a copy and the
 * file still gets every byte of the stream, in order.
 *
 * Each stream gets its own pipe and its own connection, so when stdout and
 * stderr name the same file the order the two interleave in it is now
 * whatever the two connections happen to be scheduled as, rather than the
 * order the task wrote them. The relay_io guide says so.
 *
 * conmgr owns the pipe rather than eio, and nothing is recorded in
 * task->out/err: those are walked by _free_outgoing_msg() and handed to
 * _route_msg_task_to_client(), which requires a task_read_info. Nor is
 * anything added to step->stdout_eio_objs or step->stderr_eio_objs, whose
 * counts are what srun is told to expect, and these streams never went to
 * srun.
 *
 * IN task - task being set up
 * IN type - SLURM_IO_STDOUT or SLURM_IO_STDERR
 * RET SLURM_SUCCESS or error
 */
static int _create_relay_tee(stepd_step_task_info_t *task, uint16_t type)
{
	struct relay_read_info *out = NULL;
	int pfd[2], tee_fd, rc;
	char *file = NULL;
	bool file_is_null = false;

	if (pipe(pfd) < 0) {
		error("%s: unable to relay task: pipe: %m", __func__);
		return SLURM_ERROR;
	}

	fd_set_close_on_exec(pfd[0]);
	fd_set_close_on_exec(pfd[1]);
	fd_set_nonblocking(pfd[0]);

	if (type == SLURM_IO_STDOUT) {
		tee_fd = task->stdout_fd;
		file = task->ofname;
	} else {
		tee_fd = task->stderr_fd;
		file = task->efname;
	}

	file_is_null = !xstrcmp(file, "/dev/null");

	out = _relay_create(task, type, (file_is_null ? -1 : tee_fd));

	/*
	 * Counted before the handover because conmgr starts the connection
	 * from inside conmgr_process_fd(): by the time it returns, a conmgr
	 * thread may already have finished it and decremented this. Put back
	 * on the failure path below, where no conmgr thread can be looking.
	 */
	slurm_mutex_lock(&relay_cons_mutex);
	relay_cons++;
	slurm_mutex_unlock(&relay_cons_mutex);

	/*
	 * One connection reads the pipe and writes the job's output file, so
	 * conmgr owns both ends of the copy. tee_fd of -1 means the output was
	 * going to be discarded, which conmgr accepts as a read only
	 * connection.
	 */
	rc = conmgr_process_fd(CON_TYPE_RAW, &conmgr_timeouts_disabled, pfd[0],
			       (file_is_null ? -1 : tee_fd), &relay_con_events,
			       CON_FLAG_NONE, NULL, 0, NULL, out);

	if (rc) {
		error("%s: unable to relay task %u: %s", __func__, task->gtid,
		      slurm_strerror(rc));

		slurm_mutex_lock(&relay_cons_mutex);
		relay_cons--;
		slurm_mutex_unlock(&relay_cons_mutex);

		/*
		 * tee_fd is left open on purpose. It is still the task's
		 * stdout_fd/stderr_fd, and the caller treats the error by
		 * falling back to writing that file directly, so closing it
		 * here would break the path the failure falls back to.
		 * Also leaving the tee_fd as non-blocking could crash some
		 * applications that are not expecting it.
		 */
		if ((tee_fd >= 0) && !file_is_null)
			fd_set_blocking(tee_fd);

		_relay_destroy(&out);
		(void) close(pfd[0]);
		(void) close(pfd[1]);
		return SLURM_ERROR;
	}

	if (file_is_null && (tee_fd != -1))
		close(tee_fd);

	if (type == SLURM_IO_STDERR) {
		task->stderr_fd = pfd[1];
		task->from_stderr = pfd[0];
	} else {
		task->stdout_fd = pfd[1];
		task->from_stdout = pfd[0];
	}

	return SLURM_SUCCESS;
}

/*
 * Create an eio_obj_t for handling a task's stdout or stderr traffic
 */
static eio_obj_t *_create_task_out_eio(int fd, uint16_t type,
				       stepd_step_task_info_t *task, bool relay)
{
	struct task_read_info *out = xmalloc(sizeof(*out));
	eio_obj_t *eio = NULL;

	out->magic = TASK_OUT_MAGIC;
	out->type = type;
	out->gtaskid = task->gtid;
	out->ltaskid = task->id;
	out->buf = cbuf_create(SLURM_IO_MAX_MSG_LEN * 4, false);
	out->eof = false;
	out->eof_msg_sent = false;

	/*
	 * slurmstepd already reads this stream on its way to a file or to
	 * srun, so relaying only has to watch it go past. Nothing is diverted
	 * and the destination does not change.
	 */
	if (relay)
		out->relay = _relay_src_create(task, type);

	eio = eio_obj_create(fd, &task_read_ops, (void *)out);

	return eio;
}

static bool
_task_readable(eio_obj_t *obj)
{
	struct task_read_info *out = obj->arg;

	debug5("Called _task_readable, task %d, %s", out->gtaskid,
	       out->type == SLURM_IO_STDOUT ? "STDOUT" : "STDERR");

	if (out->eof_msg_sent) {
		debug5("  false, eof message sent");
		return false;
	}
	if (cbuf_free(out->buf) > 0) {
		debug5("  cbuf_free = %d", cbuf_free(out->buf));
		return true;
	}

	debug5("  false");
	return false;
}

/*
 * Read output (stdout or stderr) from a task into a cbuf.  The cbuf
 * allows whole lines to be packed into messages if line buffering
 * is requested.
 */
static int _task_read(eio_obj_t *obj, list_t *objs)
{
	struct task_read_info *out = obj->arg;
	int len;
	int rc = -1;

	xassert(out->magic == TASK_OUT_MAGIC);

	debug4("Entering _task_read for obj %zx", (size_t)obj);
	len = cbuf_free(out->buf);
	if (len > 0 && !out->eof) {
again:
		if ((rc = cbuf_write_from_fd(out->buf, obj->fd, len, NULL))
		    < 0) {
			if (errno == EINTR)
				goto again;
			if ((errno == EAGAIN) || (errno == EWOULDBLOCK)) {
				debug5("_task_read returned EAGAIN");
				return SLURM_SUCCESS;
			}
			debug5("  error in _task_read: %m");
		}
		if (rc <= 0) {  /* got eof */
			debug5("  got eof on task");
			out->eof = true;
		}
	}

	debug5("************************ %d bytes read from task %s", rc,
	       out->type == SLURM_IO_STDOUT ? "STDOUT" : "STDERR");

	/*
	 * Put the message in client outgoing queues
	 */
	_route_msg_task_to_client(obj);

	/*
	 * Send the eof message
	 */
	if (cbuf_used(out->buf) == 0 && out->eof && !out->eof_msg_sent) {
		_send_eof_msg(out);
	}

	return SLURM_SUCCESS;
}

/**********************************************************************
 * Pseudo terminal functions
 **********************************************************************/
#ifdef HAVE_PTY_H
static void *_window_manager(void *arg)
{
	struct window_info *win_info = (struct window_info *) arg;
	pty_winsz_t winsz;
	ssize_t len;
	struct winsize ws = { 0 };
	struct pollfd ufds;
	char buf[4];

	ufds.fd = conn_g_get_fd(win_info->conn);
	ufds.events = POLLIN;

	while (1) {
		if (poll(&ufds, 1, -1) <= 0) {
			if (errno == EINTR)
				continue;
			error("poll(pty): %m");
			break;
		}
		if (!(ufds.revents & POLLIN)) {
			/* ((ufds.revents & POLLHUP) ||
			 *  (ufds.revents & POLLERR)) */
			break;
		}
		len = slurm_read_stream(win_info->conn, buf, 4);
		if ((len == -1) && ((errno == EINTR) || (errno == EAGAIN)))
			continue;
		if (len < 4) {
			/*
			 * A plain socket EOF (ZERO_BYTES_SENT) or a TLS
			 * close_notify (SHUTDOWN_ERROR) just means the client
			 * closed the pty window connection; not an error.
			 */
			if ((errno != SLURM_PROTOCOL_SOCKET_ZERO_BYTES_SENT) &&
			    (errno != SLURM_COMMUNICATIONS_SHUTDOWN_ERROR)) {
				error("%s: read window size error: %m",
				      __func__);
			}
			break;
		}
		memcpy(&winsz.cols, buf, 2);
		memcpy(&winsz.rows, buf+2, 2);
		ws.ws_col = ntohs(winsz.cols);
		ws.ws_row = ntohs(winsz.rows);
		debug("new pty size %u:%u", ws.ws_row, ws.ws_col);
		if (ioctl(win_info->task->to_stdin, TIOCSWINSZ, &ws))
			error("ioctl(TIOCSWINSZ): %s", strerror(errno));
		if (kill(win_info->task->pid, SIGWINCH)) {
			if (errno == ESRCH)
				break;
			error("kill(%d, SIGWINCH): %m",
				(int)win_info->task->pid);
		}
	}

	(void) conn_blocking_g_shutdown(win_info->conn);
	conn_g_destroy(win_info->conn, true);
	xfree(win_info);

	return NULL;
}

static void _spawn_window_manager(stepd_step_task_info_t *task)
{
	conn_t *conn = NULL;
	char *tls_cert = NULL;
	char *host, *port, *rows, *cols;
	slurm_addr_t pty_addr;
	uint16_t port_u;
	struct window_info *win_info;

#if 0
	/* NOTE: SLURM_LAUNCH_NODE_IPADDR is not available at this point */
	if (!(ip_addr = getenvp(step->env, "SLURM_LAUNCH_NODE_IPADDR"))) {
		error("SLURM_LAUNCH_NODE_IPADDR env var not set");
		return;
	}
#endif
	if (!(host = getenvp(step->env, "SLURM_SRUN_COMM_HOST"))) {
		error("SLURM_SRUN_COMM_HOST env var not set");
		return;
	}
	if (!(port = getenvp(step->env, "SLURM_PTY_PORT"))) {
		error("SLURM_PTY_PORT env var not set");
		return;
	}
	if (!(cols = getenvp(step->env, "SLURM_PTY_WIN_COL")))
		error("SLURM_PTY_WIN_COL env var not set");
	if (!(rows = getenvp(step->env, "SLURM_PTY_WIN_ROW")))
		error("SLURM_PTY_WIN_ROW env var not set");

	if (rows && cols) {
		struct winsize ws = { 0 };
		ws.ws_col = atoi(cols);
		ws.ws_row = atoi(rows);
		debug("init pty size %u:%u", ws.ws_row, ws.ws_col);
		if (ioctl(task->to_stdin, TIOCSWINSZ, &ws))
			error("ioctl(TIOCSWINSZ): %s", strerror(errno));
	}

	port_u = atoi(port);
	slurm_set_addr(&pty_addr, port_u, host);

	if (conn_tls_enabled()) {
		srun_info_t *srun = list_peek(step->sruns);
		if (srun)
			tls_cert = srun->tls_cert;
	}

	if (!(conn = slurm_open_msg_conn(&pty_addr, tls_cert))) {
		error("slurm_open_stream(pty_conn) %s,%u: %m",
			host, port_u);
		return;
	}

	win_info = xmalloc(sizeof(struct window_info));
	win_info->task   = task;
	win_info->conn = conn;
	slurm_thread_create_detached(NULL, _window_manager, win_info);
}
#endif

/**********************************************************************
 * General functions
 **********************************************************************/

/*
 * This function sets the close-on-exec flag on all opened file descriptors.
 * io_dup_stdio will remove the close-on-exec flags for just one task's
 * file descriptors.
 */
static int _init_task_stdio_fds(stepd_step_task_info_t *task)
{
	int file_flags = io_get_file_flags();

	/*
	 *  Initialize stdin
	 */
#ifdef HAVE_PTY_H
	if (step->flags & LAUNCH_PTY) {
		/* All of the stdin fails unless EVERY
		 * task gets an eio object for stdin.
		 * Its not clear why that is. */
		if (task->gtid == 0) {
			debug("  stdin uses a pty object");
#if HAVE_SETRESUID
			/*
			 *  openpty(3) calls grantpt(3), which sets
			 *   the owner of the pty device to the *real*
			 *   uid of the caller. Because of this, we must
			 *   change our uid temporarily to that of the
			 *   user (now the effective uid). We have to
			 *   use setresuid(2) so that we keep a saved uid
			 *   of root, and can regain previous permissions
			 *   after the call to openpty.
			 */
			if (setresuid(geteuid(), geteuid(), 0) < 0)
				error ("pre openpty: setresuid: %m");
#endif
			if (openpty(&task->to_stdin, &task->stdin_fd,
				    NULL, NULL, NULL) < 0) {
				error("stdin openpty: %m");
				return SLURM_ERROR;
			}
#if HAVE_SETRESUID
			if (setresuid(0, getuid(), 0) < 0)
				error ("post openpty: setresuid: %m");
#endif
			fd_set_close_on_exec(task->stdin_fd);
			fd_set_close_on_exec(task->to_stdin);
			fd_set_nonblocking(task->to_stdin);
			_spawn_window_manager(task);
			task->in = _create_task_in_eio(task->to_stdin);
			eio_new_initial_obj(step->eio, (void *)task->in);
		} else {
			xfree(task->ifname);
			task->ifname = xstrdup("/dev/null");
			task->stdin_fd = open("/dev/null", O_RDWR | O_CLOEXEC);
			if (task->stdin_fd < 0) {
				error("Unable to open /dev/null: %m");
				return SLURM_ERROR;
			}
			task->to_stdin = dup(task->stdin_fd);
			fd_set_nonblocking(task->to_stdin);
			task->in = _create_task_in_eio(task->to_stdin);
			eio_new_initial_obj(step->eio, (void *)task->in);
		}
	} else if (task->ifname != NULL) {
#else
	if (task->ifname != NULL) {
#endif
		int count = 0;
		/* open file on task's stdin */
		debug5("  stdin file name = %s", task->ifname);
		do {
			if ((task->stdin_fd = open(task->ifname,
						   (O_RDONLY | O_CLOEXEC)))
									!= -1)
				break;

			/* "Retry-able" errors. */
			if (errno == EINTR) {
				debug("%s: Could not open stdin file '%s': '%s'. Attempt [%d/%d], retrying.",
				      __func__,
				      task->ifname,
				      strerror(errno),
				      (count + 1),
				      STDIO_FILE_RETRIES);
				count++;
				continue;
			}

			/* Non-"retryable" errors. */
			break;

		} while (count < STDIO_FILE_RETRIES);
		if (task->stdin_fd == -1) {
			error("Could not open stdin file %s: %m", task->ifname);
			return SLURM_ERROR;
		}
		task->to_stdin = -1;  /* not used */
	} else {
		/* create pipe and eio object */
		int pin[2];

		debug5("  stdin uses an eio object");
		if (pipe2(pin, O_CLOEXEC) < 0) {
			error("stdin pipe: %m");
			return SLURM_ERROR;
		}
		task->stdin_fd = pin[0];
		task->to_stdin = pin[1];
		fd_set_nonblocking(task->to_stdin);
		task->in = _create_task_in_eio(task->to_stdin);
		eio_new_initial_obj(step->eio, (void *)task->in);
	}

	/*
	 *  Initialize stdout
	 */
#ifdef HAVE_PTY_H
	if (step->flags & LAUNCH_PTY) {
		if (task->gtid == 0) {
			task->stdout_fd = dup(task->stdin_fd);
			fd_set_close_on_exec(task->stdout_fd);
			task->from_stdout = dup(task->to_stdin);
			fd_set_close_on_exec(task->from_stdout);
			fd_set_nonblocking(task->from_stdout);
			task->out = _create_task_out_eio(task->from_stdout,
							 SLURM_IO_STDOUT, task,
							 step->relay_io);
			list_append(step->stdout_eio_objs, (void *)task->out);
			eio_new_initial_obj(step->eio, (void *)task->out);
		} else {
			xfree(task->ofname);
			task->ofname = xstrdup("/dev/null");
			if (!step->relay_io ||
			    _create_relay_tee(task, SLURM_IO_STDOUT)) {
				task->stdout_fd =
					open("/dev/null", O_RDWR, O_CLOEXEC);
				task->from_stdout = -1; /* not used */
			}
		}
	} else if ((task->ofname != NULL) &&
		   (((step->flags & LAUNCH_LABEL_IO) == 0) ||
		    (xstrcmp(task->ofname, "/dev/null") == 0))) {
#else
	if (task->ofname != NULL &&
	    (((step->flags & LAUNCH_LABEL_IO) == 0) ||
	     xstrcmp(task->ofname, "/dev/null") == 0)) {
#endif
		int count = 0, mkdir_rc;
		bool tried_mkdir = false;
		/* open file on task's stdout */
		debug5("  stdout file name = %s", task->ofname);
		do {
			if ((task->stdout_fd = open(task->ofname,
						    file_flags | O_CLOEXEC,
						    0666)) != -1)
				break;

			/* "Retry-able" errors. */
			if (errno == EINTR) {
				debug("%s: Could not open stdout file '%s': '%s'. Attempt [%d/%d], retrying.",
				      __func__,
				      task->ofname,
				      strerror(count + 1),
				      (count + 1),
				      STDIO_FILE_RETRIES);
				count++;
				continue;
			}

			if (errno == ENOENT && !tried_mkdir) {
				mkdir_rc = mkdirpath(task->ofname, 0777, false);
				tried_mkdir = true;
				if (mkdir_rc == SLURM_SUCCESS) {
					debug("%s: Could not open stdout file '%s': '%s'. Retrying after successful path creation.",
					      __func__,
					      task->ofname,
					      strerror(ENOENT));
					continue;
				} else {
					error("%s: Could not open stdout file '%s': '%s'. Recursive path creation failed: '%s'.",
					      __func__,
					      task->ofname,
					      strerror(ENOENT),
					      strerror(mkdir_rc));
					return SLURM_ERROR;
				}
			}

			/* Non-"retryable" errors. */
			break;

		} while (count < STDIO_FILE_RETRIES);
		if (task->stdout_fd == -1) {
			error("Could not open stdout file %s: %m",
			      task->ofname);
			return SLURM_ERROR;
		}

		if (!step->relay_io || _create_relay_tee(task, SLURM_IO_STDOUT))
			task->from_stdout = -1; /* not used */

	} else {
		/* create pipe and eio object */
		int pout[2];
#if HAVE_PTY_H
		struct termios tio;
		if (!(step->flags & LAUNCH_BUFFERED_IO)) {
#if HAVE_SETRESUID
			if (setresuid(geteuid(), geteuid(), 0) < 0)
				error("%s: %u setresuid() %m",
				      __func__, geteuid());
#endif
			if (openpty(pout, pout + 1, NULL, NULL, NULL) < 0) {
				error("%s: stdout openpty: %m", __func__);
				return SLURM_ERROR;
			}
			memset(&tio, 0, sizeof(tio));
			if (tcgetattr(pout[1], &tio) == 0) {
				tio.c_oflag &= ~OPOST;
				if (tcsetattr(pout[1], 0, &tio) != 0)
					error("%s: tcsetattr: %m", __func__);
			}
#if HAVE_SETRESUID
			if (setresuid(0, getuid(), 0) < 0)
				error("%s 0 setresuid() %m", __func__);
#endif
		} else {
			debug5("  stdout uses an eio object");
			if (pipe(pout) < 0) {
				error("stdout pipe: %m");
				return SLURM_ERROR;
			}
		}
#else
		debug5("  stdout uses an eio object");
		if (pipe(pout) < 0) {
			error("stdout pipe: %m");
			return SLURM_ERROR;
		}
#endif
		task->stdout_fd = pout[1];
		fd_set_close_on_exec(task->stdout_fd);
		task->from_stdout = pout[0];
		fd_set_close_on_exec(task->from_stdout);
		fd_set_nonblocking(task->from_stdout);
		task->out =
			_create_task_out_eio(task->from_stdout, SLURM_IO_STDOUT,
					     task, step->relay_io);
		list_append(step->stdout_eio_objs, (void *)task->out);
		eio_new_initial_obj(step->eio, (void *)task->out);
	}

	/*
	 *  Initialize stderr
	 */
#ifdef HAVE_PTY_H
	if (step->flags & LAUNCH_PTY) {
		if (task->gtid == 0) {
			/* Make a file descriptor for the task to write to, but
			   don't make a separate one read from, because in pty
			   mode we can't distinguish between stdout and stderr
			   coming from the remote shell.  Both streams from the
			   shell will go to task->stdout_fd, which is okay in
			   pty mode because any output routed through the stepd
			   will be displayed. */
			task->stderr_fd = dup(task->stdin_fd);
			fd_set_close_on_exec(task->stderr_fd);
			task->from_stderr = -1;
		} else {
			xfree(task->efname);
			task->efname = xstrdup("/dev/null");
			if (!step->relay_io ||
			    _create_relay_tee(task, SLURM_IO_STDERR)) {
				task->stderr_fd =
					open("/dev/null", O_RDWR | O_CLOEXEC);
				task->from_stderr = -1; /* not used */
			}
		}

	} else if ((task->efname != NULL) &&
		   (((step->flags & LAUNCH_LABEL_IO) == 0) ||
		    (xstrcmp(task->efname, "/dev/null") == 0))) {
#else
	if ((task->efname != NULL) &&
	    (((step->flags & LAUNCH_LABEL_IO) == 0) ||
	     (xstrcmp(task->efname, "/dev/null") == 0))) {
#endif
		int count = 0, mkdir_rc;
		bool tried_mkdir = false;
		/* open file on task's stdout */
		debug5("  stderr file name = %s", task->efname);
		do {
			if ((task->stderr_fd = open(task->efname,
						    file_flags | O_CLOEXEC,
						    0666)) != -1)
				break;

			/* "Retry-able" errors. */
			if (errno == EINTR) {
				debug("%s: Could not open stderr file '%s': '%s'. Attempt [%d/%d], retrying.",
				      __func__,
				      task->efname,
				      strerror(errno),
				      (count + 1),
				      STDIO_FILE_RETRIES);
				count++;
				continue;
			}

			if (errno == ENOENT && !tried_mkdir) {
				mkdir_rc = mkdirpath(task->efname, 0777, false);
				tried_mkdir = true;
				if (mkdir_rc == SLURM_SUCCESS) {
					debug("%s: Could not open stderr file '%s': '%s'. Retrying after successful path creation.",
					      __func__,
					      task->efname,
					      strerror(ENOENT));
					continue;
				} else {
					error("%s: Could not open stderr file '%s': '%s'. Recursive path creation failed: '%s'.",
					      __func__,
					      task->efname,
					      strerror(ENOENT),
					      strerror(mkdir_rc));
					return SLURM_ERROR;
				}
			}

			/* Non-"retryable" errors. */
			break;

		} while (count < STDIO_FILE_RETRIES);
		if (task->stderr_fd == -1) {
			error("Could not open stderr file %s: %m",
			      task->efname);
			return SLURM_ERROR;
		}

		if (!step->relay_io || _create_relay_tee(task, SLURM_IO_STDERR))
			task->from_stderr = -1; /* not used */
	} else {
		/* create pipe and eio object */
		int perr[2];
		debug5("  stderr uses an eio object");
		if (pipe(perr) < 0) {
			error("stderr pipe: %m");
			return SLURM_ERROR;
		}
		task->stderr_fd = perr[1];
		fd_set_close_on_exec(task->stderr_fd);
		task->from_stderr = perr[0];
		fd_set_close_on_exec(task->from_stderr);
		fd_set_nonblocking(task->from_stderr);
		task->err =
			_create_task_out_eio(task->from_stderr, SLURM_IO_STDERR,
					     task, step->relay_io);
		list_append(step->stderr_eio_objs, (void *)task->err);
		eio_new_initial_obj(step->eio, (void *)task->err);
	}

	return SLURM_SUCCESS;
}

extern int io_init_tasks_stdio(void)
{
	int i, rc = SLURM_SUCCESS, tmprc;

	for (i = 0; i < step->node_tasks; i++) {
		tmprc = _init_task_stdio_fds(step->task[i]);
		if (tmprc != SLURM_SUCCESS)
			rc = tmprc;
	}

	return rc;
}

extern void io_thread_start(void)
{
	slurm_mutex_lock(&step->io_mutex);
	slurm_thread_create_detached(NULL, _io_thr, NULL);
	step->io_running = true;
	slurm_mutex_unlock(&step->io_mutex);
}

static void _shrink_msg_cache(list_t *cache)
{
	struct io_buf *msg;
	int over = 0;
	int count;
	int i;

	count = list_count(cache);
	if (count > STDIO_MAX_MSG_CACHE)
		over = count - STDIO_MAX_MSG_CACHE;

	for (i = 0; i < over; i++) {
		msg = list_dequeue(cache);
		/* FIXME - following call MIGHT lead to too much recursion */
		_free_outgoing_msg(msg);
	}
}

static int _send_connection_okay_response(void)
{
	eio_obj_t *eio;
	list_itr_t *clients;
	struct io_buf *msg;
	struct client_io_info *client;

	msg = _build_connection_okay_message();
	if (!msg) {
		error(  "Could not send connection okay message because of "
			"lack of buffer space.");
		return SLURM_ERROR;
	}

	clients = list_iterator_create(step->clients);
	while ((eio = list_next(clients))) {
		client = eio->arg;
		if (client->out_eof || client->is_local_file)
			continue;

		debug5("Sent connection okay message");
		xassert(client->magic == CLIENT_IO_MAGIC);
		list_enqueue(client->msg_queue, msg);
		msg->ref_count++;
	}
	list_iterator_destroy(clients);

	return SLURM_SUCCESS;
}

static struct io_buf *_build_connection_okay_message(void)
{
	struct io_buf *msg;
	buf_t *packbuf;
	io_hdr_t header;

	if (_outgoing_buf_free()) {
		msg = list_dequeue(step->free_outgoing);
	} else {
		return NULL;
	}

	header.type = SLURM_IO_CONNECTION_TEST;
	header.ltaskid = 0;  /* Unused */
	header.gtaskid = 0;  /* Unused */
	header.length = 0;

	packbuf = create_buf(msg->data, IO_HDR_PACKET_BYTES);
	if (!packbuf) {
		fatal("Failure to allocate memory for a message header");
		return msg;	/* Fix for CLANG false positive error */
	}
	io_hdr_pack(&header, packbuf);
	msg->length = IO_HDR_PACKET_BYTES;
	msg->ref_count = 0; /* make certain it is initialized */

	/* free packbuf, but not the memory to which it points */
	packbuf->head = NULL;	/* CLANG false positive bug here */
	FREE_NULL_BUFFER(packbuf);

	return msg;
}



static void
_route_msg_task_to_client(eio_obj_t *obj)
{
	struct task_read_info *out = obj->arg;
	struct client_io_info *client;
	struct io_buf *msg = NULL;
	eio_obj_t *eio;
	list_itr_t *clients;

	/*
	 * Reached by walking task->out/err, so neither may ever hold anything
	 * but a task_read_info. A stream slurmstepd had to intercept in order
	 * to relay it is owned by conmgr and never recorded there.
	 */
	xassert(out->magic == TASK_OUT_MAGIC);

	/* Pack task output into messages for transfer to a client */
	while ((cbuf_used(out->buf) > 0) && _outgoing_buf_free()) {
		debug5("cbuf_used = %d", cbuf_used(out->buf));
		msg = _task_build_message(out, out->buf);
		if (msg == NULL)
			return;

		/* Add message to the msg_queue of all clients */
		clients = list_iterator_create(step->clients);
		while ((eio = list_next(clients))) {
			client = eio->arg;
			if (client->out_eof == true)
				continue;

			/* Some clients only take certain I/O streams */
			if (out->type==SLURM_IO_STDOUT) {
				if (client->ltaskid_stdout != -1 &&
				    client->ltaskid_stdout != out->ltaskid)
					continue;
			}
			if (out->type==SLURM_IO_STDERR) {
				if (client->ltaskid_stderr != -1 &&
				    client->ltaskid_stderr != out->ltaskid)
					continue;
			}

			debug5("======================== Enqueued message");
			xassert(client->magic == CLIENT_IO_MAGIC);
			list_enqueue(client->msg_queue, msg);
			msg->ref_count++;
		}
		list_iterator_destroy(clients);

		/* Update the outgoing message cache */
		list_enqueue(step->outgoing_cache, msg);
		msg->ref_count++;
		_shrink_msg_cache(step->outgoing_cache);
	}
}

static void _free_incoming_msg(struct io_buf *msg)
{
	msg->ref_count--;
	if (msg->ref_count == 0) {
		/* Put the message back on the free list */
		list_enqueue(step->free_incoming, msg);

		/* Kick the event IO engine */
		eio_signal_wakeup(step->eio);
	}
}

static void _free_outgoing_msg(struct io_buf *msg)
{
	int i;

	msg->ref_count--;
	if (msg->ref_count == 0) {
		/* Put the message back on the free list */
		list_enqueue(step->free_outgoing, msg);

		/* Try packing messages from tasks' output cbufs */
		if (step->task == NULL)
			return;
		for (i = 0; i < step->node_tasks; i++) {
			if (step->task[i]->err != NULL) {
				_route_msg_task_to_client(step->task[i]->err);
				if (!_outgoing_buf_free())
					break;
			}
			if (step->task[i]->out != NULL) {
				_route_msg_task_to_client(step->task[i]->out);
				if (!_outgoing_buf_free())
					break;
			}
		}
		/* Kick the event IO engine */
		eio_signal_wakeup(step->eio);
	}
}

static void _free_all_outgoing_msgs(list_t *msg_queue)
{
	list_itr_t *msgs;
	struct io_buf *msg;

	msgs = list_iterator_create(msg_queue);
	while((msg = list_next(msgs))) {
		_free_outgoing_msg(msg);
	}
	list_iterator_destroy(msgs);
}

/* Close I/O file descriptors created by slurmstepd. The connections have
 * all been moved to the spawned tasks stdin/out/err file descriptors. */
extern void io_close_task_fds(void)
{
	int i;

	for (i = 0; i < step->node_tasks; i++) {
		close(step->task[i]->stdin_fd);
		close(step->task[i]->stdout_fd);
		close(step->task[i]->stderr_fd);
	}
}

extern void io_close_all(void)
{
	int devnull;
#if 0
	int i;
	for (i = 0; i < step->node_tasks; i++)
		_io_finalize(step->task[i]);
#endif

	/* No more debug info will be received by client after this point
	 */
	debug("Closing debug channel");

	/*
	 * Send stderr to /dev/null since debug channel is closing
	 *  and log facility may still try to write to stderr.
	 */
	if ((devnull = open("/dev/null", O_RDWR)) < 0) {
		error("Could not open /dev/null: %m");
	} else {
		if (dup2(devnull, STDERR_FILENO) < 0)
			error("Unable to dup /dev/null onto stderr");
		(void) close(devnull);
	}

	/* Signal IO thread to close appropriate
	 * client connections
	 */
	eio_signal_shutdown(step->eio);
}

/*
 * Release the state relayed streams carry.
 *
 * Called once the io thread has finished, because both shapes are reachable
 * from it. eio_obj_destroy() frees the object but never obj->arg, so the
 * relay state has to be released here.
 */
extern bool io_relay_fini(void)
{
	timespec_t budget = { .tv_sec = RELAY_CON_DRAIN_SECS };
	timespec_t deadline = timespec_add(timespec_now(), budget);
	bool drained;

	if (step && step->task) {
		/* Free the eio object relay args since io thread is gone */
		for (uint32_t i = 0; i < step->node_tasks; i++) {
			stepd_step_task_info_t *task = step->task[i];

			if (!task)
				continue;

			if (task->out) {
				struct task_read_info *out = task->out->arg;

				if (out && (out->magic == TASK_OUT_MAGIC))
					relay_io_g_src_destroy(&out->relay);
			}
			if (task->err) {
				struct task_read_info *err = task->err->arg;

				if (err && (err->magic == TASK_OUT_MAGIC))
					relay_io_g_src_destroy(&err->relay);
			}
		}
	}

	/*
	 * A relayed pipe is owned by conmgr, not by the eio thread, so waiting
	 * for the step's io is not enough: its on_finish() is what releases
	 * the source, and it runs on a conmgr thread. Freeing the sources out
	 * from under a connection that is still reading would leave it
	 * appending into memory that had been handed back.
	 */
	slurm_mutex_lock(&relay_cons_mutex);
	while (relay_cons > 0) {
		if (timespec_is_after(timespec_now(), deadline))
			break;

		slurm_cond_timedwait(&relay_cons_cond, &relay_cons_mutex,
				     &deadline);
	}
	drained = !relay_cons;
	slurm_mutex_unlock(&relay_cons_mutex);

	if (!drained) {
		error("%s: a relayed stream did not finish, not unloading relay_io",
		      __func__);
		return false;
	}

	return true;
}

extern void io_close_local_fds(void)
{
	list_itr_t *clients;
	eio_obj_t *eio;
	int rc;
	struct client_io_info *client;

	if (step == NULL || step->clients == NULL)
		return;

	clients = list_iterator_create(step->clients);
	while((eio = list_next(clients))) {
		client = eio->arg;
		if (client->is_local_file) {
			if (eio->fd >= 0) {
				do {
					rc = close(eio->fd);
				} while (rc == -1 && errno == EINTR);
				eio->fd = -1;
			}
		}
	}
	list_iterator_destroy(clients);
}

static void *_io_thr(void *ignored)
{
	int rc;

	debug("IO handler started pid=%lu", (unsigned long) getpid());
	rc = eio_handle_mainloop(step->eio);
	debug("IO handler exited, rc=%d", rc);
	slurm_mutex_lock(&step->io_mutex);
	step->io_running = false;
	slurm_cond_broadcast(&step->io_cond);
	slurm_mutex_unlock(&step->io_mutex);
	return (void *)1;
}

/*
 *  Add a client to the step's client list that will write stdout and/or
 *  stderr from the slurmstepd.  The slurmstepd handles the write when
 *  a file is created per node or per task, and the output needs to be
 *  modified in some way, like labelling lines with the task number.
 */
extern int io_create_local_client(const char *filename, int file_flags,
				  bool labelio, int stdout_tasks,
				  int stderr_tasks)
{
	int fd = -1;
	struct client_io_info *client;
	eio_obj_t *obj;
	int tmp;

	fd = open(filename, file_flags | O_CLOEXEC, 0666);
	if (fd == -1) {
		return ESLURMD_IO_ERROR;
	}

	/* Now set up the eio object */
	client = xmalloc(sizeof(*client));
	client->magic = CLIENT_IO_MAGIC;
	client->msg_queue = list_create(NULL); /* FIXME - destructor */

	client->ltaskid_stdout = stdout_tasks;
	client->ltaskid_stderr = stderr_tasks;
	client->labelio = labelio;
	client->is_local_file = true;

	client->taskid_width = 1;
	tmp = step->node_tasks - 1;
	while ((tmp /= 10) > 0)
		client->taskid_width++;


	obj = eio_obj_create(fd, &local_file_ops, (void *)client);
	list_append(step->clients, (void *)obj);
	eio_new_initial_obj(step->eio, (void *)obj);
	debug5("Now handling %d IO Client object(s)", list_count(step->clients));

	return SLURM_SUCCESS;
}

/*
 * Create the initial TCP connection back to a waiting client (e.g. srun).
 *
 * Since this is the first client connection and the IO engine has not
 * yet started, we initialize the msg_queue as an empty list and
 * directly add the eio_obj_t to the eio handle with eio_new_initial_obj.
 *
 * We assume that if the port is zero the client does not wish us to connect
 * an IO stream.
 */
extern int io_initial_client_connect(srun_info_t *srun, int stdout_tasks,
				     int stderr_tasks)
{
	int sock = -1;
	struct client_io_info *client;
	eio_obj_t *obj;
	conn_t *conn = NULL;

	debug4 ("adding IO connection (logical node rank %d)", step->nodeid);

	if (!slurm_addr_is_unspec(&srun->ioaddr)) {
		if (slurm_get_port(&srun->ioaddr) == 0) {
			debug3("No IO connection requested");
			return SLURM_SUCCESS;
		}
		debug4("connecting IO back to %pA", &srun->ioaddr);
	}

	if (!(conn = slurm_open_msg_conn(&srun->ioaddr, srun->tls_cert))) {
		error("connect io: %m");
		/* XXX retry or silently fail?
		 *     fail for now.
		 */
		return SLURM_ERROR;
	}

	sock = conn_g_get_fd(conn);

	fd_set_blocking(sock);  /* just in case... */
	_send_io_init_msg(sock, conn, srun, true);

	debug5("  back from _send_io_init_msg");
	fd_set_nonblocking(sock);

	/* Now set up the eio object */
	client = xmalloc(sizeof(*client));
	client->magic = CLIENT_IO_MAGIC;
	client->msg_queue = list_create(NULL); /* FIXME - destructor */

	client->ltaskid_stdout = stdout_tasks;
	client->ltaskid_stderr = stderr_tasks;
	client->labelio = false;
	client->taskid_width = 0;
	client->is_local_file = false;

	obj = eio_obj_create(sock, &client_ops, (void *)client);
	obj->conn = conn;
	list_append(step->clients, (void *)obj);
	eio_new_initial_obj(step->eio, (void *)obj);
	debug5("Now handling %d IO Client object(s)",
	       list_count(step->clients));

	return SLURM_SUCCESS;
}

/*
 * Initiate a TCP connection back to a waiting client (e.g. srun).
 *
 * Create a new eio client object and wake up the eio engine so that
 * it can see the new object.
 */
extern int io_client_connect(srun_info_t *srun)
{
	int sock = -1;
	struct client_io_info *client;
	eio_obj_t *obj;
	conn_t *conn = NULL;

	debug4 ("adding IO connection (logical node rank %d)", step->nodeid);

	if (!slurm_addr_is_unspec(&srun->ioaddr)) {
		debug4("connecting IO back to %pA", &srun->ioaddr);
	}

	if (!(conn = slurm_open_msg_conn(&srun->ioaddr, srun->tls_cert))) {
		error("connect io: %m");
		/* XXX retry or silently fail?
		 *     fail for now.
		 */
		return SLURM_ERROR;
	}

	sock = conn_g_get_fd(conn);

	fd_set_blocking(sock);  /* just in case... */
	_send_io_init_msg(sock, conn, srun, false);

	debug5("  back from _send_io_init_msg");
	fd_set_nonblocking(sock);

	/* Now set up the eio object */
	client = xmalloc(sizeof(*client));
	client->magic = CLIENT_IO_MAGIC;
	client->msg_queue = NULL; /* initialized in _client_writable */

	client->ltaskid_stdout = -1;     /* accept from all tasks */
	client->ltaskid_stderr = -1;     /* accept from all tasks */
	client->labelio = false;
	client->taskid_width = 0;
	client->is_local_file = false;
	client->srun = srun;

	/* client object adds itself to step->clients in _client_writable */

	obj = eio_obj_create(sock, &client_ops, (void *)client);
	obj->conn = conn;
	eio_new_obj(step->eio, (void *)obj);

	debug5("New IO Client object added");

	return SLURM_SUCCESS;
}

static int _send_io_init_msg(int sock, conn_t *conn, srun_info_t *srun,
			     bool init)
{
	io_init_msg_t msg;

	/* Remove when 26.05 is no longer supported */
	if (srun->protocol_version >= SLURM_26_11_PROTOCOL_VERSION)
		msg.io_key = xstrdup(srun->key_hash);
	else
		msg.io_key = xstrdup(srun->key);
	msg.nodeid = step->nodeid;
	msg.version = srun->protocol_version;

	/*
	 * The initial message does not need the node_offset it is needed for
	 * sattach
	 */
	if (!init && (step->step_id.step_het_comp != NO_VAL))
		msg.nodeid += step->het_job_node_offset;

	if (step->stdout_eio_objs == NULL)
		msg.stdout_objs = 0;
	else
		msg.stdout_objs = list_count(step->stdout_eio_objs);
	if (step->stderr_eio_objs == NULL)
		msg.stderr_objs = 0;
	else
		msg.stderr_objs = list_count(step->stderr_eio_objs);

	if (io_init_msg_write_to_fd(sock, conn, &msg) != SLURM_SUCCESS) {
		error("Couldn't sent slurm_io_init_msg");
		xfree(msg.io_key);
		return SLURM_ERROR;
	}

	xfree(msg.io_key);

	return SLURM_SUCCESS;
}

/*
 * dup the appropriate file descriptors onto the task's
 * stdin, stdout, and stderr.
 *
 * Close the server's end of the stdio pipes.
 */
int
io_dup_stdio(stepd_step_task_info_t *t)
{
	if (dup2(t->stdin_fd, STDIN_FILENO  ) < 0) {
		error("dup2(stdin): %m");
		return SLURM_ERROR;
	}
	fd_set_noclose_on_exec(STDIN_FILENO);

	if (dup2(t->stdout_fd, STDOUT_FILENO) < 0) {
		error("dup2(stdout): %m");
		return SLURM_ERROR;
	}
	fd_set_noclose_on_exec(STDOUT_FILENO);

	if (dup2(t->stderr_fd, STDERR_FILENO) < 0) {
		error("dup2(stderr): %m");
		return SLURM_ERROR;
	}
	fd_set_noclose_on_exec(STDERR_FILENO);

	return SLURM_SUCCESS;
}

static void
_send_eof_msg(struct task_read_info *out)
{
	struct client_io_info *client;
	struct io_buf *msg = NULL;
	eio_obj_t *eio;
	list_itr_t *clients;
	io_hdr_t header;
	buf_t *packbuf;

	debug4("Entering _send_eof_msg");
	out->eof_msg_sent = true;

	if (_outgoing_buf_free()) {
		msg = list_dequeue(step->free_outgoing);
	} else {
		/* eof message must be allowed to allocate new memory
		   because _task_readable() will return "true" until
		   the eof message is enqueued.  For instance, if
		   a poll returns POLLHUP on the incoming task pipe,
		   put there are no outgoing message buffers available,
		   the slurmstepd will start spinning. */
		msg = _alloc_io_buf();
	}

	header.type = out->type;
	header.ltaskid = out->ltaskid;
	header.gtaskid = out->gtaskid;
	header.length = 0; /* eof */

	packbuf = create_buf(msg->data, IO_HDR_PACKET_BYTES);
	if (!packbuf) {
		fatal("Failure to allocate memory for a message header");
		return;	/* Fix for CLANG false positive error */
	}

	io_hdr_pack(&header, packbuf);
	msg->length = IO_HDR_PACKET_BYTES + header.length;
	msg->ref_count = 0; /* make certain it is initialized */

	/* free packbuf, but not the memory to which it points */
	packbuf->head = NULL;	/* CLANG false positive bug here */
	FREE_NULL_BUFFER(packbuf);

	/* Add eof message to the msg_queue of all clients */
	clients = list_iterator_create(step->clients);
	while ((eio = list_next(clients))) {
		client = eio->arg;
		debug5("======================== Enqueued eof message");
		xassert(client->magic == CLIENT_IO_MAGIC);

		/* Send eof message to all clients */
		list_enqueue(client->msg_queue, msg);
		msg->ref_count++;
		client->eof_msgs_queued++;
	}
	list_iterator_destroy(clients);
	if (msg->ref_count == 0)
		_free_io_buf(msg);

	debug4("Leaving  _send_eof_msg");
}

static struct io_buf *_task_build_message(struct task_read_info *out,
					  cbuf_t *cbuf)
{
	struct io_buf *msg;
	char *ptr;
	buf_t *packbuf;
	bool must_truncate = false;
	int avail;
	io_hdr_t header;
	int n;
	bool buffered_stdio = step->flags & LAUNCH_BUFFERED_IO;

	debug4("%s: Entering...", __func__);

	if (_outgoing_buf_free()) {
		msg = list_dequeue(step->free_outgoing);
	} else {
		return NULL;
	}

	ptr = msg->data + IO_HDR_PACKET_BYTES;

	if (buffered_stdio) {
		avail = cbuf_peek_line(cbuf, ptr, SLURM_IO_MAX_MSG_LEN, 1);
		if (avail >= SLURM_IO_MAX_MSG_LEN)
			must_truncate = true;
		else if (avail == 0 && cbuf_used(cbuf) >= SLURM_IO_MAX_MSG_LEN)
			must_truncate = true;
	}

	debug5("%s: buffered_stdio is %s", __func__,
	       buffered_stdio ? "true" : "false");
	debug5("%s: must_truncate  is %s", __func__,
	       must_truncate ? "true" : "false");

	/*
	 * If eof has been read from a tasks stdout or stderr, we need to
	 * ignore normal line buffering and send the buffer immediately.
	 * Hence the "|| out->eof".
	 */
	if (must_truncate || !buffered_stdio || out->eof) {
		n = cbuf_read(cbuf, ptr, SLURM_IO_MAX_MSG_LEN);
	} else {
		n = cbuf_read_line(cbuf, ptr, SLURM_IO_MAX_MSG_LEN, -1);
		if (n == 0) {
			debug5("  partial line in buffer, ignoring");
			debug4("Leaving  _task_build_message");
			list_enqueue(step->free_outgoing, msg);
			return NULL;
		}
	}

	if (n > 0)
		relay_io_g_src_append(out->relay, ptr, n);

	/*
	 * After eof the cbuf is drained SLURM_IO_MAX_MSG_LEN at a time, so only
	 * tell the relay the stream ended once the last of it was appended.
	 */
	if (out->eof && !out->relay_eof && !cbuf_used(cbuf)) {
		out->relay_eof = true;
		relay_io_g_src_eof(out->relay);
	}

	header.type = out->type;
	header.ltaskid = out->ltaskid;
	header.gtaskid = out->gtaskid;
	header.length = n;

	debug4("%s: header.length = %d", __func__, n);
	packbuf = create_buf(msg->data, IO_HDR_PACKET_BYTES);
	if (!packbuf) {
		fatal("Failure to allocate memory for a message header");
		return msg;	/* Fix for CLANG false positive error */
	}
	io_hdr_pack(&header, packbuf);
	msg->length = IO_HDR_PACKET_BYTES + header.length;
	msg->ref_count = 0; /* make certain it is initialized */

	/* free packbuf, but not the memory to which it points */
	packbuf->head = NULL;	/* CLANG false positive bug here */
	FREE_NULL_BUFFER(packbuf);

	debug4("%s: Leaving", __func__);
	return msg;
}

static struct io_buf *_alloc_io_buf(void)
{
	struct io_buf *buf = xmalloc(sizeof(*buf));

	buf->ref_count = 0;
	buf->length = 0;
	/* The following "+ 1" is just temporary so I can stick a \0 at
	   the end and do a printf of the data pointer */
	buf->data = xmalloc(SLURM_IO_MAX_MSG_LEN + IO_HDR_PACKET_BYTES + 1);

	return buf;
}

static void _free_io_buf(struct io_buf *buf)
{
	if (buf) {
		if (buf->data)
			xfree(buf->data);
		xfree(buf);
	}
}

/* This just determines if there's space to hold more of the stdin stream */
static bool _incoming_buf_free(void)
{
	struct io_buf *buf;

	if (list_count(step->free_incoming) > 0) {
		return true;
	} else if (step->incoming_count < STDIO_MAX_FREE_BUF) {
		buf = _alloc_io_buf();
		list_enqueue(step->free_incoming, buf);
		step->incoming_count++;
		return true;
	}

	return false;
}

static bool _outgoing_buf_free(void)
{
	struct io_buf *buf;

	if (list_count(step->free_outgoing) > 0) {
		return true;
	} else if (step->outgoing_count < STDIO_MAX_FREE_BUF) {
		buf = _alloc_io_buf();
		list_enqueue(step->free_outgoing, buf);
		step->outgoing_count++;
		return true;
	}

	return false;
}

extern void io_find_filename_pattern(slurmd_filename_pattern_t *outpattern,
				     slurmd_filename_pattern_t *errpattern,
				     bool *same_out_err_files)
{
	int ii, jj;
	int of_num_null = 0, ef_num_null = 0;
	int of_num_devnull = 0, ef_num_devnull = 0;
	int of_lastnull = -1, ef_lastnull = -1;
	bool of_all_same = true, ef_all_same = true;
	bool of_all_unique = true, ef_all_unique = true;

	*outpattern = SLURMD_UNKNOWN;
	*errpattern = SLURMD_UNKNOWN;
	*same_out_err_files = false;

	for (ii = 0; ii < step->node_tasks; ii++) {
		if (step->task[ii]->ofname == NULL) {
			of_num_null++;
			of_lastnull = ii;
		} else if (xstrcmp(step->task[ii]->ofname, "/dev/null")==0) {
			of_num_devnull++;
		}

		if (step->task[ii]->efname == NULL) {
			ef_num_null++;
			ef_lastnull = ii;
		} else if (xstrcmp(step->task[ii]->efname, "/dev/null")==0) {
			ef_num_devnull++;
		}
	}
	if (of_num_null == step->node_tasks)
		*outpattern = SLURMD_ALL_NULL;

	if (ef_num_null == step->node_tasks)
		*errpattern = SLURMD_ALL_NULL;

	if (of_num_null == 1 && of_num_devnull == step->node_tasks-1)
		*outpattern = SLURMD_ONE_NULL;

	if (ef_num_null == 1 && ef_num_devnull == step->node_tasks-1)
		*errpattern = SLURMD_ONE_NULL;

	if (*outpattern == SLURMD_ALL_NULL && *errpattern == SLURMD_ALL_NULL)
		*same_out_err_files = true;

	if (*outpattern == SLURMD_ONE_NULL && *errpattern == SLURMD_ONE_NULL &&
	    of_lastnull == ef_lastnull)
		*same_out_err_files = true;

	if (*outpattern != SLURMD_UNKNOWN && *errpattern != SLURMD_UNKNOWN)
		return;

	for (ii = 1; ii < step->node_tasks; ii++) {
		if (!step->task[ii]->ofname || !step->task[0]->ofname ||
		    xstrcmp(step->task[ii]->ofname, step->task[0]->ofname) != 0)
			of_all_same = false;

		if (!step->task[ii]->efname || !step->task[0]->efname ||
		    xstrcmp(step->task[ii]->efname, step->task[0]->efname) != 0)
			ef_all_same = false;
	}

	if (of_all_same && *outpattern == SLURMD_UNKNOWN)
		*outpattern = SLURMD_ALL_SAME;

	if (ef_all_same && *errpattern == SLURMD_UNKNOWN)
		*errpattern = SLURMD_ALL_SAME;

	if (step->task[0]->ofname && step->task[0]->efname &&
	    xstrcmp(step->task[0]->ofname, step->task[0]->efname)==0)
		*same_out_err_files = true;

	if (*outpattern != SLURMD_UNKNOWN && *errpattern != SLURMD_UNKNOWN)
		return;

	for (ii = 0; ii < step->node_tasks-1; ii++) {
		for (jj = ii+1; jj < step->node_tasks; jj++) {

			if (!step->task[ii]->ofname ||
			    !step->task[jj]->ofname ||
			    xstrcmp(step->task[ii]->ofname,
				    step->task[jj]->ofname) == 0)
				of_all_unique = false;

			if (!step->task[ii]->efname ||
			    !step->task[jj]->efname ||
			    xstrcmp(step->task[ii]->efname,
				    step->task[jj]->efname) == 0)
				ef_all_unique = false;
		}
	}

	if (of_all_unique)
		*outpattern = SLURMD_ALL_UNIQUE;

	if (ef_all_unique)
		*errpattern = SLURMD_ALL_UNIQUE;

	if (of_all_unique && ef_all_unique) {
		*same_out_err_files = true;
		for (ii = 0; ii < step->node_tasks; ii++) {
			if (step->task[ii]->ofname &&
			    step->task[ii]->efname &&
			    xstrcmp(step->task[ii]->ofname,
				    step->task[ii]->efname) != 0) {
				*same_out_err_files = false;
				break;
			}
		}
	}
}

extern int io_get_file_flags(void)
{
	int file_flags;

	/* set files for opening stdout/err */
	if (step->open_mode == OPEN_MODE_APPEND)
		file_flags = O_CREAT|O_WRONLY|O_APPEND;
	else if (step->open_mode == OPEN_MODE_TRUNCATE)
		file_flags = O_CREAT|O_WRONLY|O_APPEND|O_TRUNC;
	else if (slurm_conf.job_file_append)
		file_flags = O_CREAT|O_WRONLY|O_APPEND;
	else
		file_flags = O_CREAT|O_WRONLY|O_APPEND|O_TRUNC;

	return file_flags;
}
