/*****************************************************************************\
 *  test_148_1.c - Test conmgr
\*****************************************************************************/

/* _GNU_SOURCE is required for unshare() */
#define _GNU_SOURCE
#include <check.h>

#include <fcntl.h>
#include <sys/socket.h>
#include <unistd.h>

#include "src/common/log.h"
#include "src/common/read_config.h"
#include "src/common/slurm_protocol_api.h"

#include "src/conmgr/conmgr.h"
#include "src/conmgr/mgr.h"

#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 11, 0)
/* Issue 50528: conmgr redesigned */
#include "src/common/workerpool.h"
#include "src/common/xmalloc.h"
#include "src/interfaces/tls.h"
#endif

static slurm_addr_t listen_addr = { 0 };

#if defined(__linux__)
static void setup(void)
{
	int fd;
	char buffer[1024] = { 0 };
	uid_t uid = getuid();
	uid_t gid = getgid();
	log_options_t log_opts = LOG_OPTS_INITIALIZER;
	const char *debug_env = getenv("SLURM_DEBUG");
	const char *debug_flags_env = getenv("SLURM_DEBUG_FLAGS");

	/* Setup logging */
	if (debug_env)
		log_opts.stderr_level = log_string2num(debug_env);
	if (debug_flags_env)
		debug_str2flags(debug_flags_env, &slurm_conf.debug_flags);
	log_init("conmgr-test", log_opts, 0, NULL);

	/* Set the listen_addr */
	slurm_set_addr(&listen_addr, 80, "localhost");

	/* Create new network namespace */
	ck_assert(!unshare(CLONE_NEWNET | CLONE_NEWUSER));

	/* Map to root user/group */
	fd = open("/proc/self/uid_map", O_WRONLY);
	ck_assert(snprintf(buffer, ARRAY_SIZE(buffer), "0 %d 1", uid) > 0);
	ck_assert(write(fd, buffer, strlen(buffer)) == strlen(buffer));
	ck_assert(!close(fd));

	fd = open("/proc/self/gid_map", O_WRONLY);
	ck_assert(snprintf(buffer, ARRAY_SIZE(buffer), "0 %d 1", gid) > 0);
	ck_assert(write(fd, buffer, strlen(buffer) == strlen(buffer)));
	ck_assert(!close(fd));

	static const char STR_DENY[] = "deny";
	fd = open("/proc/self/setgroups", O_WRONLY);
	ck_assert(fd >= 0);
	ck_assert(write(fd, STR_DENY, strlen(STR_DENY)) == strlen(STR_DENY));
	ck_assert(!close(fd));

	/* Activate loopback in network namespace */
	ck_assert(!system("ip link set lo up"));
}
#else
static void setup(void)
{
	/* do nothing */
}
#endif

static void teardown(void)
{
	log_fini();
}

START_TEST(test_params)
{
	ck_assert(!conmgr_set_params("CONMGR_MAX_CONNECTIONS=3484"));
	ck_assert(mgr.conf_max_connections == 3484);

	ck_assert(!conmgr_set_params(
		"CONMGR_WAIT_WRITE_DELAY=845,,,,CONMGR_QUIESCE_TIMEOUT=3838"));

#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(27, 5, 0)
	/* CONMGR_WAIT_WRITE_DELAY was removed in 27.05 and is now ignored */
	ck_assert(mgr.timeouts.quiesce.tv_sec == 3838);
	ck_assert(!mgr.timeouts.quiesce.tv_nsec);
#elif SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 5, 0)
	ck_assert(mgr.timeouts.write_complete.tv_sec == 845);
	ck_assert(!mgr.timeouts.write_complete.tv_nsec);
	ck_assert(mgr.timeouts.quiesce.tv_sec == 3838);
	ck_assert(!mgr.timeouts.quiesce.tv_nsec);
#else 	/* Issue 50812: Convert all timeouts in conmgr to conmgr_timeouts_t.*/
	ck_assert(mgr.conf_delay_write_complete == 845);
	ck_assert(mgr.quiesce.conf_timeout.tv_sec == 3838);
#endif

	ck_assert(!conmgr_set_params(",,CONMGR_READ_TIMEOUT=9858,,,,,"));

#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26,5,0)
	ck_assert(mgr.timeouts.read.tv_sec == 9858);
	ck_assert(!mgr.timeouts.read.tv_nsec);
#else 	/* Issue 50812: Convert all timeouts in conmgr to conmgr_timeouts_t.*/
	ck_assert(mgr.conf_read_timeout.tv_sec == 9858);
#endif

	ck_assert(!conmgr_set_params(
		"CONMGR_WRITE_TIMEOUT=3483,CONMGR_CONNECT_TIMEOUT=984"));

#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26,5,0)
	ck_assert(mgr.timeouts.write.tv_sec == 3483);
	ck_assert(!mgr.timeouts.write.tv_nsec);
	ck_assert(mgr.timeouts.connect.tv_sec == 984);
	ck_assert(!mgr.timeouts.connect.tv_nsec);
#else 	/* Issue 50812: Convert all timeouts in conmgr to conmgr_timeouts_t.*/
	ck_assert(mgr.conf_write_timeout.tv_sec == 3483);
	ck_assert(mgr.conf_connect_timeout.tv_sec == 984);
#endif
}

END_TEST

#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(27, 5, 0)
/* conmgr_init() raises max connections to at least 10 starting at 27.05 */
static const struct {
	int requested;
	int expected;
} max_connections_tests[] = {
	{ 1, 10 },
	{ 9, 10 },
	{ 10, 10 },
	{ 11, 11 },
};

START_TEST(test_max_connections_arg)
{
	conmgr_init(max_connections_tests[_i].requested);
	ck_assert_int_eq(mgr.max_connections,
			 max_connections_tests[_i].expected);
	conmgr_fini();
}

END_TEST

START_TEST(test_max_connections_param)
{
	char params[64];

	ck_assert_int_gt(snprintf(params, sizeof(params), "%s%d",
				  CONMGR_PARAM_MAX_CONN,
				  max_connections_tests[_i].requested),
			 0);
	ck_assert(!conmgr_set_params(params));
	conmgr_init(0);
	ck_assert_int_eq(mgr.max_connections,
			 max_connections_tests[_i].expected);
	conmgr_fini();
}

END_TEST
#endif

/* Issue 51358: watch() early shutdown wakeup fixed in 26.11 */
START_TEST(test_watch_shutdown_before_start)
{
	pthread_t thread;

	/* The default manager has shutdown requested and needs no workers. */
	ck_assert(mgr.shutdown_requested);

	slurm_mutex_lock(&mgr.mutex);
	ck_assert_int_eq(pthread_create(&mgr.watch_thread, NULL, watch, NULL),
			 0);
	thread = mgr.watch_thread;

	if (_i == 0) {
		/* Holding the mutex forces watch() to start after the waiter. */
		while (mgr.watch_thread)
			EVENT_WAIT(&mgr.watch_return, &mgr.mutex);
	}
	slurm_mutex_unlock(&mgr.mutex);

	ck_assert_int_eq(pthread_join(thread, NULL), 0);
	ck_assert(!mgr.watch_thread);
	wait_for_watch();
}

END_TEST

START_TEST(test_reinit)
{
#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 11, 0)
	conmgr_init(0);
	ck_assert(conmgr_enabled());
	conmgr_init(0);
	ck_assert(conmgr_enabled());
	conmgr_fini();
	ck_assert(conmgr_enabled());
	conmgr_request_shutdown();
	ck_assert(conmgr_enabled());
	conmgr_init(0);
	ck_assert(conmgr_enabled());
	conmgr_fini();
	ck_assert(conmgr_enabled());
	conmgr_fini();
	ck_assert(conmgr_enabled());
	conmgr_request_shutdown();
	ck_assert(conmgr_enabled());
#elif SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(25, 11, 0)
	conmgr_init(0, 0, 0);
	ck_assert(conmgr_enabled());
	conmgr_init(0, 0, 0);
	ck_assert(conmgr_enabled());
	conmgr_fini();
	ck_assert(conmgr_enabled());
	conmgr_request_shutdown();
	ck_assert(conmgr_enabled());
	conmgr_init(0, 0, 0);
	ck_assert(conmgr_enabled());
	conmgr_fini();
	ck_assert(conmgr_enabled());
	conmgr_fini();
	ck_assert(conmgr_enabled());
	conmgr_request_shutdown();
	ck_assert(conmgr_enabled());
#else
	ck_abort_msg("conmgr_init() has different arguments for versions < 25.11");
#endif
}

END_TEST

#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 5, 0)
static int shutdown_arg = 0;
static bool on_finish_called = false;
static slurm_err_t on_finish_status_code = SLURM_SUCCESS;

static void *_shutdown_on_connection(conmgr_callback_args_t conmgr_args,
				     void *arg)
{
	/*
	 * The connection is established and tracked by conmgr now. Request a
	 * shutdown so that close_all_connections() tears it down while it is
	 * still open, which is what should set SLURM_SHUTTING_DOWN.
	 */
	conmgr_request_shutdown();
	return arg;
}

static int _noop_on_data(conmgr_callback_args_t conmgr_args, void *arg)
{
	return SLURM_SUCCESS;
}

static void _capture_on_finish(conmgr_callback_args_t conmgr_args, void *arg)
{
	on_finish_called = true;
	on_finish_status_code = conmgr_args.status_code;
}

START_TEST(test_status_code_on_shutdown)
{
	static const conmgr_events_t events = {
		.on_connection = _shutdown_on_connection,
		.on_data = _noop_on_data,
		.on_finish = _capture_on_finish,
	};
	int sv[2] = { -1, -1 };

	on_finish_called = false;
	on_finish_status_code = SLURM_SUCCESS;

	ck_assert_int_eq(socketpair(AF_UNIX, SOCK_STREAM, 0, sv), 0);

#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 11, 0)
	/* Issue 50528: conmgr redesigned */
	workerpool_init(0, 0, NULL);
	conmgr_init(0);
#else
	conmgr_init(0, 0, 0);
#endif

	/* Hand one end of the socketpair to conmgr as a peer connection */
	ck_assert_int_eq(conmgr_process_fd(CON_TYPE_RAW,
					   &conmgr_timeouts_disabled, sv[0],
					   sv[0], &events, 0, NULL, 0, NULL,
					   &shutdown_arg),
			 SLURM_SUCCESS);

	/*
	 * Blocks until the shutdown requested from on_connection tears the
	 * connection down. conmgr_fini() guarantees all workers (and thus the
	 * on_finish callback) have completed before it returns.
	 */
	ck_assert_int_eq(conmgr_run(true), SLURM_SUCCESS);
	conmgr_fini();
#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 11, 0)
	workerpool_fini();
#endif

	ck_assert(on_finish_called);
#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 11, 0)
	/* Ticket 24952: SLURM_SHUTTING_DOWN added in 26.11+ */
	ck_assert_int_eq(on_finish_status_code, SLURM_SHUTTING_DOWN);
#else
	ck_assert_int_eq(on_finish_status_code, SLURM_SUCCESS);
#endif

	close(sv[1]);
}

END_TEST
#endif

#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 11, 0)
/* Issue 51078: on_quiesce() added */
static pthread_mutex_t quiesce_lock = PTHREAD_MUTEX_INITIALIZER;
static int quiesce_new_arg = 0;
static int quiesce_con_arg = 0;
static int on_quiesce_calls = 0;
static int on_quiesce_rc = SLURM_SUCCESS;
static void *on_quiesce_arg = NULL;
static int connection_calls = 0;
static int quiesce_fd_rc = SLURM_SUCCESS;
static bool consume_data = true;
static int data_calls = 0;
static int barrier_calls = 0;
static int finish_calls = 0;
static slurm_err_t finish_status_code = SLURM_SUCCESS;
static conmgr_fd_ref_t *quiesce_ref = NULL;
static bool hold_on_quiesce = false;
static pthread_cond_t hold_on_quiesce_cond = PTHREAD_COND_INITIALIZER;

static void _quiesce_test_init(int rc, bool consume, const char *params,
			       int sv[2])
{
	on_quiesce_calls = 0;
	on_quiesce_rc = rc;
	on_quiesce_arg = NULL;
	connection_calls = 0;
	quiesce_fd_rc = SLURM_SUCCESS;
	consume_data = consume;
	data_calls = 0;
	barrier_calls = 0;
	finish_calls = 0;
	finish_status_code = SLURM_SUCCESS;
	hold_on_quiesce = false;

	ck_assert_int_eq(socketpair(AF_UNIX, SOCK_STREAM, 0, sv), 0);

	if (params)
		ck_assert(!conmgr_set_params(params));

	workerpool_init(0, 0, NULL);
	conmgr_init(0);
}

static void _quiesce_test_fini(int sv[2])
{
	conmgr_request_shutdown();
	conmgr_fini();
	workerpool_fini();

	if (sv[1] >= 0)
		close(sv[1]);
}

/* Wait up to 2 seconds for counter to reach count */
static bool _wait_for(const int *counter, int count)
{
	for (int i = 0; i < 2000; i++) {
		int value;

		slurm_mutex_lock(&quiesce_lock);
		value = *counter;
		slurm_mutex_unlock(&quiesce_lock);

		if (value >= count)
			return true;

		usleep(1000);
	}

	return false;
}

/* Return an arg that differs from new_arg to catch the wrong one reaching us */
static void *_return_arg_on_connection(conmgr_callback_args_t conmgr_args,
				       void *arg)
{
	slurm_mutex_lock(&quiesce_lock);
	connection_calls++;
	slurm_mutex_unlock(&quiesce_lock);

	return &quiesce_con_arg;
}

/* Keep a reference to quiesce the connection from the test */
static void *_ref_on_connection(conmgr_callback_args_t conmgr_args, void *arg)
{
	slurm_mutex_lock(&quiesce_lock);
	quiesce_ref = conmgr_fd_new_ref(conmgr_args.con);
	connection_calls++;
	slurm_mutex_unlock(&quiesce_lock);

	return &quiesce_con_arg;
}

static int _count_on_quiesce(conmgr_callback_args_t conmgr_args, void *arg)
{
	int rc;

	slurm_mutex_lock(&quiesce_lock);
	on_quiesce_calls++;
	on_quiesce_arg = arg;
	rc = on_quiesce_rc;
	slurm_mutex_unlock(&quiesce_lock);

	return rc;
}

static int _count_on_data(conmgr_callback_args_t conmgr_args, void *arg)
{
	bool consume;

	slurm_mutex_lock(&quiesce_lock);
	consume = consume_data;
	slurm_mutex_unlock(&quiesce_lock);

	if (consume) {
		buf_t *in = conmgr_fd_shadow_in_buffer(conmgr_args.con);

		conmgr_fd_mark_consumed_in_buffer(conmgr_args.con,
						  size_buf(in));
		FREE_NULL_BUFFER(in);
	}

	slurm_mutex_lock(&quiesce_lock);
	data_calls++;
	slurm_mutex_unlock(&quiesce_lock);

	return SLURM_SUCCESS;
}

static void _record_on_finish(conmgr_callback_args_t conmgr_args, void *arg)
{
	slurm_mutex_lock(&quiesce_lock);
	finish_calls++;
	finish_status_code = conmgr_args.status_code;
	slurm_mutex_unlock(&quiesce_lock);
}

static void _mark_barrier(conmgr_callback_args_t conmgr_args, void *arg)
{
	slurm_mutex_lock(&quiesce_lock);
	barrier_calls++;
	slurm_mutex_unlock(&quiesce_lock);
}

/* Quiesce only this connection so the peer's pending byte is held */
static void *_quiesce_on_connection(conmgr_callback_args_t conmgr_args,
				    void *arg)
{
	int rc = conmgr_quiesce_fd(conmgr_args.con);

	slurm_mutex_lock(&quiesce_lock);
	quiesce_fd_rc = rc;
	quiesce_ref = conmgr_fd_new_ref(conmgr_args.con);
	connection_calls++;
	slurm_mutex_unlock(&quiesce_lock);

	return &quiesce_con_arg;
}

static void _unquiesce_ref(void)
{
	conmgr_fd_ref_t *ref = NULL;

	slurm_mutex_lock(&quiesce_lock);
	SWAP(ref, quiesce_ref);
	slurm_mutex_unlock(&quiesce_lock);

	if (ref && conmgr_unquiesce_con(ref)) {
		slurm_mutex_lock(&quiesce_lock);
		quiesce_fd_rc = SLURM_ERROR;
		slurm_mutex_unlock(&quiesce_lock);
	}

	conmgr_fd_free_ref(&ref);
}

/* Count the call, then return only once the test releases it */
static int _held_on_quiesce(conmgr_callback_args_t conmgr_args, void *arg)
{
	int rc = _count_on_quiesce(conmgr_args, arg);

	slurm_mutex_lock(&quiesce_lock);
	while (hold_on_quiesce)
		slurm_cond_wait(&hold_on_quiesce_cond, &quiesce_lock);
	slurm_mutex_unlock(&quiesce_lock);

	return rc;
}

static void _release_on_quiesce(void)
{
	slurm_mutex_lock(&quiesce_lock);
	hold_on_quiesce = false;
	slurm_cond_broadcast(&hold_on_quiesce_cond);
	slurm_mutex_unlock(&quiesce_lock);
}

/* Resume the connection so the peer's pending byte arrives */
static int _resume_on_quiesce(conmgr_callback_args_t conmgr_args, void *arg)
{
	int rc = _count_on_quiesce(conmgr_args, arg);

	if (!rc)
		_unquiesce_ref();

	return rc;
}

/*
 * First call: quiesce only this connection so the global quiesce can complete
 * without it. Later calls: return on_quiesce_rc.
 */
static int _requiesce_on_quiesce(conmgr_callback_args_t conmgr_args, void *arg)
{
	int calls, rc = _count_on_quiesce(conmgr_args, arg);

	slurm_mutex_lock(&quiesce_lock);
	calls = on_quiesce_calls;
	slurm_mutex_unlock(&quiesce_lock);

	if (calls == 1) {
		int quiesce_rc;

		slurm_mutex_lock(&quiesce_lock);
		quiesce_ref = conmgr_fd_new_ref(conmgr_args.con);
		slurm_mutex_unlock(&quiesce_lock);

		quiesce_rc = conmgr_quiesce_fd(conmgr_args.con);

		slurm_mutex_lock(&quiesce_lock);
		quiesce_fd_rc = quiesce_rc;
		slurm_mutex_unlock(&quiesce_lock);

		return SLURM_SUCCESS;
	}

	return rc;
}

static void _start_con(const conmgr_events_t *events, int sv[2])
{
	ck_assert_int_eq(conmgr_process_fd(CON_TYPE_RAW,
					   &conmgr_timeouts_disabled, sv[0],
					   sv[0], events, 0, NULL, 0, NULL,
					   &quiesce_new_arg),
			 SLURM_SUCCESS);
	ck_assert_int_eq(conmgr_run(false), SLURM_SUCCESS);
}

START_TEST(test_on_quiesce_closes_idle)
{
	static const conmgr_events_t events = {
		.on_connection = _return_arg_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
		.on_quiesce = _count_on_quiesce,
	};
	int sv[2] = { -1, -1 };

	/* Longer than the test timeout: only on_quiesce() can end it in time */
	_quiesce_test_init(SLURM_COMMUNICATIONS_SHUTDOWN_ERROR, true,
			   "CONMGR_QUIESCE_TIMEOUT=60", sv);
	_start_con(&events, sv);

	/* on_quiesce() gets the arg from on_connection() once it returned */
	ck_assert(_wait_for(&connection_calls, 1));

	conmgr_quiesce(__func__);
	conmgr_unquiesce(__func__);

	_quiesce_test_fini(sv);

	ck_assert_int_eq(on_quiesce_calls, 1);
	ck_assert_ptr_eq(on_quiesce_arg, &quiesce_con_arg);
	ck_assert_int_eq(finish_calls, 1);
	ck_assert_int_eq(finish_status_code,
			 SLURM_COMMUNICATIONS_SHUTDOWN_ERROR);
}

END_TEST

START_TEST(test_on_quiesce_waits_once)
{
	static const conmgr_events_t events = {
		.on_connection = _return_arg_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
		.on_quiesce = _count_on_quiesce,
	};
	int sv[2] = { -1, -1 };

	/* on_quiesce() waits, so the quiesce times out and closes it */
	_quiesce_test_init(SLURM_SUCCESS, true, "CONMGR_QUIESCE_TIMEOUT=1", sv);
	_start_con(&events, sv);

	/* on_quiesce() gets the arg from on_connection() once it returned */
	ck_assert(_wait_for(&connection_calls, 1));

	conmgr_quiesce(__func__);
	conmgr_unquiesce(__func__);

	_quiesce_test_fini(sv);

	ck_assert_int_eq(on_quiesce_calls, 1);
	ck_assert_ptr_eq(on_quiesce_arg, &quiesce_con_arg);
	ck_assert_int_eq(finish_calls, 1);
	ck_assert_int_eq(finish_status_code,
			 SLURM_COMMUNICATIONS_QUIESCE_TIMEOUT);
}

END_TEST

START_TEST(test_quiesce_waits_without_on_quiesce)
{
	static const conmgr_events_t events = {
		.on_connection = _return_arg_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
	};
	int sv[2] = { -1, -1 };

	/* Nothing closes the idle connection so the quiesce has to time out */
	_quiesce_test_init(SLURM_SUCCESS, true, "CONMGR_QUIESCE_TIMEOUT=1", sv);
	_start_con(&events, sv);

	conmgr_quiesce(__func__);
	conmgr_unquiesce(__func__);

	_quiesce_test_fini(sv);

	ck_assert_int_eq(finish_calls, 1);
	ck_assert_int_eq(finish_status_code,
			 SLURM_COMMUNICATIONS_QUIESCE_TIMEOUT);
}

END_TEST

START_TEST(test_on_quiesce_each_quiesce)
{
	static const conmgr_events_t events = {
		.on_connection = _return_arg_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
		.on_quiesce = _requiesce_on_quiesce,
	};
	int sv[2] = { -1, -1 };

	_quiesce_test_init(SLURM_COMMUNICATIONS_SHUTDOWN_ERROR, true,
			   "CONMGR_QUIESCE_TIMEOUT=60", sv);
	_start_con(&events, sv);

	/* on_quiesce() gets the arg from on_connection() once it returned */
	ck_assert(_wait_for(&connection_calls, 1));

	/* Connection quiesces itself so this completes without closing it */
	conmgr_quiesce(__func__);
	conmgr_unquiesce(__func__);

	/* Already called for this quiesce so quiescing it alone must not */
	slurm_mutex_lock(&quiesce_lock);
	ck_assert_int_eq(on_quiesce_calls, 1);
	ck_assert_int_eq(quiesce_fd_rc, SLURM_SUCCESS);
	slurm_mutex_unlock(&quiesce_lock);
	_unquiesce_ref();
	ck_assert_int_eq(quiesce_fd_rc, SLURM_SUCCESS);

	/* Next quiesce must call on_quiesce() again */
	conmgr_quiesce(__func__);
	conmgr_unquiesce(__func__);

	_quiesce_test_fini(sv);

	ck_assert_int_eq(on_quiesce_calls, 2);
	ck_assert_ptr_eq(on_quiesce_arg, &quiesce_con_arg);
	ck_assert_int_eq(finish_calls, 1);
	ck_assert_int_eq(finish_status_code,
			 SLURM_COMMUNICATIONS_SHUTDOWN_ERROR);
}

END_TEST

START_TEST(test_on_quiesce_each_quiesce_fd)
{
	static const conmgr_events_t events = {
		.on_connection = _ref_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
		.on_quiesce = _count_on_quiesce,
	};
	int sv[2] = { -1, -1 };
	conmgr_fd_ref_t *ref = NULL;

	_quiesce_test_init(SLURM_SUCCESS, true, NULL, sv);
	_start_con(&events, sv);

	ck_assert(_wait_for(&connection_calls, 1));

	slurm_mutex_lock(&quiesce_lock);
	SWAP(ref, quiesce_ref);
	slurm_mutex_unlock(&quiesce_lock);

	ck_assert(ref);
	ck_assert_int_eq(conmgr_quiesce_con(ref), SLURM_SUCCESS);
	ck_assert(_wait_for(&on_quiesce_calls, 1));

	/*
	 * Wait for on_quiesce() to return as quiescing again before then only
	 * results in a single call
	 */
	conmgr_con_add_work_fifo(ref, _mark_barrier, NULL);
	ck_assert(_wait_for(&barrier_calls, 1));
	ck_assert_int_eq(conmgr_unquiesce_con(ref), SLURM_SUCCESS);

	/* Quiescing it again must call on_quiesce() again */
	ck_assert_int_eq(conmgr_quiesce_con(ref), SLURM_SUCCESS);
	ck_assert(_wait_for(&on_quiesce_calls, 2));
	ck_assert_int_eq(conmgr_unquiesce_con(ref), SLURM_SUCCESS);

	conmgr_fd_free_ref(&ref);

	_quiesce_test_fini(sv);

	ck_assert_int_eq(on_quiesce_calls, 2);
	ck_assert_ptr_eq(on_quiesce_arg, &quiesce_con_arg);
	ck_assert_int_eq(finish_calls, 1);
}

END_TEST

START_TEST(test_on_quiesce_once_while_running)
{
	static const conmgr_events_t events = {
		.on_connection = _ref_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
		.on_quiesce = _held_on_quiesce,
	};
	int sv[2] = { -1, -1 };
	conmgr_fd_ref_t *ref = NULL;

	_quiesce_test_init(SLURM_SUCCESS, true, NULL, sv);
	_start_con(&events, sv);

	ck_assert(_wait_for(&connection_calls, 1));

	slurm_mutex_lock(&quiesce_lock);
	SWAP(ref, quiesce_ref);
	hold_on_quiesce = true;
	slurm_mutex_unlock(&quiesce_lock);

	ck_assert(ref);
	ck_assert_int_eq(conmgr_quiesce_con(ref), SLURM_SUCCESS);
	ck_assert(_wait_for(&on_quiesce_calls, 1));

	/* Quiesced again before on_quiesce() returns must not call it again */
	ck_assert_int_eq(conmgr_unquiesce_con(ref), SLURM_SUCCESS);
	ck_assert_int_eq(conmgr_quiesce_con(ref), SLURM_SUCCESS);
	_release_on_quiesce();

	/* Work runs in order so any on_quiesce() queued above runs first */
	conmgr_con_add_work_fifo(ref, _mark_barrier, NULL);
	ck_assert(_wait_for(&barrier_calls, 1));
	ck_assert_int_eq(conmgr_unquiesce_con(ref), SLURM_SUCCESS);
	conmgr_fd_free_ref(&ref);

	_quiesce_test_fini(sv);

	ck_assert_int_eq(on_quiesce_calls, 1);
	ck_assert_int_eq(finish_calls, 1);
}

END_TEST

START_TEST(test_on_quiesce_unquiesced_while_running)
{
	static const conmgr_events_t events = {
		.on_connection = _ref_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
		.on_quiesce = _held_on_quiesce,
	};
	int sv[2] = { -1, -1 };
	conmgr_fd_ref_t *ref = NULL;

	_quiesce_test_init(SLURM_SUCCESS, true, NULL, sv);
	_start_con(&events, sv);

	ck_assert(_wait_for(&connection_calls, 1));

	slurm_mutex_lock(&quiesce_lock);
	SWAP(ref, quiesce_ref);
	hold_on_quiesce = true;
	slurm_mutex_unlock(&quiesce_lock);

	ck_assert(ref);
	ck_assert_int_eq(conmgr_quiesce_con(ref), SLURM_SUCCESS);
	ck_assert(_wait_for(&on_quiesce_calls, 1));

	ck_assert_int_eq(conmgr_unquiesce_con(ref), SLURM_SUCCESS);
	_release_on_quiesce();
	conmgr_con_add_work_fifo(ref, _mark_barrier, NULL);
	ck_assert(_wait_for(&barrier_calls, 1));

	/* Unquiesced before on_quiesce() returned, so it is called again */
	ck_assert_int_eq(conmgr_quiesce_con(ref), SLURM_SUCCESS);
	ck_assert(_wait_for(&on_quiesce_calls, 2));
	ck_assert_int_eq(conmgr_unquiesce_con(ref), SLURM_SUCCESS);
	conmgr_fd_free_ref(&ref);

	_quiesce_test_fini(sv);

	ck_assert_int_eq(on_quiesce_calls, 2);
	ck_assert_int_eq(finish_calls, 1);
}

END_TEST

START_TEST(test_on_quiesce_per_connection)
{
	static const conmgr_events_t events = {
		.on_connection = _quiesce_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
		.on_quiesce = _resume_on_quiesce,
	};
	int sv[2] = { -1, -1 };

	_quiesce_test_init(SLURM_SUCCESS, true, NULL, sv);

	/* Held until on_quiesce() resumes the connection */
	ck_assert_int_eq(write(sv[1], "x", 1), 1);
	_start_con(&events, sv);

	ck_assert(_wait_for(&data_calls, 1));

	_quiesce_test_fini(sv);

	ck_assert_int_eq(quiesce_fd_rc, SLURM_SUCCESS);
	ck_assert_int_eq(on_quiesce_calls, 1);
	ck_assert_ptr_eq(on_quiesce_arg, &quiesce_con_arg);
	ck_assert_int_eq(data_calls, 1);
	ck_assert_int_eq(finish_calls, 1);
}

END_TEST

START_TEST(test_on_quiesce_per_connection_closes)
{
	static const conmgr_events_t events = {
		.on_connection = _quiesce_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
		.on_quiesce = _resume_on_quiesce,
	};
	int sv[2] = { -1, -1 };

	_quiesce_test_init(SLURM_COMMUNICATIONS_SHUTDOWN_ERROR, true, NULL, sv);

	/* Never delivered as on_quiesce() closes the connection */
	ck_assert_int_eq(write(sv[1], "x", 1), 1);
	_start_con(&events, sv);

	ck_assert(_wait_for(&finish_calls, 1));
	_unquiesce_ref();

	_quiesce_test_fini(sv);

	ck_assert_int_eq(on_quiesce_calls, 1);
	ck_assert_int_eq(data_calls, 0);
	ck_assert_int_eq(finish_status_code,
			 SLURM_COMMUNICATIONS_SHUTDOWN_ERROR);
}

END_TEST

START_TEST(test_quiesce_per_connection_without_on_quiesce)
{
	static const conmgr_events_t events = {
		.on_connection = _quiesce_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
	};
	int sv[2] = { -1, -1 };

	_quiesce_test_init(SLURM_SUCCESS, true, NULL, sv);

	/* Held until resumed below */
	ck_assert_int_eq(write(sv[1], "x", 1), 1);
	_start_con(&events, sv);

	ck_assert(_wait_for(&connection_calls, 1));

	/* The quiesce must leave the connection open to get the byte */
	usleep(100000);
	slurm_mutex_lock(&quiesce_lock);
	ck_assert_int_eq(data_calls, 0);
	slurm_mutex_unlock(&quiesce_lock);
	_unquiesce_ref();
	ck_assert(_wait_for(&data_calls, 1));

	_quiesce_test_fini(sv);

	ck_assert_int_eq(quiesce_fd_rc, SLURM_SUCCESS);
	ck_assert_int_eq(finish_calls, 1);
}

END_TEST

/* Swap in events without on_connection() on first data, as http_con does */
static int _switch_on_data(conmgr_callback_args_t conmgr_args, void *arg)
{
	static const conmgr_events_t events = {
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
		.on_quiesce = _count_on_quiesce,
	};

	slurm_mutex_lock(&quiesce_lock);
	quiesce_ref = conmgr_fd_new_ref(conmgr_args.con);
	slurm_mutex_unlock(&quiesce_lock);

	return conmgr_con_set_events(conmgr_args.ref, &events, &quiesce_con_arg,
				     __func__);
}

START_TEST(test_on_quiesce_not_after_finish)
{
	static const conmgr_events_t events = {
		.on_connection = _return_arg_on_connection,
		.on_data = _switch_on_data,
	};
	int sv[2] = { -1, -1 };
	conmgr_fd_ref_t *ref = NULL;

	_quiesce_test_init(SLURM_SUCCESS, true, NULL, sv);

	ck_assert_int_eq(write(sv[1], "x", 1), 1);
	_start_con(&events, sv);
	ck_assert(_wait_for(&data_calls, 1));

	/* Peer closing ends the connection while the reference keeps it */
	close(sv[1]);
	sv[1] = -1;
	ck_assert(_wait_for(&finish_calls, 1));

	slurm_mutex_lock(&quiesce_lock);
	SWAP(ref, quiesce_ref);
	slurm_mutex_unlock(&quiesce_lock);

	ck_assert(ref);
	ck_assert_int_eq(conmgr_quiesce_con(ref), SLURM_SUCCESS);

	/* Work runs in order so any on_quiesce() queued above runs first */
	conmgr_con_add_work_fifo(ref, _mark_barrier, NULL);
	ck_assert(_wait_for(&barrier_calls, 1));

	ck_assert_int_eq(conmgr_unquiesce_con(ref), SLURM_SUCCESS);
	conmgr_fd_free_ref(&ref);

	_quiesce_test_fini(sv);

	ck_assert_int_eq(on_quiesce_calls, 0);
}

END_TEST

START_TEST(test_on_quiesce_not_while_closing)
{
	static const conmgr_events_t events = {
		.on_connection = _ref_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
		.on_quiesce = _count_on_quiesce,
	};
	int sv[2] = { -1, -1 };
	conmgr_fd_ref_t *ref = NULL;

	/* Longer than the test timeout: only the close can end it in time */
	_quiesce_test_init(SLURM_SUCCESS, true, "CONMGR_QUIESCE_TIMEOUT=60",
			   sv);
	_start_con(&events, sv);

	ck_assert(_wait_for(&connection_calls, 1));

	slurm_mutex_lock(&quiesce_lock);
	SWAP(ref, quiesce_ref);
	slurm_mutex_unlock(&quiesce_lock);

	/* Close is requested before the quiesce and before on_finish() */
	ck_assert(ref);
	conmgr_con_queue_close(ref);
	/* A reference keeps the connection, which would hold the quiesce */
	conmgr_fd_free_ref(&ref);

	conmgr_quiesce(__func__);
	conmgr_unquiesce(__func__);

	_quiesce_test_fini(sv);

	ck_assert_int_eq(on_quiesce_calls, 0);
	ck_assert_int_eq(finish_calls, 1);
}

END_TEST
#endif

#if (SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(27, 5, 0)) && defined(__linux__)
/* Issue 51485: reading no longer stops polling of the connection */
#include <dlfcn.h>
#include <errno.h>
#include <poll.h>
#include <pthread.h>
#include <sys/epoll.h>
#include <sys/un.h>

/* conmgr calls the interposers while holding its own locks */
static pthread_mutex_t syscall_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_once_t syscall_once = PTHREAD_ONCE_INIT;
static int (*real_epoll_ctl)(int, int, int, struct epoll_event *) = NULL;
static int (*real_epoll_wait)(int, struct epoll_event *, int, int) = NULL;
static int (*real_poll)(struct pollfd *, nfds_t, int) = NULL;
static int epoll_ctl_fd = -1;
static int epoll_ctl_calls = 0;
static int epoll_ctl_unpolled = 0;
static int poll_calls = 0;

static void _resolve_syscalls(void)
{
	real_epoll_ctl = dlsym(RTLD_NEXT, "epoll_ctl");
	real_epoll_wait = dlsym(RTLD_NEXT, "epoll_wait");
	real_poll = dlsym(RTLD_NEXT, "poll");
}

/* Interposed for conmgr to count changes to how epoll_ctl_fd is polled */
extern int epoll_ctl(int epfd, int op, int fd, struct epoll_event *event)
{
	pthread_once(&syscall_once, _resolve_syscalls);

	slurm_mutex_lock(&syscall_lock);
	if (fd == epoll_ctl_fd) {
		epoll_ctl_calls++;
		if ((op == EPOLL_CTL_DEL) || !(event->events & EPOLLIN))
			epoll_ctl_unpolled++;
	}
	slurm_mutex_unlock(&syscall_lock);

	return real_epoll_ctl(epfd, op, fd, event);
}

static void _count_poll(void)
{
	pthread_once(&syscall_once, _resolve_syscalls);

	slurm_mutex_lock(&syscall_lock);
	poll_calls++;
	slurm_mutex_unlock(&syscall_lock);
}

/* Interposed for conmgr to count when epoll is polled */
extern int epoll_wait(int epfd, struct epoll_event *events, int maxevents,
		      int timeout)
{
	_count_poll();
	return real_epoll_wait(epfd, events, maxevents, timeout);
}

/* Interposed for conmgr to count when poll() is called */
extern int poll(struct pollfd *fds, nfds_t nfds, int timeout)
{
	_count_poll();
	return real_poll(fds, nfds, timeout);
}

START_TEST(test_read_keeps_polling)
{
	static const conmgr_events_t events = {
		.on_connection = _return_arg_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
	};
	const int writes = 10;
	int sv[2] = { -1, -1 }, setup_calls = 0, unpolled = 0;

	_quiesce_test_init(SLURM_SUCCESS, true, NULL, sv);
	slurm_mutex_lock(&syscall_lock);
	epoll_ctl_fd = sv[0];
	slurm_mutex_unlock(&syscall_lock);
	_start_con(&events, sv);

	ck_assert_int_eq(write(sv[1], "x", 1), 1);
	ck_assert(_wait_for(&data_calls, 1));

	slurm_mutex_lock(&syscall_lock);
	setup_calls = epoll_ctl_calls;
	epoll_ctl_unpolled = 0;
	slurm_mutex_unlock(&syscall_lock);

	for (int i = 2; i <= (writes + 1); i++) {
		ck_assert_int_eq(write(sv[1], "x", 1), 1);
		ck_assert(_wait_for(&data_calls, i));
	}

	slurm_mutex_lock(&syscall_lock);
	unpolled = epoll_ctl_unpolled;
	slurm_mutex_unlock(&syscall_lock);

	_quiesce_test_fini(sv);

	/* Any call proves conmgr polls with epoll through the interposer */
	ck_assert_int_gt(setup_calls, 0);
	ck_assert_int_eq(unpolled, 0);
}

END_TEST

START_TEST(test_refused_input_waits_for_more)
{
	static const conmgr_events_t events = {
		.on_connection = _return_arg_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
	};
	const int writes = 5;
	int sv[2] = { -1, -1 };

	/* on_data() never consumes the input */
	_quiesce_test_init(SLURM_SUCCESS, false, NULL, sv);
	_start_con(&events, sv);
	ck_assert(_wait_for(&connection_calls, 1));

	for (int i = 1; i <= writes; i++) {
		int calls;

		ck_assert_int_eq(write(sv[1], "x", 1), 1);
		ck_assert(_wait_for(&data_calls, i));

		/* Leave time for another call on the same input */
		usleep(50 * 1000);

		slurm_mutex_lock(&quiesce_lock);
		calls = data_calls;
		slurm_mutex_unlock(&quiesce_lock);

		ck_assert_msg(calls == i,
			      "on_data() called %d times for %d bytes of input",
			      calls, i);
	}

	_quiesce_test_fini(sv);
}

END_TEST

/* Bytes sent by a peer that never pauses */
#define STREAM_BYTES (128 * 1024 * 1024)

static size_t stream_received = 0;
static size_t stream_max_bytes = 0;

static int _stream_on_data(conmgr_callback_args_t conmgr_args, void *arg)
{
	buf_t *in = conmgr_fd_shadow_in_buffer(conmgr_args.con);
	const size_t bytes = size_buf(in);

	conmgr_fd_mark_consumed_in_buffer(conmgr_args.con, bytes);
	FREE_NULL_BUFFER(in);

	slurm_mutex_lock(&quiesce_lock);
	stream_received += bytes;
	stream_max_bytes = MAX(stream_max_bytes, bytes);
	slurm_mutex_unlock(&quiesce_lock);

	return SLURM_SUCCESS;
}

static void *_stream_writer(void *arg)
{
	const int fd = *(int *) arg;
	static char chunk[64 * 1024];
	size_t sent = 0;

	while (sent < STREAM_BYTES) {
		ssize_t rc = write(fd, chunk, sizeof(chunk));

		if (rc > 0)
			sent += rc;
		else if (errno != EINTR)
			break;
	}

	return NULL;
}

START_TEST(test_read_streaming_runs_on_data)
{
	static const conmgr_events_t events = {
		.on_connection = _return_arg_on_connection,
		.on_data = _stream_on_data,
		.on_finish = _record_on_finish,
	};
	int sv[2] = { -1, -1 }, sndbuf = 0;
	socklen_t len = sizeof(sndbuf);
	size_t received = 0, max_bytes = 0;
	pthread_t tid;

	_quiesce_test_init(SLURM_SUCCESS, true, NULL, sv);
	ck_assert(!getsockopt(sv[1], SOL_SOCKET, SO_SNDBUF, &sndbuf, &len));
	_start_con(&events, sv);
	ck_assert(_wait_for(&connection_calls, 1));

	ck_assert_int_eq(pthread_create(&tid, NULL, _stream_writer, &sv[1]), 0);
	ck_assert_int_eq(pthread_join(tid, NULL), 0);

	for (int i = 0; (i < 10000) && (received < STREAM_BYTES); i++) {
		slurm_mutex_lock(&quiesce_lock);
		received = stream_received;
		slurm_mutex_unlock(&quiesce_lock);
		usleep(1000);
	}

	slurm_mutex_lock(&quiesce_lock);
	max_bytes = stream_max_bytes;
	slurm_mutex_unlock(&quiesce_lock);

	_quiesce_test_fini(sv);

	ck_assert_uint_eq(received, STREAM_BYTES);
	/* One read() may take a little more than the peer's send buffer */
	ck_assert_msg(
		max_bytes <= (2 * (size_t) sndbuf),
		"on_data() got %zu bytes at once, more than one read() of about %d bytes",
		max_bytes, sndbuf);
}

END_TEST

static int _connect_unix(const struct sockaddr_un *addr, socklen_t addrlen)
{
	int fd = socket(AF_UNIX, SOCK_STREAM, 0);

	ck_assert_int_ge(fd, 0);
	ck_assert(!connect(fd, (const struct sockaddr *) addr, addrlen));
	return fd;
}

START_TEST(test_quiesce_stops_polling)
{
	static const conmgr_events_t events = {
		.on_connection = _return_arg_on_connection,
		.on_data = _count_on_data,
		.on_finish = _record_on_finish,
	};
	struct sockaddr_un addr = { .sun_family = AF_UNIX };
	socklen_t addrlen = sizeof(addr.sun_family);
	int listen_fd = -1, client = -1, quiesced_polls = 0;
	int quiesced_connections = 0;

	/* Binding only the family gets a unique abstract address */
	ck_assert_int_ge((listen_fd = socket(AF_UNIX, SOCK_STREAM, 0)), 0);
	ck_assert(!bind(listen_fd, (struct sockaddr *) &addr, addrlen));
	addrlen = sizeof(addr);
	ck_assert(!getsockname(listen_fd, (struct sockaddr *) &addr, &addrlen));
	ck_assert(!listen(listen_fd, SLURM_DEFAULT_LISTEN_BACKLOG));

	/* Without slurm.conf the default quiesce timeout would be 0 */
	ck_assert(!conmgr_set_params("CONMGR_QUIESCE_TIMEOUT=60"));
	if (_i)
		ck_assert(!conmgr_set_params(CONMGR_PARAM_POLL_ONLY));
	workerpool_init(0, 0, NULL);
	conmgr_init(0);
	ck_assert_int_eq(conmgr_process_fd_listen(listen_fd, CON_TYPE_RAW,
						  &conmgr_timeouts_disabled,
						  &events, CON_FLAG_NONE, NULL),
			 SLURM_SUCCESS);
	ck_assert_int_eq(conmgr_run(false), SLURM_SUCCESS);

	/* An accepted connection proves the listener is polled */
	client = _connect_unix(&addr, addrlen);
	ck_assert(_wait_for(&connection_calls, 1));
	close(client);
	ck_assert(_wait_for(&finish_calls, 1));

	conmgr_quiesce(__func__);

	slurm_mutex_lock(&syscall_lock);
	poll_calls = 0;
	slurm_mutex_unlock(&syscall_lock);

	client = _connect_unix(&addr, addrlen);
	usleep(100000);

	slurm_mutex_lock(&syscall_lock);
	quiesced_polls = poll_calls;
	slurm_mutex_unlock(&syscall_lock);
	slurm_mutex_lock(&quiesce_lock);
	quiesced_connections = connection_calls;
	slurm_mutex_unlock(&quiesce_lock);

	conmgr_unquiesce(__func__);
	ck_assert(_wait_for(&connection_calls, 2));

	close(client);
	conmgr_request_shutdown();
	conmgr_fini();
	workerpool_fini();

	ck_assert_int_eq(quiesced_polls, 0);
	ck_assert_int_eq(quiesced_connections, 1);
}

END_TEST
#endif

#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 11, 0)
/*
 * Issue 50743: a stand-in for the TLS plugin, interposed for conmgr. A record
 * is a length byte followed by that many bytes of data, and a record of length
 * 0 is a close_notify.
 */
struct tls_conn_s {
	conn_callbacks_t callbacks;
};

extern int tls_g_init(void)
{
	return SLURM_SUCCESS;
}

extern bool tls_available(void)
{
	return true;
}

extern void *tls_g_create_conn(const conn_args_t *tls_conn_args)
{
	tls_conn_t *conn = xmalloc(sizeof(*conn));

	conn->callbacks = tls_conn_args->callbacks;
	return conn;
}

extern void tls_g_destroy_conn(tls_conn_t *conn, bool close_fds)
{
	xfree(conn);
}

/* Bytes of input tls_g_negotiate_conn() reads before it succeeds */
static int tls_handshake_bytes = 0;

extern int tls_g_negotiate_conn(tls_conn_t *conn)
{
	uint8_t byte = 0;

	for (; tls_handshake_bytes > 0; tls_handshake_bytes--)
		if (conn->callbacks.recv(conn->callbacks.io_context, &byte,
					 1) != 1)
			return EWOULDBLOCK;

	return SLURM_SUCCESS;
}

extern timespec_t tls_g_get_delay(tls_conn_t *conn)
{
	return (timespec_t) { 0 };
}

extern ssize_t tls_g_recv(tls_conn_t *conn, void *buf, size_t n)
{
	void *ctx = conn->callbacks.io_context;
	uint8_t len = 0;
	int rc;

	if ((rc = conn->callbacks.recv(ctx, &len, 1)) <= 0)
		return rc;
	if (!len)
		return 0;

	/* The tests send each record whole */
	ck_assert_uint_ge(n, len);
	ck_assert_int_eq(conn->callbacks.recv(ctx, buf, len), len);
	return len;
}

extern ssize_t tls_g_send(tls_conn_t *conn, const void *buf, size_t n)
{
	uint8_t record[UINT8_MAX + 1];
	uint8_t len = MIN(n, UINT8_MAX);

	record[0] = len;
	memcpy((record + 1), buf, len);
	ck_assert_int_eq(conn->callbacks.send(conn->callbacks.io_context,
					      record, (len + 1)),
			 (len + 1));
	return len;
}

extern int tls_g_shutdown_conn(tls_conn_t *conn)
{
	uint8_t close_notify = 0;

	ck_assert_int_eq(conn->callbacks.send(conn->callbacks.io_context,
					      &close_notify, 1),
			 1);
	return SLURM_SUCCESS;
}

static const char tls_expected[] = "abcdef";
static char tls_received[16];
static size_t tls_received_bytes = 0;

static int _tls_on_data(conmgr_callback_args_t conmgr_args, void *arg)
{
	const void *data = NULL;
	size_t bytes = 0;

	ck_assert_int_eq(conmgr_con_get_input_buffer(conmgr_args.ref, &data,
						     &bytes),
			 SLURM_SUCCESS);
	ck_assert_uint_le((tls_received_bytes + bytes), sizeof(tls_received));
	memcpy((tls_received + tls_received_bytes), data, bytes);
	tls_received_bytes += bytes;
	conmgr_con_mark_consumed_input_buffer(conmgr_args.ref, bytes);

	/* Do not depend on how a close_notify from the peer is handled */
	if (tls_received_bytes >= strlen(tls_expected))
		conmgr_request_shutdown();

	return SLURM_SUCCESS;
}

static void _tls_on_finish(conmgr_callback_args_t conmgr_args, void *arg)
{
	conmgr_request_shutdown();
}

#endif

#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 11, 0)
/* Issue 50743: memcpy() is never given overlapping buffers */
static bool memcpy_overlapped = false;

extern void *memcpy(void *restrict dst, const void *restrict src, size_t n)
{
	/* volatile, or the compiler turns this loop back into memcpy() */
	volatile unsigned char *d = dst;
	const unsigned char *s = src;

	if ((d < (s + n)) && (s < (d + n)))
		memcpy_overlapped = true;
	for (size_t i = 0; i < n; i++)
		d[i] = s[i];
	return dst;
}

START_TEST(test_tls_input_shift)
{
	static const conmgr_events_t events = {
		.on_connection = _return_arg_on_connection,
		.on_data = _tls_on_data,
		.on_finish = _tls_on_finish,
	};
	/* After the first record, more is left than was read */
	static const uint8_t records[] = { 1, 'a', 5, 'b', 'c', 'd', 'e', 'f' };
	int sv[2] = { -1, -1 };

	tls_received_bytes = 0;
	memcpy_overlapped = false;
	ck_assert_int_eq(socketpair(AF_UNIX, SOCK_STREAM, 0, sv), 0);
	ck_assert_int_eq(write(sv[1], records, sizeof(records)),
			 sizeof(records));

	workerpool_init(0, 0, NULL);
	conmgr_init(0);
	ck_assert_int_eq(conmgr_process_fd(CON_TYPE_RAW,
					   &conmgr_timeouts_disabled, sv[0],
					   sv[0], &events, CON_FLAG_TLS_SERVER,
					   NULL, 0, NULL, NULL),
			 SLURM_SUCCESS);
	ck_assert_int_eq(conmgr_run(true), SLURM_SUCCESS);
	conmgr_fini();
	workerpool_fini();
	close(sv[1]);

	ck_assert_uint_eq(tls_received_bytes, strlen(tls_expected));
	ck_assert(!memcmp(tls_received, tls_expected, strlen(tls_expected)));
	ck_assert(!memcpy_overlapped);
}

END_TEST
#endif

#if (SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(27, 5, 0)) && defined(__linux__)
/* on_finish() never runs for a connection that never negotiated */
static void _shutdown_after_stall(conmgr_callback_args_t conmgr_args, void *arg)
{
	conmgr_request_shutdown();
}

/* The handshake gets the input read before conmgr reads EOF */
START_TEST(test_tls_handshake_before_eof)
{
	static const conmgr_events_t events = {
		.on_connection = _return_arg_on_connection,
		.on_data = _tls_on_data,
		.on_finish = _tls_on_finish,
	};
	/* A handshake byte, then a record, then the peer closes */
	static const uint8_t input[] = { 'h', 6, 'a', 'b', 'c', 'd', 'e', 'f' };
	int sv[2] = { -1, -1 };

	tls_received_bytes = 0;
	tls_handshake_bytes = 1;
	ck_assert_int_eq(socketpair(AF_UNIX, SOCK_STREAM, 0, sv), 0);
	ck_assert_int_eq(write(sv[1], input, sizeof(input)), sizeof(input));
	ck_assert_int_eq(close(sv[1]), 0);

	workerpool_init(0, 0, NULL);
	conmgr_init(0);
	ck_assert_int_eq(conmgr_process_fd(CON_TYPE_RAW,
					   &conmgr_timeouts_disabled, sv[0],
					   sv[0], &events, CON_FLAG_TLS_SERVER,
					   NULL, 0, NULL, NULL),
			 SLURM_SUCCESS);
	conmgr_add_work_delayed_fifo(_shutdown_after_stall, NULL, 1, 0);
	ck_assert_int_eq(conmgr_run(true), SLURM_SUCCESS);
	conmgr_fini();
	workerpool_fini();

	ck_assert_msg(!tls_handshake_bytes,
		      "TLS handshake never got the input read before EOF");
	ck_assert_uint_eq(tls_received_bytes, strlen(tls_expected));
	ck_assert(!memcmp(tls_received, tls_expected, strlen(tls_expected)));
}

END_TEST
#endif

extern int main(int argc, char **argv)
{
	int failures;

	/* Create main test case with fixtures and the main suite*/
	TCase *tcase = tcase_create("conmgr");
	tcase_add_unchecked_fixture(tcase, setup, teardown);
	tcase_add_test(tcase, test_params);
#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(27, 5, 0)
	/* conmgr_init() raises max connections to at least 10 */
	tcase_add_loop_test(tcase, test_max_connections_arg, 0,
			    ARRAY_SIZE(max_connections_tests));
	tcase_add_loop_test(tcase, test_max_connections_param, 0,
			    ARRAY_SIZE(max_connections_tests));
#endif
	tcase_add_test(tcase, test_reinit);
#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 5, 0)
	tcase_add_test(tcase, test_status_code_on_shutdown);
#endif
	/* Issue 51358: watch() early shutdown wakeup fixed in 26.11 */
	tcase_add_loop_test(tcase, test_watch_shutdown_before_start, 0, 2);
#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 11, 0)
	/* Issue 51078: on_quiesce() added */
	tcase_add_test(tcase, test_on_quiesce_closes_idle);
	tcase_add_test(tcase, test_on_quiesce_waits_once);
	tcase_add_test(tcase, test_quiesce_waits_without_on_quiesce);
	tcase_add_test(tcase, test_on_quiesce_each_quiesce);
	tcase_add_test(tcase, test_on_quiesce_each_quiesce_fd);
	tcase_add_test(tcase, test_on_quiesce_once_while_running);
	tcase_add_test(tcase, test_on_quiesce_unquiesced_while_running);
	tcase_add_test(tcase, test_on_quiesce_per_connection);
	tcase_add_test(tcase, test_on_quiesce_per_connection_closes);
	tcase_add_test(tcase, test_quiesce_per_connection_without_on_quiesce);
	tcase_add_test(tcase, test_on_quiesce_not_after_finish);
	tcase_add_test(tcase, test_on_quiesce_not_while_closing);
	/* Issue 50743: memcpy() is never given overlapping buffers */
	tcase_add_test(tcase, test_tls_input_shift);
#endif
#if (SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(27, 5, 0)) && defined(__linux__)
	/* Issue 51485: reading no longer stops polling of the connection */
	tcase_add_test(tcase, test_read_keeps_polling);
	tcase_add_test(tcase, test_read_streaming_runs_on_data);
	tcase_add_test(tcase, test_refused_input_waits_for_more);
	tcase_add_test(tcase, test_tls_handshake_before_eof);
	/* No file descriptor is polled while quiesced, with epoll or poll() */
	tcase_add_loop_test(tcase, test_quiesce_stops_polling, 0, 2);
#endif

	Suite *suite = suite_create("conmgr");
	suite_add_tcase(suite, tcase);

	/* Create and run the runner */
	SRunner *sr = srunner_create(suite);
	srunner_run_all(sr, CK_VERBOSE);
	failures = srunner_ntests_failed(sr);
	srunner_free(sr);

	return failures;
}
