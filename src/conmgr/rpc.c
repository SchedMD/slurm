/*****************************************************************************\
 *  rpc.c - definitions for SLURM rpc connection in connection manager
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

#include <stdint.h>
#include <sys/socket.h>

#include "slurm/slurm_errno.h"

#include "src/common/forward.h"
#include "src/common/pack.h"
#include "src/common/read_config.h"
#include "src/common/slurm_protocol_api.h"
#include "src/common/slurm_protocol_defs.h"
#include "src/common/xmalloc.h"

/*
 * Handlers specific to CON_TYPE_RPC
 */

#include "src/conmgr/conmgr.h"
#include "src/conmgr/mgr.h"
#include "src/conmgr/tls.h"

static int _try_parse_rpc(conmgr_fd_t *con, slurm_msg_t **msg_ptr)
{
	int rc = SLURM_ERROR;
	uint32_t need;
	slurm_msg_t *msg = NULL;
	buf_t *rpc = NULL;
	uint32_t msglen;

	xassert(con->magic == MAGIC_CON_MGR_FD);

	/* based on slurm_msg_recvfrom_timeout() */
	log_flag(NET, "%s: [%s] got %d bytes pending for RPC connection",
		 __func__, con->name, size_buf(con->in));

	xassert(sizeof(msglen) == sizeof(uint32_t));
	if (size_buf(con->in) >= sizeof(msglen)) {
		msglen = ntohl(*(uint32_t *) get_buf_data(con->in));
		log_flag(NET, "%s: [%s] got message length %u for RPC connection with %d bytes pending",
			 __func__, con->name, msglen, size_buf(con->in));
	} else {
		log_flag(NET, "%s: [%s] waiting for message length for RPC connection",
			 __func__, con->name);
		return SLURM_SUCCESS;
	}

	if (msglen > MAX_MSG_SIZE) {
		log_flag(NET, "%s: [%s] rejecting RPC message length: %u",
			 __func__, con->name, msglen);
		return SLURM_PROTOCOL_INSANE_MSG_LENGTH;
	}

	need = sizeof(msglen) + msglen;

	if (size_buf(con->in) < need) {
		uint64_t bytes = need;

		log_flag(NET, "%s: [%s] waiting for message length %u/%u for RPC message",
			 __func__, con->name, size_buf(con->in), need);

		/* Must defer resizing con->in until outside of I/O handler */
		add_work_con_fifo(false, con, resize_input_buffer,
				  (void *) bytes);
		return SLURM_SUCCESS;
	}

	/* there is enough data to unpack now */
	rpc = create_shadow_buf((get_buf_data(con->in) + sizeof(msglen)),
				msglen);
	msg = xmalloc(sizeof(*msg));
	slurm_msg_t_init(msg);
	msg->conmgr_con = conmgr_fd_new_ref(con);
	memcpy(&msg->address, &con->address, sizeof(con->address));

	log_flag_hex(NET_RAW, get_buf_data(rpc), size_buf(rpc),
		     "%s: [%s] unpacking RPC", __func__, con->name);

	if (con_flag(con, FLAG_RPC_RECV_FORWARD)) {
		if ((rc = slurm_unpack_msg_and_forward(msg, &msg->address,
						       con->input_fd, rpc))) {
			/*
			 * if this fails we need to make sure the nodes we
			 * forward to are taken care of and sent back. This way
			 * the control also has a better idea what happened to
			 * us. The forward threads also use msg->ret_list which
			 * is free()ed with msg below, so always wait for them.
			 */
			forward_wait(msg);

			if (msg->auth.ids_set)
				slurm_send_rc_msg(msg, rc);
			else
				debug("%s: incomplete message", __func__);
			log_flag(NET, "%s: [%s] slurm_unpack_msg_and_forward() failed: %s",
			 __func__, con->name, slurm_strerror(rc));
		}
	} else {
		bool require_auth = !con_flag(con, FLAG_IS_OUTBOUND);

		if ((rc = slurm_unpack_received_msg(msg, con->input_fd, rpc,
						    require_auth))) {
			log_flag(NET, "%s: [%s] slurm_unpack_received_msg() failed: %s",
			 __func__, con->name, slurm_strerror(rc));
		}
	}

	if (rc && (rc != SLURM_PROTOCOL_AUTHENTICATION_ERROR)) {
		/*
		 * Always close input_fd on failure as it is not possible to
		 * safely parse another incoming rpc on this connection.
		 * Avoid sending a msg to callback where the msg is an unknown
		 * state.
		 */
		slurm_mutex_lock(&mgr.mutex);
		con_set_status_code(con, rc);
		close_con(true, con);
		slurm_mutex_unlock(&mgr.mutex);
		FREE_NULL_MSG(msg);
	} else {
		log_flag(NET, "%s: [%s] unpacked %u bytes containing %s RPC",
			 __func__, con->name, need,
			 rpc_num2string(msg->msg_type));

		if (rc == SLURM_PROTOCOL_AUTHENTICATION_ERROR) {
			xassert(!msg->auth.ids_set);
			/*
			 * Never trust an unauthenticated message but allow
			 * callback to decide how to proceed
			 */
			msg->auth.ids_set = false;
			msg->auth.uid = SLURM_AUTH_NOBODY;
			msg->auth.gid = SLURM_AUTH_NOBODY;
			msg->conn_is_mtls = false;
			msg->flags |= SLURM_NO_AUTH_CRED;
		} else if (con->tls) {
			msg->conn_is_mtls = tls_is_client_authenticated(con);
		}

		if (con_flag(con, FLAG_RPC_KEEP_BUFFER)) {
			xassert(!msg->buffer);
			msg->buffer = init_buf(size_buf(rpc));
			memcpy(get_buf_data(msg->buffer), get_buf_data(rpc),
			       size_buf(rpc));
			msg->flags |= SLURM_MSG_KEEP_BUFFER;
			set_buf_offset(msg->buffer, size_buf(rpc));
		}

		/* notify conmgr we processed some data successfully */
		set_buf_offset(con->in, need);
	}

	*msg_ptr = msg;

	FREE_NULL_BUFFER(rpc);

	return rc;
}

extern int conmgr_con_reply_rc_and_close(conmgr_fd_ref_t *ref, int rc,
					 uint16_t protocol_version)
{
	int send_rc = EINVAL;
	slurm_msg_t msg = SLURM_MSG_INITIALIZER;

	if (!ref)
		return EINVAL;

	/* Fake request message to construct a reply */
	msg.conmgr_con = conmgr_con_link(ref);
	msg.protocol_version = protocol_version;

	send_rc = slurm_send_rc_msg(&msg, rc);
	conmgr_con_queue_close(ref);

	slurm_free_msg_members(&msg);
	return send_rc;
}

extern uint16_t conmgr_con_peek_rpc_protocol_version(conmgr_fd_ref_t *ref)
{
	conmgr_fd_t *con = NULL;
	uint16_t version = NO_VAL16;
	buf_t *shadow = NULL;

	if (!ref)
		return SLURM_MIN_PROTOCOL_VERSION;

	con = ref->con;

	/*
	 * Wire format: [ msglen (uint32) ][ header, whose first field is the
	 * protocol version (uint16) ]. Peek that version without consuming the
	 * pending RPC so a reply can be packed at a version the peer can parse.
	 */
	if (!con->in ||
	    (size_buf(con->in) < (sizeof(uint32_t) + sizeof(uint16_t))))
		return SLURM_MIN_PROTOCOL_VERSION;

	shadow = create_shadow_buf(get_buf_data(con->in), size_buf(con->in));
	set_buf_offset(shadow, sizeof(uint32_t));
	if (unpack16(&version, shadow))
		version = NO_VAL16;
	FREE_NULL_BUFFER(shadow);

	/* Only trust a version this binary actually supports. */
	if ((version != SLURM_PROTOCOL_VERSION) &&
	    (version != SLURM_ONE_BACK_PROTOCOL_VERSION) &&
	    (version != SLURM_TWO_BACK_PROTOCOL_VERSION) &&
	    (version != SLURM_MIN_PROTOCOL_VERSION))
		return SLURM_MIN_PROTOCOL_VERSION;

	return version;
}

extern int on_rpc_connection_data(conmgr_callback_args_t conmgr_args, void *arg)
{
	int rc;
	conmgr_fd_t *con = conmgr_args.con;
	slurm_msg_t *msg = NULL;

	/*
	 * Secure by default: when TLS is enabled, reject any non-TLS inbound
	 * inet RPC before parsing or dispatching it. Unix domain sockets are
	 * exempt (local).
	 */
	if (conn_tls_enabled() && !con_flag(con, FLAG_TLS_SERVER) &&
	    !con_flag(con, FLAG_TLS_CLIENT) &&
	    (con->address.ss_family != AF_LOCAL)) {
		debug("%s: [%s] rejecting non-TLS RPC connection",
		      __func__, con->name);
		/*
		 * Reply at the pending request's version (the peer chose it, so
		 * the peer can parse the reply) rather than a local constant,
		 * which could be out of the peer's supported range in a
		 * mixed-version cluster.
		 */
		return conmgr_con_reply_rc_and_close(
			conmgr_args.ref, ESLURM_TLS_REQUIRED,
			conmgr_con_peek_rpc_protocol_version(conmgr_args.ref));
	}

	rc = _try_parse_rpc(con, &msg);

	if (!msg) {
		/* RPC not parsed yet */
		return rc;
	}

	log_flag(PROTOCOL, "%s: [%s] received %s RPC %s: %s",
		 __func__, con->name,
		 (rc ? "malformed" : (msg->auth.ids_set ?  "authenticated" :
				      "unauthenticated")),
		 rpc_num2string(msg->msg_type), slurm_strerror(rc));

	log_flag(CONMGR, "%s: [%s] RPC BEGIN msg_type=%s func=0x%"PRIxPTR" unpack_rc[%d]=%s arg=0x%"PRIxPTR,
		 __func__, con->name, rpc_num2string(msg->msg_type),
		 (uintptr_t) con->events->on_msg, rc, slurm_strerror(rc),
		 (uintptr_t) con->arg);
	rc = con->events->on_msg(conmgr_args, msg, rc, con->arg);
	log_flag(CONMGR, "%s: [%s] RPC END func=0x%"PRIxPTR" arg=0x%"PRIxPTR" rc=%s",
		 __func__, con->name,
		 (uintptr_t) con->events->on_msg,
		 (uintptr_t) con->arg, slurm_strerror(rc));

	return rc;
}

extern int conmgr_queue_write_msg(conmgr_fd_t *con, slurm_msg_t *msg)
{
	xassert(con->magic == MAGIC_CON_MGR_FD);
	xassert(msg);

	return write_msg(con, msg);
}

extern int conmgr_con_queue_write_msg(conmgr_fd_ref_t *ref, slurm_msg_t *msg)
{
	if (!ref)
		return EINVAL;

	xassert(ref->magic == MAGIC_CON_MGR_FD_REF);
	xassert(ref->con->magic == MAGIC_CON_MGR_FD);
	xassert(msg);

	return write_msg(ref->con, msg);
}

/*
 * based on _pack_msg() and slurm_send_node_msg() in slurm_protocol_api.c
 */
extern int write_msg(conmgr_fd_t *con, slurm_msg_t *msg)
{
	int rc;
	msg_bufs_t buffers = {0};
	uint32_t msglen = 0;

	xassert(con->magic == MAGIC_CON_MGR_FD);

	if ((msg->protocol_version != NO_VAL16) &&
	    ((msg->protocol_version > SLURM_PROTOCOL_VERSION) ||
	     (msg->protocol_version < SLURM_MIN_PROTOCOL_VERSION))) {
		rc = SLURM_PROTOCOL_VERSION_ERROR;
		error("%s: [%s] Rejecting unsupported %s RPC protocol version: %hu",
		      __func__, con->name, rpc_num2string(msg->msg_type),
		      msg->protocol_version);
		goto cleanup;
	}

	if ((rc = slurm_buffers_pack_msg(msg, &buffers, false)))
		goto cleanup;

	msglen = get_buf_offset(buffers.body) + get_buf_offset(buffers.header);

	if (buffers.auth)
		msglen += get_buf_offset(buffers.auth);

	/*
	 * Persistent connection clients accept replies of any size, so only
	 * limit them by what can be packed.
	 */
	if ((msglen > MAX_MSG_SIZE) && !(msg->flags & SLURM_PERSIST_MSG)) {
		log_flag(NET, "%s: [%s] invalid RPC message length: %u",
			 __func__, con->name, msglen);
		rc = SLURM_PROTOCOL_INSANE_MSG_LENGTH;
		goto cleanup;
	}

	/* switch to network order */
	msglen = htonl(msglen);

	//TODO: handing over the buffers would be better than copying

	if ((rc = conmgr_queue_write_data(con, &msglen, sizeof(msglen))))
		goto cleanup;

	if ((rc = conmgr_queue_write_data(con, get_buf_data(buffers.header),
					  get_buf_offset(buffers.header))))
		goto cleanup;

	if (buffers.auth &&
	    (rc = conmgr_queue_write_data(con, get_buf_data(buffers.auth),
					  get_buf_offset(buffers.auth))))
		goto cleanup;

	rc = conmgr_queue_write_data(con, get_buf_data(buffers.body),
				     get_buf_offset(buffers.body));
cleanup:
	if (!rc) {
		log_flag(PROTOCOL, "%s: [%s] sending RPC %s",
			 __func__, con->name, rpc_num2string(msg->msg_type));
		log_flag(NET, "%s: [%s] sending RPC %s packed into %u bytes",
			 __func__, con->name, rpc_num2string(msg->msg_type),
			 ntohl(msglen));
	} else {
		log_flag(NET, "%s: [%s] error packing RPC %s: %s",
			 __func__, con->name, rpc_num2string(msg->msg_type),
			 slurm_strerror(rc));
	}

	FREE_NULL_MSG_BUFS_MEMBERS(buffers);

	return rc;
}
