/******************************************************************************
 * Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 *
 * Test conmgr with half closed sockets.
 *
 * Permutations on one socket select the data sizes and how the peer closes it.
 * A failed write to the peer or a reset of a socket closes the whole connection
 * by design, which may drop data that conmgr did not read yet.
 *
 * Other permutations use a separate input and output. A failed write to a closed
 * pipe closes only the output.
 *
 * These permutations also run with the poll() backend.
 *****************************************************************************/

#define _GNU_SOURCE
#include <check.h>

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#include "slurm/slurm_errno.h"

#include "src/common/log.h"
#include "src/common/macros.h"
#include "src/common/pack.h"
#include "src/common/read_config.h"
#include "src/common/xmalloc.h"
#include "src/common/xstring.h"

#include "src/conmgr/conmgr.h"

#include "src/interfaces/conn.h"

static void setup(void)
{
	log_options_t log_opts = LOG_OPTS_INITIALIZER;
	const char *debug_env = getenv("SLURM_DEBUG");
	const char *debug_flags_env = getenv("SLURM_DEBUG_FLAGS");

	if (debug_env)
		log_opts.stderr_level = log_string2num(debug_env);
	if (debug_flags_env)
		debug_str2flags(debug_flags_env, &slurm_conf.debug_flags);
	log_init("half-close-test", log_opts, 0, NULL);
}

static void teardown(void)
{
	log_fini();
}

#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(27, 5, 0)
/* Issue 51485: hangups and blocked writes no longer stop reading */
#include "src/common/workerpool.h"
#include "src/common/xsignal.h"

/* Largest byte count must be larger than the buffers of the socket */
#define BIG_BYTES (4 * 1024 * 1024)
/* Longest time the peer waits for progress of conmgr */
#define STALL_MS 1000

/* How the peer closes the socket after sending its data */
typedef enum {
	PEER_SHUT_WR = 0, /* half close: peer will still read reply */
	PEER_SHUT_RD, /* half close: peer never reads reply */
	PEER_CLOSE, /* full close */
	PEER_MAX,
} peer_close_t;

static const char *peer_close_names[] = {
	"shutdown(SHUT_WR)",
	"shutdown(SHUT_RD)",
	"close()",
};

/* bytes the peer sends to conmgr */
static const size_t in_sizes[] = { 0, 1, 64 * 1024, BIG_BYTES };
/* bytes conmgr queues to write to the peer */
static const size_t reply_sizes[] = { 0, 1, BIG_BYTES };

/* Permutations with input and output on the same socket */
#define SHARED_FD_TESTS \
	(PEER_MAX * ARRAY_SIZE(in_sizes) * ARRAY_SIZE(reply_sizes))

typedef enum {
	SEND_OK = 0,
	SEND_ERROR, /* peer socket reported an error */
	SEND_STALL, /* conmgr stopped reading */
} send_result_t;

static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static size_t received = 0;
static bool bad_data = false;
static bool finished = false;
static int finish_calls = 0;
static int finish_status = SLURM_SUCCESS;
static bool fini_done = false;
static int queue_write_rc = SLURM_SUCCESS;
static size_t reply_bytes = 0;
static unsigned char *reply = NULL;
static int con_arg = 0;
static bool connected = false;

/* Directions of the connection in a bitmask */
#define DIR_INPUT SLURM_BIT(0)
#define DIR_OUTPUT SLURM_BIT(1)

#define MAX_HANGUPS 3
static int hangup_calls = 0;
static bool hangup_called = false;
static conmgr_hangup_t hangups[MAX_HANGUPS];
/* Bytes given to on_data() before each on_hangup() call */
static size_t hangup_received[MAX_HANGUPS];
/* on_hangup() was called before on_connection() or after on_finish() */
static bool hangup_out_of_order = false;
static bool data_after_input_hangup = false;
static int hangup_output_rc = SLURM_SUCCESS;

/* Time on_data() takes so that the writer refills the input before a read */
static int on_data_delay_us = 0;

/* Peer thread writing input without pause */
static bool writer_stop = false;
static bool writer_done = false;
/* First on_hangup() was called while the writer was still writing */
static bool hangup_while_writing = false;

/* Queue write complete work in on_connection() after the reply */
static bool queue_write_complete = false;
static bool write_complete = false;
static int write_complete_calls = 0;
static conmgr_work_status_t write_complete_status = CONMGR_WORK_STATUS_INVALID;

/* Queue an extract in on_connection() after the reply */
static bool queue_extract = false;
static int queue_extract_rc = SLURM_SUCCESS;
static bool extracted = false;
static int extract_calls = 0;
static conn_t *extract_conn = NULL;
static conmgr_work_status_t extract_status = CONMGR_WORK_STATUS_INVALID;

static void _on_write_complete(conmgr_callback_args_t conmgr_args, void *arg)
{
	slurm_mutex_lock(&lock);
	write_complete = true;
	write_complete_calls++;
	write_complete_status = conmgr_args.status;
	slurm_mutex_unlock(&lock);
}

static void _on_extract(conmgr_callback_args_t conmgr_args, conn_t *conn,
			void *arg)
{
	slurm_mutex_lock(&lock);
	extracted = true;
	extract_calls++;
	extract_conn = conn;
	extract_status = conmgr_args.status;
	slurm_mutex_unlock(&lock);
}

/* Hash of the whole offset to catch lost, duplicated or reordered blocks */
static unsigned char _pattern(size_t offset)
{
	return ((uint32_t) (offset * 2654435761u)) >> 24;
}

static void *_on_connection(conmgr_callback_args_t conmgr_args, void *arg)
{
	int rc = SLURM_SUCCESS, extract_rc = SLURM_SUCCESS;

	/* Queue the reply before any data was read */
	if (reply_bytes)
		rc = conmgr_queue_write_data(conmgr_args.con, reply,
					     reply_bytes);

	if (queue_write_complete)
		conmgr_add_work_con_write_complete_fifo(conmgr_args.con,
							_on_write_complete,
							NULL);

	if (queue_extract)
		extract_rc =
			conmgr_queue_extract_con_fd(conmgr_args.con,
						    _on_extract,
						    XSTRINGIFY(_on_extract),
							       NULL);

	slurm_mutex_lock(&lock);
	queue_write_rc = rc;
	queue_extract_rc = extract_rc;
	connected = true;
	slurm_mutex_unlock(&lock);

	return arg;
}

static uint32_t _hangup_dirs(conmgr_hangup_t hangup)
{
	switch (hangup) {
	case CONMGR_HANGUP_INPUT:
		return DIR_INPUT;
	case CONMGR_HANGUP_OUTPUT:
		return DIR_OUTPUT;
	case CONMGR_HANGUP_BOTH:
		return (DIR_INPUT | DIR_OUTPUT);
	default:
		return 0;
	}
}

/* Input hangup was already given to on_hangup(). Caller must hold lock */
static bool _is_input_hung_up(void)
{
	for (int i = 0; i < MIN(hangup_calls, MAX_HANGUPS); i++)
		if (_hangup_dirs(hangups[i]) & DIR_INPUT)
			return true;

	return false;
}

static int _on_data(conmgr_callback_args_t conmgr_args, void *arg)
{
	buf_t *in = conmgr_fd_shadow_in_buffer(conmgr_args.con);
	const unsigned char *data = (const unsigned char *) get_buf_data(in);
	const size_t bytes = size_buf(in);
	bool bad = false;
	int delay_us;

	slurm_mutex_lock(&lock);
	delay_us = on_data_delay_us;
	slurm_mutex_unlock(&lock);

	if (delay_us)
		usleep(delay_us);

	slurm_mutex_lock(&lock);
	for (size_t i = 0; i < bytes; i++)
		if (data[i] != _pattern(received + i))
			bad = true;

	received += bytes;
	bad_data |= bad;
	if (bytes && _is_input_hung_up())
		data_after_input_hangup = true;
	slurm_mutex_unlock(&lock);

	conmgr_fd_mark_consumed_in_buffer(conmgr_args.con, bytes);
	FREE_NULL_BUFFER(in);

	return SLURM_SUCCESS;
}

static void _on_finish(conmgr_callback_args_t conmgr_args, void *arg)
{
	slurm_mutex_lock(&lock);
	finished = true;
	finish_calls++;
	finish_status = conmgr_args.status_code;
	slurm_mutex_unlock(&lock);
}

static int _on_hangup(conmgr_callback_args_t conmgr_args,
		      conmgr_hangup_t hangup, void *arg)
{
	int rc = SLURM_SUCCESS;

	slurm_mutex_lock(&lock);
	if (!connected || finished)
		hangup_out_of_order = true;
	if (!hangup_calls)
		hangup_while_writing = !writer_done;
	if (hangup_calls < MAX_HANGUPS) {
		hangups[hangup_calls] = hangup;
		hangup_received[hangup_calls] = received;
	}
	hangup_calls++;
	hangup_called = true;
	if (hangup == CONMGR_HANGUP_OUTPUT)
		rc = hangup_output_rc;
	slurm_mutex_unlock(&lock);

	return rc;
}

static const conmgr_events_t events = {
	.on_connection = _on_connection,
	.on_data = _on_data,
	.on_finish = _on_finish,
};

/* Reference to the connection to queue the reply outside of any callback */
static conmgr_fd_ref_t *data_ref = NULL;
static bool data_ref_set = false;

static int _on_data_ref(conmgr_callback_args_t conmgr_args, void *arg)
{
	bool set;

	slurm_mutex_lock(&lock);
	set = data_ref_set;
	slurm_mutex_unlock(&lock);

	if (!set) {
		conmgr_fd_ref_t *ref = conmgr_fd_new_ref(conmgr_args.con);

		slurm_mutex_lock(&lock);
		data_ref = ref;
		data_ref_set = true;
		slurm_mutex_unlock(&lock);
	}

	return _on_data(conmgr_args, arg);
}

static const conmgr_events_t ref_events = {
	.on_data = _on_data_ref,
	.on_finish = _on_finish,
};

static const conmgr_events_t hangup_events = {
	.on_connection = _on_connection,
	.on_data = _on_data,
	.on_finish = _on_finish,
	.on_hangup = _on_hangup,
};

/*
 * Check the on_hangup() calls against the input given to on_data()
 * IN got - bytes given to on_data() during the whole connection
 * RET bitmask of directions given to on_hangup()
 */
static uint32_t _check_hangups(size_t got, const char *desc)
{
	uint32_t reported = 0;
	conmgr_hangup_t calls_hangup[MAX_HANGUPS];
	size_t calls_received[MAX_HANGUPS];
	bool out_of_order, late_data;
	int calls;

	slurm_mutex_lock(&lock);
	calls = hangup_calls;
	out_of_order = hangup_out_of_order;
	late_data = data_after_input_hangup;
	memcpy(calls_hangup, hangups, sizeof(hangups));
	memcpy(calls_received, hangup_received, sizeof(hangup_received));
	slurm_mutex_unlock(&lock);

	ck_assert_msg(
		!out_of_order,
		"%s: on_hangup() was called before on_connection() or after on_finish()",
		desc);
	ck_assert_msg(!late_data,
		      "%s: on_data() got bytes after on_hangup() of the input",
		      desc);
	ck_assert_msg(calls <= 2, "%s: on_hangup() called %d times", desc,
		      calls);

	for (int i = 0; i < calls; i++) {
		const uint32_t dirs = _hangup_dirs(calls_hangup[i]);

		ck_assert_msg(dirs, "%s: on_hangup() got invalid hangup %d",
			      desc, calls_hangup[i]);
		ck_assert_msg(dirs & ~reported,
			      "%s: on_hangup() call %d repeated hangup %d",
			      desc, i, calls_hangup[i]);
		if (dirs & DIR_INPUT)
			ck_assert_msg(
				calls_received[i] == got,
				"%s: on_hangup() of the input after on_data() got %zu/%zu bytes",
				desc, calls_received[i], got);
		reported |= dirs;
	}

	return reported;
}

/*
 * Send bytes to conmgr without reading the reply
 * IN/OUT sent_ptr - number of bytes sent
 */
static send_result_t _send_data(int fd, size_t bytes, size_t *sent_ptr)
{
	unsigned char chunk[64 * 1024];

	while (*sent_ptr < bytes) {
		const size_t sent = *sent_ptr;
		const size_t len = MIN(bytes - sent, sizeof(chunk));
		ssize_t rc;

		for (size_t i = 0; i < len; i++)
			chunk[i] = _pattern(sent + i);

		if ((rc = write(fd, chunk, len)) >= 0) {
			*sent_ptr += rc;
		} else if ((errno == EAGAIN) || (errno == EWOULDBLOCK)) {
			struct pollfd pfd = { .fd = fd, .events = POLLOUT };
			int prc = poll(&pfd, 1, STALL_MS);

			if (!prc)
				return SEND_STALL;
			else if ((prc < 0) && (errno != EINTR))
				return SEND_ERROR;
		} else if (errno != EINTR) {
			return SEND_ERROR;
		}
	}

	return SEND_OK;
}

/*
 * Read all of the reply and check every byte
 * IN eof - read until EOF instead of stopping after the expected bytes
 */
static void _read_reply(int fd, size_t expected, bool eof, const char *desc)
{
	size_t total = 0;
	unsigned char chunk[64 * 1024];

	while (eof || (total < expected)) {
		const size_t len =
			(eof ? sizeof(chunk) :
			       MIN(sizeof(chunk), (expected - total)));
		struct pollfd pfd = { .fd = fd, .events = POLLIN };
		int prc = poll(&pfd, 1, STALL_MS);
		ssize_t rc;

		if ((prc < 0) && (errno == EINTR))
			continue;
		if (!prc && (total == expected))
			ck_abort_msg(
				"%s: conmgr did not close within %dms after writing all %zu bytes of the reply",
				desc, STALL_MS, total);
		ck_assert_msg(
			prc,
			"%s: conmgr stopped writing the reply after %zu/%zu bytes",
			desc, total, expected);
		ck_assert_msg(prc > 0, "%s: poll() failed: %m", desc);

		if ((rc = read(fd, chunk, len)) < 0) {
			if ((errno == EINTR) || (errno == EAGAIN) ||
			    (errno == EWOULDBLOCK))
				continue;
			ck_abort_msg(
				"%s: read() of reply failed after %zu/%zu bytes: %m",
				desc, total, expected);
		}

		if (!rc)
			break;

		/* No ck_assert() per byte as each one records a checkpoint */
		for (ssize_t i = 0; i < rc; i++)
			if (chunk[i] != _pattern(total + i))
				ck_abort_msg("%s: bad reply byte at offset %zu",
					     desc, (total + i));
		total += rc;
	}

	ck_assert_msg(
		total == expected,
		"%s: conmgr closed after writing %zu/%zu bytes of the reply",
		desc, total, expected);
}

/* Wait for another thread to set flag. RET true if it was set */
static bool _wait_for(const bool *flag)
{
	for (int i = 0; i < (STALL_MS / 10); i++) {
		bool set;

		slurm_mutex_lock(&lock);
		set = *flag;
		slurm_mutex_unlock(&lock);

		if (set)
			return true;

		usleep(10 * 1000);
	}

	return false;
}

/* Reset the results and create the reply of bytes */
static void _reset(size_t bytes)
{
	received = 0;
	bad_data = false;
	finished = false;
	finish_calls = 0;
	finish_status = SLURM_SUCCESS;
	fini_done = false;
	queue_write_rc = SLURM_SUCCESS;
	connected = false;
	hangup_calls = 0;
	hangup_called = false;
	memset(hangups, 0, sizeof(hangups));
	queue_write_complete = false;
	write_complete = false;
	write_complete_calls = 0;
	write_complete_status = CONMGR_WORK_STATUS_INVALID;
	data_ref = NULL;
	data_ref_set = false;
	queue_extract = false;
	queue_extract_rc = SLURM_SUCCESS;
	extracted = false;
	extract_calls = 0;
	extract_conn = NULL;
	extract_status = CONMGR_WORK_STATUS_INVALID;
	hangup_out_of_order = false;
	data_after_input_hangup = false;
	hangup_output_rc = SLURM_SUCCESS;
	writer_stop = false;
	on_data_delay_us = 0;
	writer_done = false;
	hangup_while_writing = false;
	reply_bytes = bytes;
	reply = (bytes ? xmalloc(bytes) : NULL);
	for (size_t i = 0; i < bytes; i++)
		reply[i] = _pattern(i);
}

/* Start conmgr with a connection reading input_fd and writing output_fd */
static void _start(int input_fd, int output_fd,
		   const conmgr_events_t *con_events)
{
	/* writev() to a closed peer must fail with EPIPE instead of a signal */
	xsignal_ignore(SIGPIPE);

	workerpool_init(0, 0, NULL);
	conmgr_init(0);
	ck_assert_int_eq(conmgr_process_fd(CON_TYPE_RAW,
					   &conmgr_timeouts_disabled, input_fd,
					   output_fd, con_events, 0, NULL, 0,
					   NULL, &con_arg),
			 SLURM_SUCCESS);
	ck_assert_int_eq(conmgr_run(false), SLURM_SUCCESS);
}

static void *_fini(void *arg)
{
	conmgr_request_shutdown();
	conmgr_fini();

	slurm_mutex_lock(&lock);
	fini_done = true;
	slurm_mutex_unlock(&lock);

	return NULL;
}

/* Stop conmgr but report a hang instead of waiting forever */
static void _stop(const char *desc)
{
	pthread_t tid;

	ck_assert_int_eq(pthread_create(&tid, NULL, _fini, NULL), 0);
	ck_assert_msg(_wait_for(&fini_done),
		      "%s: conmgr_fini() did not return within %dms", desc,
		      STALL_MS);
	ck_assert_int_eq(pthread_join(tid, NULL), 0);

	workerpool_fini();
}

/*
 * Peer half closes or closes the socket while conmgr has output queued
 * IN i - permutation of close type, input size and reply size
 * IN shut_rd_late - shutdown(SHUT_RD) once a write of the reply blocked
 * IN con_events - callbacks of the connection
 */
static void _test_shared_fd(int i, bool shut_rd_late,
			    const conmgr_events_t *con_events)
{
	const int in_count = ARRAY_SIZE(in_sizes);
	const int reply_count = ARRAY_SIZE(reply_sizes);
	const peer_close_t close_type = (i / (in_count * reply_count));
	const size_t in_bytes = in_sizes[(i / reply_count) % in_count];
	const size_t reply_size = reply_sizes[i % reply_count];
	/* No failed write and no reset that may drop unread data */
	const bool strict = ((close_type == PEER_SHUT_WR) || !reply_size);
	int sv[2] = { -1, -1 };
	send_result_t send_rc = SEND_OK;
	size_t sent = 0, got = 0;
	bool bad = false;
	int calls = 0, write_rc = SLURM_ERROR, status = SLURM_ERROR;
	char desc[128];

	ck_assert_int_lt(close_type, PEER_MAX);
	snprintf(desc, sizeof(desc),
		 "%s%s with %zu bytes of input and %zu bytes of reply%s",
		 peer_close_names[close_type],
		 (shut_rd_late ? " after a blocked write" : ""), in_bytes,
		 reply_size, (con_events->on_hangup ? " and on_hangup()" : ""));

	_reset(reply_size);

	ck_assert_int_eq(socketpair(AF_UNIX, SOCK_STREAM, 0, sv), 0);
	ck_assert_int_ge(fcntl(sv[1], F_SETFL, O_NONBLOCK), 0);

	_start(sv[0], sv[0], con_events);

	if (close_type == PEER_SHUT_RD) {
		/* Let conmgr hit a full socket first */
		if (shut_rd_late)
			usleep(100 * 1000);
		ck_assert_int_eq(shutdown(sv[1], SHUT_RD), 0);
	}

	send_rc = _send_data(sv[1], in_bytes, &sent);
	ck_assert_msg(send_rc != SEND_STALL,
		      "%s: conmgr stopped reading after %zu/%zu bytes", desc,
		      sent, in_bytes);

	switch (close_type) {
	case PEER_SHUT_WR:
	case PEER_SHUT_RD:
		ck_assert_int_eq(shutdown(sv[1], SHUT_WR), 0);
		break;
	case PEER_CLOSE:
		ck_assert_int_eq(close(sv[1]), 0);
		sv[1] = -1;
		break;
	default:
		ck_abort();
	}

	if (close_type == PEER_SHUT_WR) {
		/* Let conmgr hit a full socket first */
		if (reply_size > 1)
			usleep(100 * 1000);
		_read_reply(sv[1], reply_size, true, desc);
	}

	ck_assert_msg(_wait_for(&finished),
		      "%s: on_finish() was not called within %dms", desc,
		      STALL_MS);

	_stop(desc);

	if (sv[1] >= 0)
		close(sv[1]);

	slurm_mutex_lock(&lock);
	got = received;
	bad = bad_data;
	calls = finish_calls;
	write_rc = queue_write_rc;
	status = finish_status;
	slurm_mutex_unlock(&lock);
	xfree(reply);

	ck_assert_msg(calls == 1, "%s: on_finish() called %d times", desc,
		      calls);
	ck_assert_msg(write_rc == SLURM_SUCCESS,
		      "%s: conmgr_queue_write_data() failed: %s", desc,
		      slurm_strerror(write_rc));
	ck_assert_msg(!bad, "%s: on_data() got bytes that were never sent",
		      desc);
	ck_assert_msg(got <= in_bytes,
		      "%s: on_data() got %zu bytes but the peer sent %zu", desc,
		      got, in_bytes);

	if (strict) {
		ck_assert_msg(
			send_rc == SEND_OK,
			"%s: write() to conmgr failed after %zu/%zu bytes",
			desc, sent, in_bytes);
		ck_assert_msg(got == in_bytes,
			      "%s: on_data() got %zu/%zu bytes", desc, got,
			      in_bytes);
		ck_assert_msg(
			status == SLURM_SUCCESS,
			"%s: on_finish() got status \"%s\" instead of success",
			desc, slurm_strerror(status));
	} else if (reply_size == BIG_BYTES) {
		ck_assert_msg(
			status != SLURM_SUCCESS,
			"%s: on_finish() got no error after a failed write or reset",
			desc);
	}

	if (con_events->on_hangup) {
		const uint32_t dirs = _check_hangups(got, desc);

		/* A failed write or a reset is an error instead of a hangup */
		if (strict)
			ck_assert_msg(
				dirs == DIR_INPUT,
				"%s: on_hangup() got directions 0x%x instead of only the input",
				desc, dirs);
		else if (reply_size == BIG_BYTES)
			ck_assert_msg(!dirs,
				      "%s: on_hangup() was called for an error",
				      desc);
	}
}

START_TEST(test_half_close)
{
	_test_shared_fd(_i, false, &events);
}

END_TEST

START_TEST(test_half_close_hangup)
{
	_test_shared_fd(_i, false, &hangup_events);
}

END_TEST

START_TEST(test_half_close_poll)
{
	/* Each test runs in a new process before conmgr_init() was called */
	ck_assert_int_eq(conmgr_set_params(CONMGR_PARAM_POLL_ONLY),
			 SLURM_SUCCESS);
	_test_shared_fd(_i, false, &events);
}

END_TEST

/* Permutation of PEER_SHUT_RD with in_sizes[i] and the largest reply */
static int _shut_rd_big_reply(int i)
{
	const int reply_count = ARRAY_SIZE(reply_sizes);

	return ((PEER_SHUT_RD * ARRAY_SIZE(in_sizes) * reply_count) +
		(i * reply_count) + (reply_count - 1));
}

START_TEST(test_shut_rd_after_blocked_write)
{
	_test_shared_fd(_shut_rd_big_reply(_i), true, &events);
}

END_TEST

START_TEST(test_shut_rd_after_blocked_write_poll)
{
	ck_assert_int_eq(conmgr_set_params(CONMGR_PARAM_POLL_ONLY),
			 SLURM_SUCCESS);
	_test_shared_fd(_shut_rd_big_reply(_i), true, &events);
}

END_TEST

/* How the peer closes when conmgr has a separate input and output */
typedef enum {
	SPLIT_CLOSE_IN = 0, /* peer closes input then reads the whole reply */
	SPLIT_SHUT_OUT, /* peer shuts down output then sends and closes input */
	SPLIT_BOTH, /* peer closes input and shuts down output after sending */
	SPLIT_PIPES, /* SPLIT_CLOSE_IN with pipes which never report RDHUP */
	SPLIT_MAX,
} split_close_t;

static const char *split_close_names[] = {
	"close(input) then read output",
	"shutdown(output) then close(input)",
	"close(input) and shutdown(output)",
	"close(input pipe) then read output pipe",
};

/* Permutations with a separate input and output */
#define SPLIT_FD_TESTS \
	(SPLIT_MAX * ARRAY_SIZE(in_sizes) * ARRAY_SIZE(reply_sizes))

/* Wait for conmgr to fill the socket so that no write fails after shutdown */
static void _wait_for_reply(int fd, size_t bytes, const char *desc)
{
	struct pollfd pfd = { .fd = fd, .events = POLLIN };

	if (!bytes)
		return;

	ck_assert_msg(poll(&pfd, 1, STALL_MS) > 0,
		      "%s: conmgr did not write the reply within %dms", desc,
		      STALL_MS);

	/* Let conmgr hit a full socket */
	if (bytes > 1)
		usleep(100 * 1000);
}

/*
 * Peer closes the input, the output or both
 * IN i - permutation of close type, input size and reply size
 * IN con_events - callbacks of the connection
 */
static void _test_split(int i, const conmgr_events_t *con_events)
{
	const int in_count = ARRAY_SIZE(in_sizes);
	const int reply_count = ARRAY_SIZE(reply_sizes);
	const split_close_t close_type = (i / (in_count * reply_count));
	const size_t in_bytes = in_sizes[(i / reply_count) % in_count];
	const size_t reply_size = reply_sizes[i % reply_count];
	/* conmgr reads in[0] and writes out[0] while the peer has in/out[1] */
	int in[2] = { -1, -1 }, out[2] = { -1, -1 };
	send_result_t send_rc = SEND_OK;
	size_t sent = 0, got = 0;
	bool bad = false;
	int calls = 0, write_rc = SLURM_ERROR;
	char desc[128];

	ck_assert_int_lt(close_type, SPLIT_MAX);
	snprintf(desc, sizeof(desc),
		 "%s with %zu bytes of input and %zu bytes of reply%s",
		 split_close_names[close_type], in_bytes, reply_size,
		 (con_events->on_hangup ? " and on_hangup()" : ""));

	_reset(reply_size);

	if (close_type == SPLIT_PIPES) {
		int p[2] = { -1, -1 };

		ck_assert_int_eq(pipe(in), 0);
		ck_assert_int_eq(pipe(p), 0);
		out[0] = p[1];
		out[1] = p[0];
	} else {
		ck_assert_int_eq(socketpair(AF_UNIX, SOCK_STREAM, 0, in), 0);
		ck_assert_int_eq(socketpair(AF_UNIX, SOCK_STREAM, 0, out), 0);
	}
	ck_assert_int_ge(fcntl(in[1], F_SETFL, O_NONBLOCK), 0);
	ck_assert_int_ge(fcntl(out[1], F_SETFL, O_NONBLOCK), 0);

	_start(in[0], out[0], con_events);

	/* close() with unread output is a reset instead of a hangup */
	if (close_type == SPLIT_SHUT_OUT) {
		_wait_for_reply(out[1], reply_size, desc);
		ck_assert_int_eq(shutdown(out[1], SHUT_RDWR), 0);
	}

	send_rc = _send_data(in[1], in_bytes, &sent);
	ck_assert_msg(send_rc != SEND_STALL,
		      "%s: conmgr stopped reading after %zu/%zu bytes", desc,
		      sent, in_bytes);
	ck_assert_msg(send_rc == SEND_OK,
		      "%s: write() to conmgr failed after %zu/%zu bytes", desc,
		      sent, in_bytes);

	if (close_type == SPLIT_BOTH)
		_wait_for_reply(out[1], reply_size, desc);

	/* Hangup of the input is advisory until conmgr reads EOF */
	ck_assert_int_eq(close(in[1]), 0);

	if (close_type == SPLIT_BOTH)
		ck_assert_int_eq(shutdown(out[1], SHUT_RDWR), 0);

	if ((close_type == SPLIT_CLOSE_IN) || (close_type == SPLIT_PIPES)) {
		/* Let conmgr hit a full socket first */
		if (reply_size > 1)
			usleep(100 * 1000);
		_read_reply(out[1], reply_size, true, desc);
	}

	ck_assert_msg(_wait_for(&finished),
		      "%s: on_finish() was not called within %dms", desc,
		      STALL_MS);

	_stop(desc);

	close(out[1]);

	slurm_mutex_lock(&lock);
	got = received;
	bad = bad_data;
	calls = finish_calls;
	write_rc = queue_write_rc;
	slurm_mutex_unlock(&lock);
	xfree(reply);

	ck_assert_msg(calls == 1, "%s: on_finish() called %d times", desc,
		      calls);
	ck_assert_msg(write_rc == SLURM_SUCCESS,
		      "%s: conmgr_queue_write_data() failed: %s", desc,
		      slurm_strerror(write_rc));
	ck_assert_msg(!bad, "%s: on_data() got bytes that were never sent",
		      desc);
	ck_assert_msg(got == in_bytes, "%s: on_data() got %zu/%zu bytes", desc,
		      got, in_bytes);

	if (con_events->on_hangup) {
		const uint32_t dirs = _check_hangups(got, desc);

		if ((close_type == SPLIT_CLOSE_IN) ||
		    (close_type == SPLIT_PIPES))
			ck_assert_msg(
				dirs == DIR_INPUT,
				"%s: on_hangup() got directions 0x%x instead of only the input",
				desc, dirs);
		/* Only a write to the shut down socket is an error */
		else if (reply_size <= 1)
			ck_assert_msg(
				dirs & DIR_INPUT,
				"%s: on_hangup() got directions 0x%x without the input",
				desc, dirs);
	}
}

START_TEST(test_half_close_split)
{
	_test_split(_i, &events);
}

END_TEST

START_TEST(test_half_close_split_hangup)
{
	_test_split(_i, &hangup_events);
}

END_TEST

START_TEST(test_half_close_split_poll)
{
	/* Each test runs in a new process before conmgr_init() was called */
	ck_assert_int_eq(conmgr_set_params(CONMGR_PARAM_POLL_ONLY),
			 SLURM_SUCCESS);
	_test_split(_i, &events);
}

END_TEST

/* Permutations of closing the output pipe before or after conmgr writes */
#define CLOSED_PIPE_TESTS (2 * ARRAY_SIZE(in_sizes) * ARRAY_SIZE(reply_sizes))

/*
 * Peer closes the output pipe and then sends all of the input
 * IN i - permutation of close time, input size and reply size
 * IN con_events - callbacks of the connection
 */
static void _test_closed_pipe(int i, const conmgr_events_t *con_events)
{
	const int in_count = ARRAY_SIZE(in_sizes);
	const int reply_count = ARRAY_SIZE(reply_sizes);
	const bool before = !(i / (in_count * reply_count));
	const size_t in_bytes = in_sizes[(i / reply_count) % in_count];
	const size_t reply_size = reply_sizes[i % reply_count];
	/* Only a write to the closed pipe is an error */
	const int expected =
		((reply_size > (before ? 0 : 1)) ? EPIPE : SLURM_SUCCESS);
	/* conmgr reads in[0] and writes out[1] while the peer has the others */
	int in[2] = { -1, -1 }, out[2] = { -1, -1 };
	send_result_t send_rc = SEND_OK;
	size_t sent = 0, got = 0;
	bool bad = false;
	int calls = 0, status = SLURM_ERROR;
	char desc[128];

	snprintf(
		desc, sizeof(desc),
		"close(output pipe) %s write with %zu bytes of input and %zu bytes of reply%s",
		(before ? "before" : "after"), in_bytes, reply_size,
		(con_events->on_hangup ? " and on_hangup()" : ""));

	_reset(reply_size);

	ck_assert_int_eq(pipe(in), 0);
	ck_assert_int_eq(pipe(out), 0);
	ck_assert_int_ge(fcntl(in[1], F_SETFL, O_NONBLOCK), 0);

	if (before)
		ck_assert_int_eq(close(out[0]), 0);

	_start(in[0], out[1], con_events);

	if (!before) {
		_wait_for_reply(out[0], reply_size, desc);
		ck_assert_int_eq(close(out[0]), 0);
	}

	/* Let conmgr find the closed pipe before there is any input */
	usleep(50 * 1000);

	send_rc = _send_data(in[1], in_bytes, &sent);
	ck_assert_msg(send_rc == SEND_OK,
		      "%s: conmgr stopped reading after %zu/%zu bytes", desc,
		      sent, in_bytes);
	ck_assert_int_eq(close(in[1]), 0);

	ck_assert_msg(_wait_for(&finished),
		      "%s: on_finish() was not called within %dms", desc,
		      STALL_MS);

	_stop(desc);

	slurm_mutex_lock(&lock);
	got = received;
	bad = bad_data;
	calls = finish_calls;
	status = finish_status;
	slurm_mutex_unlock(&lock);
	xfree(reply);

	ck_assert_msg(calls == 1, "%s: on_finish() called %d times", desc,
		      calls);
	ck_assert_msg(!bad, "%s: on_data() got bytes that were never sent",
		      desc);
	ck_assert_msg(got == in_bytes, "%s: on_data() got %zu/%zu bytes", desc,
		      got, in_bytes);
	ck_assert_msg(status == expected,
		      "%s: on_finish() got status \"%s\" instead of \"%s\"",
		      desc, slurm_strerror(status), slurm_strerror(expected));

	if (con_events->on_hangup) {
		const uint32_t dirs = _check_hangups(got, desc);
		conmgr_hangup_t first;

		slurm_mutex_lock(&lock);
		first = hangups[0];
		slurm_mutex_unlock(&lock);

		/* Output hangup is only noticed with pending output */
		if (expected == EPIPE) {
			ck_assert_msg(
				_hangup_dirs(first) & DIR_OUTPUT,
				"%s: first on_hangup() got hangup %d without the output",
				desc, first);
			ck_assert_msg(
				dirs == (DIR_INPUT | DIR_OUTPUT),
				"%s: on_hangup() got directions 0x%x instead of both",
				desc, dirs);
		} else {
			ck_assert_msg(
				dirs == DIR_INPUT,
				"%s: on_hangup() got directions 0x%x instead of only the input",
				desc, dirs);
		}
	}
}

START_TEST(test_closed_pipe)
{
	_test_closed_pipe(_i, &events);
}

END_TEST

START_TEST(test_closed_pipe_hangup)
{
	_test_closed_pipe(_i, &hangup_events);
}

END_TEST

START_TEST(test_closed_pipe_poll)
{
	/* Each test runs in a new process before conmgr_init() was called */
	ck_assert_int_eq(conmgr_set_params(CONMGR_PARAM_POLL_ONLY),
			 SLURM_SUCCESS);
	_test_closed_pipe(_i, &events);
}

END_TEST

/* Input that is already in the pipe when conmgr finds the closed output */
#define PENDING_INPUT_BYTES 4096

/* on_hangup() of the output returns success (_i=0) or an error (_i=1) */
START_TEST(test_output_hangup)
{
	const bool fail = _i;
	const int rc = (fail ? ECONNABORTED : SLURM_SUCCESS);
	int in[2] = { -1, -1 }, out[2] = { -1, -1 };
	size_t sent = 0, got = 0;
	int calls = 0, status = SLURM_ERROR;
	conmgr_hangup_t first = CONMGR_HANGUP_INVALID;
	size_t first_received = 0;
	uint32_t dirs = 0;
	char desc[128];

	snprintf(desc, sizeof(desc),
		 "on_hangup() returns %s for a closed output pipe",
		 slurm_strerror(rc));

	_reset(BIG_BYTES);
	hangup_output_rc = rc;

	ck_assert_int_eq(pipe(in), 0);
	ck_assert_int_eq(pipe(out), 0);
	ck_assert_int_ge(fcntl(in[1], F_SETFL, O_NONBLOCK), 0);
	ck_assert_int_eq(_send_data(in[1], PENDING_INPUT_BYTES, &sent),
			 SEND_OK);
	ck_assert_int_eq(close(out[0]), 0);

	_start(in[0], out[1], &hangup_events);

	if (!fail) {
		ck_assert_msg(_wait_for(&hangup_called),
			      "%s: on_hangup() was not called within %dms",
			      desc, STALL_MS);
		usleep(100 * 1000);

		slurm_mutex_lock(&lock);
		calls = finish_calls;
		slurm_mutex_unlock(&lock);
		ck_assert_msg(
			!calls,
			"%s: on_finish() was called while the input was open",
			desc);

		ck_assert_int_eq(close(in[1]), 0);
		in[1] = -1;
	}

	ck_assert_msg(_wait_for(&finished),
		      "%s: on_finish() was not called within %dms", desc,
		      STALL_MS);

	_stop(desc);

	if (in[1] >= 0)
		close(in[1]);

	slurm_mutex_lock(&lock);
	got = received;
	calls = finish_calls;
	status = finish_status;
	first = hangups[0];
	first_received = hangup_received[0];
	slurm_mutex_unlock(&lock);
	xfree(reply);

	ck_assert_msg(calls == 1, "%s: on_finish() called %d times", desc,
		      calls);
	ck_assert_msg(got == PENDING_INPUT_BYTES,
		      "%s: on_data() got %zu/%d bytes", desc, got,
		      PENDING_INPUT_BYTES);

	dirs = _check_hangups(got, desc);
	ck_assert_msg(
		first == CONMGR_HANGUP_OUTPUT,
		"%s: first on_hangup() got hangup %d instead of the output",
		desc, first);
	ck_assert_msg(
		first_received == PENDING_INPUT_BYTES,
		"%s: on_hangup() of the output after on_data() got %zu/%d bytes of the input that was ready",
		desc, first_received, PENDING_INPUT_BYTES);

	if (fail) {
		ck_assert_msg(
			dirs == DIR_OUTPUT,
			"%s: on_hangup() got directions 0x%x after it failed",
			desc, dirs);
		ck_assert_msg(
			status == rc,
			"%s: on_finish() got status \"%s\" instead of \"%s\"",
			desc, slurm_strerror(status), slurm_strerror(rc));
	} else {
		ck_assert_msg(
			dirs == (DIR_INPUT | DIR_OUTPUT),
			"%s: on_hangup() got directions 0x%x instead of both",
			desc, dirs);
	}
}

END_TEST

/* Write input to the fd in arg until conmgr closes it or the test stops */
static void *_writer(void *arg)
{
	const int fd = *(int *) arg;
	size_t sent = 0;

	for (;;) {
		bool stop;

		slurm_mutex_lock(&lock);
		stop = writer_stop;
		slurm_mutex_unlock(&lock);

		if (stop || (_send_data(fd, (sent + 4096), &sent) != SEND_OK))
			break;
	}

	slurm_mutex_lock(&lock);
	writer_done = true;
	slurm_mutex_unlock(&lock);

	return NULL;
}

/* Input that never pauses must not delay on_hangup() of the output */
START_TEST(test_output_hangup_busy_input)
{
	const int rc = ECONNABORTED;
	int in[2] = { -1, -1 }, out[2] = { -1, -1 };
	int calls = 0, status = SLURM_ERROR;
	conmgr_hangup_t first = CONMGR_HANGUP_INVALID;
	bool while_writing = false;
	pthread_t tid;
	char desc[128];

	snprintf(
		desc, sizeof(desc),
		"on_hangup() returns %s for a closed output pipe while the peer keeps writing",
		slurm_strerror(rc));

	_reset(BIG_BYTES);
	hangup_output_rc = rc;
	on_data_delay_us = 1000;

	ck_assert_int_eq(pipe(in), 0);
	ck_assert_int_eq(pipe(out), 0);
	ck_assert_int_ge(fcntl(in[1], F_SETFL, O_NONBLOCK), 0);
	ck_assert_int_eq(close(out[0]), 0);

	_start(in[0], out[1], &hangup_events);
	ck_assert_int_eq(pthread_create(&tid, NULL, _writer, &in[1]), 0);

	ck_assert_msg(_wait_for(&hangup_called),
		      "%s: on_hangup() was not called within %dms", desc,
		      STALL_MS);
	ck_assert_msg(_wait_for(&finished),
		      "%s: on_finish() was not called within %dms", desc,
		      STALL_MS);

	slurm_mutex_lock(&lock);
	writer_stop = true;
	slurm_mutex_unlock(&lock);
	ck_assert_int_eq(pthread_join(tid, NULL), 0);

	_stop(desc);
	close(in[1]);

	slurm_mutex_lock(&lock);
	calls = finish_calls;
	status = finish_status;
	first = hangups[0];
	while_writing = hangup_while_writing;
	slurm_mutex_unlock(&lock);
	xfree(reply);

	ck_assert_msg(while_writing,
		      "%s: writer stopped before on_hangup() was called", desc);
	ck_assert_msg(calls == 1, "%s: on_finish() called %d times", desc,
		      calls);
	ck_assert_msg(
		first == CONMGR_HANGUP_OUTPUT,
		"%s: first on_hangup() got hangup %d instead of the output",
		desc, first);
	ck_assert_msg(status == rc,
		      "%s: on_finish() got status \"%s\" instead of \"%s\"",
		      desc, slurm_strerror(status), slurm_strerror(rc));
}

END_TEST

/*
 * Write complete work waits for the peer to read the reply (_i=0) or for the
 * output pipe to close (_i=1)
 */
START_TEST(test_write_complete)
{
	const bool closed_pipe = _i;
	/* conmgr reads in[0] and writes out[1] while the peer has the others */
	int in[2] = { -1, -1 }, out[2] = { -1, -1 };
	int calls = 0, work_calls = 0;
	conmgr_work_status_t work_status = CONMGR_WORK_STATUS_INVALID;
	bool ran = false;
	char desc[128];

	snprintf(desc, sizeof(desc), "write complete work with %s",
		 (closed_pipe ? "a closed output pipe" :
				"a peer reading the reply"));

	_reset(BIG_BYTES);
	queue_write_complete = true;

	if (closed_pipe) {
		ck_assert_int_eq(pipe(in), 0);
		ck_assert_int_eq(pipe(out), 0);
	} else {
		ck_assert_int_eq(socketpair(AF_UNIX, SOCK_STREAM, 0, in), 0);
		out[0] = in[1];
		out[1] = in[0];
	}
	ck_assert_int_ge(fcntl(out[0], F_SETFL, O_NONBLOCK), 0);

	_start(in[0], out[1], &events);

	_wait_for_reply(out[0], BIG_BYTES, desc);

	slurm_mutex_lock(&lock);
	ran = write_complete;
	slurm_mutex_unlock(&lock);
	ck_assert_msg(!ran, "%s: work ran while the reply was pending", desc);

	if (closed_pipe) {
		ck_assert_int_eq(close(out[0]), 0);
		ck_assert_msg(
			_wait_for(&write_complete),
			"%s: work did not run within %dms after the output closed",
			desc, STALL_MS);
		ck_assert_int_eq(close(in[1]), 0);
	} else {
		_read_reply(out[0], BIG_BYTES, false, desc);
		ck_assert_msg(
			_wait_for(&write_complete),
			"%s: work did not run within %dms after the peer read the reply",
			desc, STALL_MS);
		ck_assert_int_eq(shutdown(in[1], SHUT_WR), 0);
	}

	ck_assert_msg(_wait_for(&finished),
		      "%s: on_finish() was not called within %dms", desc,
		      STALL_MS);

	_stop(desc);

	if (!closed_pipe)
		close(in[1]);

	slurm_mutex_lock(&lock);
	calls = finish_calls;
	work_calls = write_complete_calls;
	work_status = write_complete_status;
	slurm_mutex_unlock(&lock);
	xfree(reply);

	ck_assert_msg(calls == 1, "%s: on_finish() called %d times", desc,
		      calls);
	ck_assert_msg(work_calls == 1, "%s: work ran %d times", desc,
		      work_calls);
	ck_assert_msg(work_status == CONMGR_WORK_STATUS_RUN,
		      "%s: work ran with status %s", desc,
		      conmgr_work_status_string(work_status));
}

END_TEST

/* Extraction hands over the file descriptors in a conn_t */
static void _init_conn(void)
{
	xfree(slurm_conf.tls_type);
	slurm_conf.tls_type = xstrdup("tls/none");
	xfree(slurm_conf.plugindir);
	slurm_conf.plugindir = xstrdup(default_plugin_path);
	ck_assert_int_eq(conn_g_init(), SLURM_SUCCESS);
}

/*
 * Peer sends input while the extract waits for a blocked write (_i=0) or the
 * write fails before the extract (_i=1)
 */
START_TEST(test_extract)
{
	const bool write_fails = _i;
	int sv[2] = { -1, -1 }, in[2] = { -1, -1 };
	int calls = 0, extract_rc = SLURM_ERROR, fd = -1;
	size_t sent = 0, got = 0;
	conn_t *conn = NULL;
	conmgr_work_status_t status = CONMGR_WORK_STATUS_INVALID;
	char desc[128];

	snprintf(desc, sizeof(desc), "extract %s",
		 (write_fails ? "after a failed write" :
				"while a write is blocked"));

	_reset(write_fails ? 1 : BIG_BYTES);
	queue_extract = true;
	_init_conn();

	if (write_fails) {
		int out_fd = -1;

		ck_assert_int_eq(pipe(in), 0);
		ck_assert_int_ge((out_fd = open("/dev/full", O_WRONLY)), 0);
		_start(in[0], out_fd, &events);
	} else {
		ck_assert_int_eq(socketpair(AF_UNIX, SOCK_STREAM, 0, sv), 0);
		ck_assert_int_ge(fcntl(sv[1], F_SETFL, O_NONBLOCK), 0);
		_start(sv[0], sv[0], &events);

		_wait_for_reply(sv[1], BIG_BYTES, desc);
		ck_assert_int_eq(_send_data(sv[1], PENDING_INPUT_BYTES, &sent),
				 SEND_OK);

		/* Let conmgr find the input before the reply is drained */
		usleep(100 * 1000);

		_read_reply(sv[1], BIG_BYTES, false, desc);
	}

	ck_assert_msg(_wait_for(&extracted),
		      "%s: extract callback was not called within %dms", desc,
		      STALL_MS);

	slurm_mutex_lock(&lock);
	conn = extract_conn;
	status = extract_status;
	got = received;
	slurm_mutex_unlock(&lock);

	if (write_fails) {
		ck_assert_msg(!conn, "%s: extract callback got a connection",
			      desc);
		ck_assert_msg(status == CONMGR_WORK_STATUS_CANCELLED,
			      "%s: extract callback got status %s", desc,
			      conmgr_work_status_string(status));
	} else {
		unsigned char buf[PENDING_INPUT_BYTES];
		ssize_t rc;

		ck_assert_msg(conn, "%s: extract callback got no connection",
			      desc);
		ck_assert_msg(status != CONMGR_WORK_STATUS_CANCELLED,
			      "%s: extract callback got status %s", desc,
			      conmgr_work_status_string(status));
		ck_assert_msg(
			!got,
			"%s: on_data() got %zu bytes meant for the new owner",
			desc, got);

		ck_assert_int_ge((fd = conn_g_get_fd(conn)), 0);
		rc = recv(fd, buf, sizeof(buf), MSG_DONTWAIT);
		ck_assert_msg(
			rc == PENDING_INPUT_BYTES,
			"%s: read() of the extracted fd got %zd/%d bytes: %m",
			desc, rc, PENDING_INPUT_BYTES);
		for (int i = 0; i < PENDING_INPUT_BYTES; i++)
			if (buf[i] != _pattern(i))
				ck_abort_msg(
					"%s: bad byte at offset %d of the extracted fd",
					desc, i);

		conn_g_destroy(conn, true);
	}

	ck_assert_msg(_wait_for(&finished),
		      "%s: on_finish() was not called within %dms", desc,
		      STALL_MS);

	_stop(desc);

	if (sv[1] >= 0)
		close(sv[1]);
	if (in[1] >= 0)
		close(in[1]);

	slurm_mutex_lock(&lock);
	calls = extract_calls;
	extract_rc = queue_extract_rc;
	slurm_mutex_unlock(&lock);
	xfree(reply);
	conn_g_fini();

	ck_assert_msg(extract_rc == SLURM_SUCCESS,
		      "%s: conmgr_queue_extract_con_fd() failed: %s", desc,
		      slurm_strerror(extract_rc));
	ck_assert_msg(calls == 1, "%s: extract callback called %d times", desc,
		      calls);
}

END_TEST

/* Wait for conmgr to write the reply to a regular file and check it */
static void _check_file(int fd, const char *desc)
{
	unsigned char *buf = xmalloc(BIG_BYTES);
	struct stat st = { 0 };
	ssize_t rc;

	for (int i = 0; i < (STALL_MS / 10); i++) {
		ck_assert_int_eq(fstat(fd, &st), 0);
		if (st.st_size >= BIG_BYTES)
			break;
		usleep(10 * 1000);
	}

	ck_assert_msg(st.st_size == BIG_BYTES,
		      "%s: file has %jd/%d bytes of the reply after %dms", desc,
		      (intmax_t) st.st_size, BIG_BYTES, STALL_MS);
	rc = pread(fd, buf, BIG_BYTES, 0);
	ck_assert_msg(rc == BIG_BYTES, "%s: pread() got %zd/%d bytes: %m", desc,
		      rc, BIG_BYTES);
	ck_assert_msg(!memcmp(buf, reply, BIG_BYTES),
		      "%s: file has bytes that were never written", desc);

	xfree(buf);
}

/*
 * epoll can not poll a regular file as a separate output without
 * on_connection() (_i=0) or as both input and output (_i=1)
 */
START_TEST(test_unsupported_polling)
{
	const bool shared = _i;
	char path[] = "/tmp/test_half_close.XXXXXX";
	int in[2] = { -1, -1 }, fd = -1, check_fd = -1;
	size_t sent = 0, got = 0;
	int calls = 0, write_rc = SLURM_ERROR;
	bool bad = false;
	conmgr_fd_ref_t *ref = NULL;
	char desc[128];

	snprintf(desc, sizeof(desc), "regular file as %s",
		 (shared ? "input and output" :
			   "output without on_connection()"));

	_reset(BIG_BYTES);

	ck_assert_int_ge((fd = mkstemp(path)), 0);
	ck_assert_int_ge((check_fd = open(path, O_RDONLY)), 0);
	ck_assert_int_eq(unlink(path), 0);

	if (shared) {
		_start(fd, fd, &events);
		_check_file(check_fd, desc);
	} else {
		ck_assert_int_eq(pipe(in), 0);
		_start(in[0], fd, &ref_events);

		ck_assert_int_eq(_send_data(in[1], PENDING_INPUT_BYTES, &sent),
				 SEND_OK);
		ck_assert_msg(_wait_for(&data_ref_set),
			      "%s: on_data() was not called within %dms", desc,
			      STALL_MS);

		/* Let conmgr wait for input so that only the reply wakes it */
		usleep(100 * 1000);

		slurm_mutex_lock(&lock);
		ref = data_ref;
		slurm_mutex_unlock(&lock);

		write_rc = conmgr_con_queue_write_data(ref, reply, BIG_BYTES);
		ck_assert_msg(write_rc == SLURM_SUCCESS,
			      "%s: conmgr_con_queue_write_data() failed: %s",
			      desc, slurm_strerror(write_rc));
		_check_file(check_fd, desc);

		conmgr_fd_free_ref(&ref);
		ck_assert_int_eq(close(in[1]), 0);
	}

	/* on_finish() gets the arg returned by on_connection() */
	if (shared)
		ck_assert_msg(_wait_for(&finished),
			      "%s: on_finish() was not called within %dms",
			      desc, STALL_MS);

	_stop(desc);
	close(check_fd);

	slurm_mutex_lock(&lock);
	got = received;
	bad = bad_data;
	calls = finish_calls;
	write_rc = queue_write_rc;
	slurm_mutex_unlock(&lock);
	xfree(reply);

	ck_assert_msg(!bad, "%s: on_data() got bytes that were never sent",
		      desc);

	if (shared) {
		ck_assert_msg(calls == 1, "%s: on_finish() called %d times",
			      desc, calls);
		ck_assert_msg(write_rc == SLURM_SUCCESS,
			      "%s: conmgr_queue_write_data() failed: %s", desc,
			      slurm_strerror(write_rc));
		ck_assert_msg(!got, "%s: on_data() got %zu bytes", desc, got);
	} else {
		ck_assert_msg(got == PENDING_INPUT_BYTES,
			      "%s: on_data() got %zu/%d bytes", desc, got,
			      PENDING_INPUT_BYTES);
	}
}

END_TEST

#endif /* >= 27.05 */

int main(void)
{
	int number_failed;
	Suite *s;
	TCase *tc;
	SRunner *sr;

	s = suite_create("half_close");
	tc = tcase_create("half_close");
	tcase_add_unchecked_fixture(tc, setup, teardown);

#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(27, 5, 0)
	/* Catch hangs outside of the STALL_MS waits */
	tcase_set_timeout(tc, 5);
	tcase_add_loop_test(tc, test_half_close, 0, SHARED_FD_TESTS);
	tcase_add_loop_test(tc, test_half_close_poll, 0, SHARED_FD_TESTS);
	tcase_add_loop_test(tc, test_half_close_hangup, 0, SHARED_FD_TESTS);
	tcase_add_loop_test(tc, test_shut_rd_after_blocked_write, 0,
			    ARRAY_SIZE(in_sizes));
	tcase_add_loop_test(tc, test_shut_rd_after_blocked_write_poll, 0,
			    ARRAY_SIZE(in_sizes));
	tcase_add_loop_test(tc, test_half_close_split, 0, SPLIT_FD_TESTS);
	tcase_add_loop_test(tc, test_half_close_split_hangup, 0,
			    SPLIT_FD_TESTS);
	tcase_add_loop_test(tc, test_half_close_split_poll, 0, SPLIT_FD_TESTS);
	tcase_add_loop_test(tc, test_closed_pipe, 0, CLOSED_PIPE_TESTS);
	tcase_add_loop_test(tc, test_closed_pipe_poll, 0, CLOSED_PIPE_TESTS);
	tcase_add_loop_test(tc, test_closed_pipe_hangup, 0, CLOSED_PIPE_TESTS);
	tcase_add_loop_test(tc, test_output_hangup, 0, 2);
	tcase_add_loop_test(tc, test_write_complete, 0, 2);
	tcase_add_loop_test(tc, test_extract, 0, 2);
	tcase_add_loop_test(tc, test_unsupported_polling, 0, 2);
	tcase_add_test(tc, test_output_hangup_busy_input);
#endif
	suite_add_tcase(s, tc);

	sr = srunner_create(s);
	srunner_run_all(sr, CK_ENV);
	number_failed = srunner_ntests_failed(sr);
	srunner_free(sr);

	return (number_failed == 0) ? EXIT_SUCCESS : EXIT_FAILURE;
}
