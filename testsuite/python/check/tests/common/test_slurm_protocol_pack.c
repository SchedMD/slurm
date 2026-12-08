/*****************************************************************************\
 *  test_slurm_protocol_pack.c - RPC sibling envelope decoding tests
 *****************************************************************************
 *  Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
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

#include <check.h>
#include <errno.h>
#include <stdlib.h>

#include "src/common/forward.h"
#include "src/common/log.h"
#include "src/common/macros.h"
#include "src/common/persist_conn.h"
#include "src/common/read_config.h"
#include "src/common/slurm_protocol_api.h"
#include "src/common/slurm_protocol_pack.h"
#include "src/common/slurmdbd_pack.h"
#include "src/common/xstring.h"
#include "src/interfaces/auth.h"

/* Older libraries have no RPC nesting limit. */
#ifndef MAX_UNPACK_MSG_DEPTH
#define MAX_UNPACK_MSG_DEPTH 4U
#endif

#if (SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 11, 1)) || \
	((SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 5, 7)) && \
	 (SLURM_VERSION_NUMBER < SLURM_VERSION_NUM(26, 11, 0))) || \
	((SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(25, 11, 10)) && \
	 (SLURM_VERSION_NUMBER < SLURM_VERSION_NUM(26, 5, 0))) || \
	((SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(25, 5, 10)) && \
	 (SLURM_VERSION_NUMBER < SLURM_VERSION_NUM(25, 11, 0)))
#define UNPACK_HEADER(header, buffer) unpack_header(header, buffer, true)
#else
#define UNPACK_HEADER(header, buffer) unpack_header(header, buffer)
#endif

static const uint16_t protocol_versions[] = {
	SLURM_PROTOCOL_VERSION,
	SLURM_ONE_BACK_PROTOCOL_VERSION,
	SLURM_TWO_BACK_PROTOCOL_VERSION,
	SLURM_MIN_PROTOCOL_VERSION,
};

static const uint16_t sibling_types[] = {
	REQUEST_SIB_MSG,
	REQUEST_SIB_JOB_LOCK,
	REQUEST_SIB_JOB_UNLOCK,
};

/* Load auth/none so relay fixtures reach body decoding. */
static void _setup(void)
{
	slurm_conf.plugindir = xstrdup(default_plugin_path);
	slurm_conf.authtype = xstrdup("auth/none");
	ck_assert_int_eq(auth_g_init(), SLURM_SUCCESS);
}

/* Release the test authentication context. */
static void _teardown(void)
{
	auth_g_fini();
	xfree(slurm_conf.authtype);
	xfree(slurm_conf.plugindir);
}

/*
 * Pack a sibling envelope with its body following in the buffer.
 * IN/OUT buffer - destination buffer
 * IN protocol_version - wire version
 * IN sibling_type - sibling RPC type
 * IN data_type - embedded RPC type
 */
static void _pack_sibling_header(buf_t *buffer, uint16_t protocol_version,
				 uint16_t sibling_type, uint16_t data_type)
{
	sib_msg_t sibling = {
		.data_type = data_type,
		.data_version = protocol_version,
	};
	slurm_msg_t message = { { 0 } };

	slurm_msg_t_init(&message);
	message.protocol_version = protocol_version;
	message.msg_type = sibling_type;
	message.data = &sibling;
	ck_assert_int_eq(pack_msg(&message, buffer), SLURM_SUCCESS);

	/* Replace the empty-body flag before appending the body. */
	set_buf_offset(buffer, get_buf_offset(buffer) - sizeof(uint16_t));
	pack16(1, buffer);
}

/*
 * Pack a sibling chain ending in a return code without recursive packing.
 * IN/OUT buffer - destination buffer
 * IN protocol_version - wire version for every message
 * IN sibling_type - outer sibling RPC type
 * IN nested_type - embedded sibling RPC type
 * IN levels - number of sibling wrappers
 */
static void _pack_siblings(buf_t *buffer, uint16_t protocol_version,
			   uint16_t sibling_type, uint16_t nested_type,
			   int levels)
{
	slurm_msg_t message = { { 0 } };
	return_code_msg_t return_code = { .return_code = 123 };

	slurm_msg_t_init(&message);
	message.protocol_version = protocol_version;

	for (int level = 0; level < levels; level++) {
		_pack_sibling_header(buffer, protocol_version,
				     level ? nested_type : sibling_type,
				     (level + 1 < levels) ? nested_type :
							    RESPONSE_SLURM_RC);
	}

	message.msg_type = RESPONSE_SLURM_RC;
	message.data = &return_code;
	ck_assert_int_eq(pack_msg(&message, buffer), SLURM_SUCCESS);
}

/*
 * Limit the readable buffer to the bytes packed and rewind it.
 * IN/OUT buffer - packed buffer
 */
static void _rewind_buffer(buf_t *buffer)
{
	buffer->size = get_buf_offset(buffer);
	set_buf_offset(buffer, 0);
}

/*
 * Pack a header return-list prefix whose final entry follows in the buffer.
 * IN/OUT buffer - destination buffer
 * IN protocol_version - wire version
 * IN data_type - final return entry RPC type
 */
static void _pack_return_list_prefix(buf_t *buffer, uint16_t protocol_version,
				     uint16_t data_type)
{
	pack16(protocol_version, buffer);
	pack16(0, buffer); /* flags */
	pack16(REQUEST_PING, buffer);
	pack32(0, buffer); /* body length */
	pack16(0, buffer); /* forward count */
	pack16(2, buffer); /* return count */

	pack32(0, buffer);
	pack16(RESPONSE_SLURM_RC, buffer);
	packstr("node0", buffer);
	pack32(123, buffer);

	pack32(0, buffer);
	pack16(data_type, buffer);
	packstr("node1", buffer);
}

/*
 * Pack relay/persist-init chains, optionally interleaved with siblings.
 * IN/OUT buffer - destination buffer
 * IN protocol_version - wire version for every message
 * IN levels - number of relay wrappers, at most 256
 * IN siblings - wrap each relay in a sibling envelope
 * IN trailing_address - enclosing header address, or NULL
 */
static void _pack_relays(buf_t *buffer, uint16_t protocol_version, int levels,
			 bool siblings, slurm_addr_t *trailing_address)
{
	uint32_t body_length_offsets[256] = { 0 };
	uint32_t body_offsets[256] = { 0 };
	uint32_t end_offset = 0;
	void *auth_cred = NULL;

	ck_assert_int_le(levels, ARRAY_SIZE(body_offsets));
	auth_cred = auth_g_create(AUTH_DEFAULT_INDEX, NULL, SLURM_AUTH_UID_ANY,
				  NULL, 0);
	ck_assert_ptr_nonnull(auth_cred);
	for (int level = 0; level < levels; level++) {
		header_t header = {
			.version = protocol_version,
			.msg_type = (level + 1 == levels) ? RESPONSE_SLURM_RC :
							    REQUEST_DBD_RELAY,
		};

		if (siblings) {
			_pack_sibling_header(buffer, protocol_version,
					     REQUEST_SIB_MSG,
					     REQUEST_DBD_RELAY);
			if (level + 1 < levels)
				header.msg_type = REQUEST_SIB_MSG;
		}
		pack16(REQUEST_PERSIST_INIT, buffer); /* relay type */
		pack16(REQUEST_PERSIST_INIT, buffer); /* dbd type */
		body_length_offsets[level] =
			get_buf_offset(buffer) + 3 * sizeof(uint16_t);
		pack_header(&header, buffer);
		ck_assert_int_eq(auth_g_pack(auth_cred, buffer,
					     protocol_version),
				 SLURM_SUCCESS);
		body_offsets[level] = get_buf_offset(buffer);
	}
	pack32(123, buffer);
	if (trailing_address)
		slurm_pack_addr(trailing_address, buffer);

	end_offset = get_buf_offset(buffer);
	for (int level = 0; level < levels; level++) {
		set_buf_offset(buffer, body_length_offsets[level]);
		pack32(end_offset - body_offsets[level], buffer);
	}
	set_buf_offset(buffer, end_offset);
	FREE_NULL_AUTH(auth_cred);
}

START_TEST(test_sibling_nesting)
{
	const uint16_t protocol_version = protocol_versions[_i / 9];
	const uint16_t sibling_type = sibling_types[(_i / 3) % 3];
	const uint16_t nested_type = sibling_types[_i % 3];
	const int levels[] = { 2, 256 };
	slurm_msg_t message = { { 0 } };

	slurm_msg_t_init(&message);
	message.protocol_version = protocol_version;
	message.msg_type = sibling_type;

	for (int i = 0; i < ARRAY_SIZE(levels); i++) {
		buf_t *buffer = init_buf(0);

		_pack_siblings(buffer, protocol_version, sibling_type,
			       nested_type, levels[i]);
		_rewind_buffer(buffer);

		ck_assert_int_eq(unpack_msg(&message, buffer), SLURM_ERROR);
		ck_assert_ptr_null(message.data);
		free_buf(buffer);
	}
}

END_TEST

START_TEST(test_return_list_nesting)
{
	const uint16_t protocol_version = protocol_versions[_i / 9];
	const uint16_t sibling_type = sibling_types[(_i / 3) % 3];
	const uint16_t nested_type = sibling_types[_i % 3];
	const int levels[] = { 2, 256 };

	for (int i = 0; i < ARRAY_SIZE(levels); i++) {
		buf_t *buffer = init_buf(0);
		header_t header = { 0 };
		slurm_addr_t address = { 0 };

		_pack_return_list_prefix(buffer, protocol_version,
					 sibling_type);
		_pack_siblings(buffer, protocol_version, sibling_type,
			       nested_type, levels[i]);
		slurm_pack_addr(&address, buffer);
		_rewind_buffer(buffer);

		ck_assert_int_eq(UNPACK_HEADER(&header, buffer),
				 SLURM_COMMUNICATIONS_RECEIVE_ERROR);
		ck_assert_ptr_null(header.ret_list);
		destroy_forward(&header.forward);
		free_buf(buffer);
	}
}

END_TEST

START_TEST(test_sibling_payload)
{
	const uint16_t protocol_version = protocol_versions[_i / 3];
	const uint16_t sibling_type = sibling_types[_i % 3];
	slurm_msg_t message = { { 0 } };
	sib_msg_t *sibling = NULL;
	return_code_msg_t *return_code = NULL;
	buf_t *buffer = init_buf(0);

	slurm_msg_t_init(&message);
	message.protocol_version = protocol_version;
	message.msg_type = sibling_type;
	_pack_siblings(buffer, protocol_version, sibling_type, sibling_type, 1);
	_rewind_buffer(buffer);

	ck_assert_int_eq(unpack_msg(&message, buffer), SLURM_SUCCESS);
	ck_assert_uint_eq(remaining_buf(buffer), 0);
	sibling = message.data;
	ck_assert_ptr_nonnull(sibling);
	return_code = sibling->data;
	ck_assert_ptr_nonnull(return_code);
	ck_assert_int_eq(return_code->return_code, 123);
	slurm_free_msg_data(message.msg_type, message.data);
	free_buf(buffer);
}

END_TEST

START_TEST(test_return_list_payload)
{
	const uint16_t protocol_version = protocol_versions[_i / 3];
	const uint16_t sibling_type = sibling_types[_i % 3];
	header_t header = { 0 };
	slurm_addr_t address = { 0 };
	buf_t *buffer = init_buf(0);

	_pack_return_list_prefix(buffer, protocol_version, sibling_type);
	_pack_siblings(buffer, protocol_version, sibling_type, sibling_type, 1);
	slurm_pack_addr(&address, buffer);
	_rewind_buffer(buffer);

	ck_assert_int_eq(UNPACK_HEADER(&header, buffer), SLURM_SUCCESS);
	ck_assert_int_eq(list_count(header.ret_list), 2);
	ck_assert_uint_eq(remaining_buf(buffer), 0);
	FREE_NULL_LIST(header.ret_list);
	destroy_forward(&header.forward);
	free_buf(buffer);
}

END_TEST

START_TEST(test_indirect_nesting)
{
	const uint16_t protocol_version =
		protocol_versions[_i % ARRAY_SIZE(protocol_versions)];
	const int route = _i / ARRAY_SIZE(protocol_versions);
	const bool siblings = (route == 1);
	const bool return_list = (route == 2);
	const int max_levels = (MAX_UNPACK_MSG_DEPTH - 1) / (siblings ? 2 : 1);
	const int levels[] = {
		1, max_levels, max_levels + 1, max_levels, 256, max_levels,
	};

	for (int i = 0; i < ARRAY_SIZE(levels); i++) {
		slurm_msg_t message = { { 0 } };
		header_t header = { 0 };
		slurm_addr_t address = { 0 };
		buf_t *buffer = init_buf(0);

		slurm_msg_t_init(&message);
		message.protocol_version = protocol_version;
		message.msg_type =
			siblings ? REQUEST_SIB_MSG : REQUEST_DBD_RELAY;
		if (return_list)
			_pack_return_list_prefix(buffer, protocol_version,
						 REQUEST_DBD_RELAY);
		_pack_relays(buffer, protocol_version, levels[i], siblings,
			     return_list ? &address : NULL);
		_rewind_buffer(buffer);

		if (return_list) {
			ck_assert_int_eq(
				UNPACK_HEADER(&header, buffer),
				(levels[i] > max_levels) ?
					SLURM_COMMUNICATIONS_RECEIVE_ERROR :
					SLURM_SUCCESS);
			if (levels[i] > max_levels)
				ck_assert_ptr_null(header.ret_list);
			else
				ck_assert_int_eq(list_count(header.ret_list),
						 2);
			FREE_NULL_LIST(header.ret_list);
			destroy_forward(&header.forward);
		} else {
			ck_assert_int_eq(unpack_msg(&message, buffer),
					 (levels[i] > max_levels) ?
						 SLURM_ERROR :
						 SLURM_SUCCESS);
			if (levels[i] > max_levels) {
				ck_assert_ptr_null(message.data);
			} else {
				void *data = message.data;
				return_code_msg_t *return_code = NULL;

				for (int level = 0; level < levels[i];
				     level++) {
					persist_msg_t *relay = NULL;
					slurm_msg_t *inner_message = NULL;

					ck_assert_ptr_nonnull(data);
					if (siblings)
						data = ((sib_msg_t *) data)
							       ->data;
					relay = data;
					ck_assert_ptr_nonnull(relay);
					ck_assert_int_eq(relay->msg_type,
							 REQUEST_PERSIST_INIT);
					inner_message = relay->data;
					ck_assert_ptr_nonnull(inner_message);
					data = inner_message->data;
				}
				return_code = data;
				ck_assert_ptr_nonnull(return_code);
				ck_assert_int_eq(return_code->return_code, 123);
			}
			slurm_free_msg_data(message.msg_type, message.data);
		}
		if (levels[i] <= max_levels)
			ck_assert_uint_eq(remaining_buf(buffer), 0);
		free_buf(buffer);
	}
}

END_TEST

START_TEST(test_persist_init_cleanup)
{
	const uint16_t protocol_version = protocol_versions[_i];
#if SLURM_VERSION_NUMBER >= SLURM_VERSION_NUM(26, 11, 0)
	slurmdbd_msg_t message = { 0 };
#else
	persist_msg_t message = { 0 };
#endif
	buf_t *buffer = init_buf(0);

	_pack_relays(buffer, protocol_version, MAX_UNPACK_MSG_DEPTH + 1, false,
		     NULL);
	_rewind_buffer(buffer);
	/* Skip the relay type to decode its DBD payload directly. */
	set_buf_offset(buffer, sizeof(uint16_t));

	ck_assert_int_ne(unpack_slurmdbd_msg(&message, protocol_version,
					     buffer),
			 SLURM_SUCCESS);
	ck_assert_ptr_null(message.data);
	free_buf(buffer);
}

END_TEST

START_TEST(test_sibling_without_body)
{
	slurm_msg_t message = { { 0 } };
	sib_msg_t sibling = { 0 };
	sib_msg_t *decoded = NULL;
	buf_t *buffer = init_buf(0);

	slurm_msg_t_init(&message);
	message.protocol_version = protocol_versions[_i / 3];
	message.msg_type = sibling_types[_i % 3];
	message.data = &sibling;
	ck_assert_int_eq(pack_msg(&message, buffer), SLURM_SUCCESS);
	_rewind_buffer(buffer);

	ck_assert_int_eq(unpack_msg(&message, buffer), SLURM_SUCCESS);
	decoded = message.data;
	ck_assert_ptr_nonnull(decoded);
	ck_assert_ptr_null(decoded->data);
	ck_assert_uint_eq(remaining_buf(buffer), 0);
	slurm_free_msg_data(message.msg_type, message.data);
	free_buf(buffer);
}

END_TEST

int main(void)
{
	int failures = EINVAL;
	log_options_t log_options = LOG_OPTS_INITIALIZER;
	Suite *suite = suite_create("slurm_protocol_pack");
	TCase *test_case = tcase_create("RPC nesting");
	SRunner *runner = NULL;

	log_options.stderr_level = LOG_LEVEL_FATAL;
	log_init("test_slurm_protocol_pack", log_options, 0, NULL);
	tcase_add_checked_fixture(test_case, _setup, _teardown);
	tcase_add_loop_test(test_case, test_sibling_nesting, 0,
			    ARRAY_SIZE(protocol_versions) *
				    ARRAY_SIZE(sibling_types) *
				    ARRAY_SIZE(sibling_types));
	tcase_add_loop_test(test_case, test_return_list_nesting, 0,
			    ARRAY_SIZE(protocol_versions) *
				    ARRAY_SIZE(sibling_types) *
				    ARRAY_SIZE(sibling_types));
	tcase_add_loop_test(test_case, test_sibling_payload, 0,
			    ARRAY_SIZE(protocol_versions) *
				    ARRAY_SIZE(sibling_types));
	tcase_add_loop_test(test_case, test_return_list_payload, 0,
			    ARRAY_SIZE(protocol_versions) *
				    ARRAY_SIZE(sibling_types));
	tcase_add_loop_test(test_case, test_indirect_nesting, 0,
			    ARRAY_SIZE(protocol_versions) * 3);
	tcase_add_loop_test(test_case, test_persist_init_cleanup, 0,
			    ARRAY_SIZE(protocol_versions));
	tcase_add_loop_test(test_case, test_sibling_without_body, 0,
			    ARRAY_SIZE(protocol_versions) *
				    ARRAY_SIZE(sibling_types));
	suite_add_tcase(suite, test_case);
	runner = srunner_create(suite);
	srunner_run_all(runner, CK_VERBOSE);
	failures = srunner_ntests_failed(runner);
	srunner_free(runner);
	log_fini();

	return failures ? EXIT_FAILURE : EXIT_SUCCESS;
}
