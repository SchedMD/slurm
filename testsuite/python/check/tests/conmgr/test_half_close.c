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
#include <sys/socket.h>
#include <unistd.h>

#include "slurm/slurm_errno.h"

#include "src/common/log.h"
#include "src/common/macros.h"
#include "src/common/pack.h"
#include "src/common/read_config.h"
#include "src/common/xmalloc.h"

#include "src/conmgr/conmgr.h"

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

/* Hash of the whole offset to catch lost, duplicated or reordered blocks */
static unsigned char _pattern(size_t offset)
{
	return ((uint32_t) (offset * 2654435761u)) >> 24;
}

static void *_on_connection(conmgr_callback_args_t conmgr_args, void *arg)
{
	int rc = SLURM_SUCCESS;

	/* Queue the reply before any data was read */
	if (reply_bytes)
		rc = conmgr_queue_write_data(conmgr_args.con, reply,
					     reply_bytes);

	slurm_mutex_lock(&lock);
	queue_write_rc = rc;
	slurm_mutex_unlock(&lock);

	return arg;
}

static int _on_data(conmgr_callback_args_t conmgr_args, void *arg)
{
	buf_t *in = conmgr_fd_shadow_in_buffer(conmgr_args.con);
	const unsigned char *data = (const unsigned char *) get_buf_data(in);
	const size_t bytes = size_buf(in);
	bool bad = false;

	slurm_mutex_lock(&lock);
	for (size_t i = 0; i < bytes; i++)
		if (data[i] != _pattern(received + i))
			bad = true;

	received += bytes;
	bad_data |= bad;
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

/* Read all of the reply until EOF and check every byte */
static void _read_reply(int fd, size_t expected, const char *desc)
{
	size_t total = 0;
	unsigned char chunk[64 * 1024];

	for (;;) {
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

		if ((rc = read(fd, chunk, sizeof(chunk))) < 0) {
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
	reply_bytes = bytes;
	reply = (bytes ? xmalloc(bytes) : NULL);
	for (size_t i = 0; i < bytes; i++)
		reply[i] = _pattern(i);
}

/* Start conmgr with a connection reading input_fd and writing output_fd */
static void _start(int input_fd, int output_fd)
{
	static const conmgr_events_t events = {
		.on_connection = _on_connection,
		.on_data = _on_data,
		.on_finish = _on_finish,
	};

	/* writev() to a closed peer must fail with EPIPE instead of a signal */
	xsignal_ignore(SIGPIPE);

	workerpool_init(0, 0, NULL);
	conmgr_init(0);
	ck_assert_int_eq(conmgr_process_fd(CON_TYPE_RAW,
					   &conmgr_timeouts_disabled, input_fd,
					   output_fd, &events, 0, NULL, 0, NULL,
					   &con_arg),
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
 */
static void _test_shared_fd(int i, bool shut_rd_late)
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
		 "%s%s with %zu bytes of input and %zu bytes of reply",
		 peer_close_names[close_type],
		 (shut_rd_late ? " after a blocked write" : ""), in_bytes,
		 reply_size);

	_reset(reply_size);

	ck_assert_int_eq(socketpair(AF_UNIX, SOCK_STREAM, 0, sv), 0);
	ck_assert_int_ge(fcntl(sv[1], F_SETFL, O_NONBLOCK), 0);

	_start(sv[0], sv[0]);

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
		_read_reply(sv[1], reply_size, desc);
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
}

START_TEST(test_half_close)
{
	_test_shared_fd(_i, false);
}

END_TEST

START_TEST(test_half_close_poll)
{
	/* Each test runs in a new process before conmgr_init() was called */
	ck_assert_int_eq(conmgr_set_params(CONMGR_PARAM_POLL_ONLY),
			 SLURM_SUCCESS);
	_test_shared_fd(_i, false);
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
	_test_shared_fd(_shut_rd_big_reply(_i), true);
}

END_TEST

START_TEST(test_shut_rd_after_blocked_write_poll)
{
	ck_assert_int_eq(conmgr_set_params(CONMGR_PARAM_POLL_ONLY),
			 SLURM_SUCCESS);
	_test_shared_fd(_shut_rd_big_reply(_i), true);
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
 */
static void _test_split(int i)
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
		 "%s with %zu bytes of input and %zu bytes of reply",
		 split_close_names[close_type], in_bytes, reply_size);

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

	_start(in[0], out[0]);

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
		_read_reply(out[1], reply_size, desc);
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
}

START_TEST(test_half_close_split)
{
	_test_split(_i);
}

END_TEST

START_TEST(test_half_close_split_poll)
{
	/* Each test runs in a new process before conmgr_init() was called */
	ck_assert_int_eq(conmgr_set_params(CONMGR_PARAM_POLL_ONLY),
			 SLURM_SUCCESS);
	_test_split(_i);
}

END_TEST

/* Permutations of closing the output pipe before or after conmgr writes */
#define CLOSED_PIPE_TESTS (2 * ARRAY_SIZE(in_sizes) * ARRAY_SIZE(reply_sizes))

/* Peer closes the output pipe and then sends all of the input */
static void _test_closed_pipe(int i)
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
		"close(output pipe) %s write with %zu bytes of input and %zu bytes of reply",
		(before ? "before" : "after"), in_bytes, reply_size);

	_reset(reply_size);

	ck_assert_int_eq(pipe(in), 0);
	ck_assert_int_eq(pipe(out), 0);
	ck_assert_int_ge(fcntl(in[1], F_SETFL, O_NONBLOCK), 0);

	if (before)
		ck_assert_int_eq(close(out[0]), 0);

	_start(in[0], out[1]);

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
}

START_TEST(test_closed_pipe)
{
	_test_closed_pipe(_i);
}

END_TEST

START_TEST(test_closed_pipe_poll)
{
	/* Each test runs in a new process before conmgr_init() was called */
	ck_assert_int_eq(conmgr_set_params(CONMGR_PARAM_POLL_ONLY),
			 SLURM_SUCCESS);
	_test_closed_pipe(_i);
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
	tcase_add_loop_test(tc, test_shut_rd_after_blocked_write, 0,
			    ARRAY_SIZE(in_sizes));
	tcase_add_loop_test(tc, test_shut_rd_after_blocked_write_poll, 0,
			    ARRAY_SIZE(in_sizes));
	tcase_add_loop_test(tc, test_half_close_split, 0, SPLIT_FD_TESTS);
	tcase_add_loop_test(tc, test_half_close_split_poll, 0, SPLIT_FD_TESTS);
	tcase_add_loop_test(tc, test_closed_pipe, 0, CLOSED_PIPE_TESTS);
	tcase_add_loop_test(tc, test_closed_pipe_poll, 0, CLOSED_PIPE_TESTS);
#endif
	suite_add_tcase(s, tc);

	sr = srunner_create(s);
	srunner_run_all(sr, CK_ENV);
	number_failed = srunner_ntests_failed(sr);
	srunner_free(sr);

	return (number_failed == 0) ? EXIT_SUCCESS : EXIT_FAILURE;
}
