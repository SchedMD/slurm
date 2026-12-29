/****************************************************************************\
 *  slurm_protocol_pack.h - definitions for all pack and unpack functions
 *****************************************************************************
 *  Copyright (C) 2002-2007 The Regents of the University of California.
 *  Copyright (C) 2008-2009 Lawrence Livermore National Security.
 *  Produced at Lawrence Livermore National Laboratory (cf, DISCLAIMER).
 *  Written by Kevin Tew <tew1@llnl.gov>.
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

#ifndef _SLURM_PROTOCOL_PACK_H
#define _SLURM_PROTOCOL_PACK_H

#include <inttypes.h>

#include "src/common/pack.h"
#include "src/common/slurm_protocol_defs.h"

#define MAX_UNPACK_MSG_DEPTH 4U

typedef void (*pack_function_t) (void *object,
				 uint16_t protocol_version,
				 buf_t *buffer);

/****************************/
/* Message header functions */
/****************************/

/*
 * packs a slurm protocol header that precedes every slurm message
 * IN header - the header structure to pack
 * IN/OUT buffer - destination of the pack, contains pointers that are
 *			automatically updated
 */
extern void pack_header(header_t *header, buf_t *buffer);

/*
 * unpacks a slurm protocol header that precedes every slurm message
 * OUT header - the header structure to unpack
 * IN/OUT buffer - source of the unpack data, contains pointers that are
 *			automatically updated
 * IN allow_ret_list - accept a header that carries a list of responses
 * RET 0 or error code
 */
extern int unpack_header(header_t *header, buf_t *buffer, bool allow_ret_list);

/**************************************************************************/
/* generic case statement Pack / Unpack methods for slurm protocol bodies */
/**************************************************************************/

/*
 * packs a generic slurm protocol message body
 * IN msg - the body structure to pack (note: includes message type)
 * IN/OUT buffer - destination of the pack, contains pointers that are
 *			automatically updated
 * RET 0 or error code
 */
extern int pack_msg(slurm_msg_t *msg, buf_t *buffer);

/*
 * unpacks a generic slurm protocol message body
 * OUT msg - the body structure to unpack (note: includes message type)
 * IN/OUT buffer - source of the unpack, contains pointers that are
 *			automatically updated
 * RET 0 or error code
 */
extern int unpack_msg(slurm_msg_t *msg, buf_t *buffer);

extern void packstr_with_version(void *object, uint16_t protocol_version,
				 buf_t *buffer);
extern int unpackstr_with_version(void **object, uint16_t protocol_version,
				  buf_t *buffer);
extern int slurm_pack_list(list_t *send_list,
			   void (*pack_function) (void *object,
						  uint16_t rpc_version,
						  buf_t *buffer),
			   buf_t *buffer, uint16_t protocol_version);
extern int slurm_pack_list_until(list_t *send_list,
				 pack_function_t pack_function,
				 buf_t *buffer, uint32_t max_buf_size,
				 uint16_t protocol_version);
extern int slurm_unpack_list(list_t **recv_list,
			     int (*unpack_function) (void **object,
						     uint16_t protocol_version,
						     buf_t *buffer),
			     void (*destroy_function) (void *object),
			     buf_t *buffer, uint16_t protocol_version);

extern void pack_dep_list(list_t *dep_list, buf_t *buffer,
			  uint16_t protocol_version);
extern int unpack_dep_list(list_t **dep_list, buf_t *buffer,
			   uint16_t protocol_version);

extern void pack_multi_core_data(multi_core_data_t *multi_core, buf_t *buffer,
				 uint16_t protocol_version);
extern int unpack_multi_core_data(multi_core_data_t **multi_core, buf_t *buffer,
				  uint16_t protocol_version);

extern void pack_config_response_msg(const slurm_msg_t *smsg, buf_t *buffer);
extern int unpack_config_response_msg(slurm_msg_t *smsg, buf_t *buffer);

extern void pack_job_step_create_request_msg(const slurm_msg_t *smsg,
					     buf_t *buffer);
extern int unpack_job_step_create_request_msg(slurm_msg_t *smsg,
					      buf_t *buffer);
/*
 * Pack/unpack a job_exit_rc_t (the job's exit status and Slurm return code).
 * The unpack macro below jumps to unpack_error on failure.
 */
extern void slurm_pack_job_exit_rc(job_exit_rc_t *msg, buf_t *buffer,
				   uint16_t protocol_version);
extern int slurm_unpack_job_exit_rc(job_exit_rc_t *msg, buf_t *buffer,
				    uint16_t protocol_version);

#define safe_unpack_job_exit_rc(job_exit_rc, buf, version) \
	do { \
		if (slurm_unpack_job_exit_rc(job_exit_rc, buf, version)) \
			goto unpack_error; \
	} while (0)

extern void pack_step_id(slurm_step_id_t *msg, buf_t *buffer,
			 uint16_t protocol_version);
extern int unpack_step_id_members(slurm_step_id_t *msg, buf_t *buffer,
				  uint16_t protocol_version);

extern void slurm_pack_selected_step(void *in, uint16_t protocol_version,
				     buf_t *buffer);
extern int slurm_unpack_selected_step(slurm_selected_step_t **step,
				      uint16_t protocol_version, buf_t *buffer);

extern void slurm_pack_node_alias_addrs(slurm_node_alias_addrs_t *msg,
					buf_t *buffer,
					uint16_t protocol_version);
extern int slurm_unpack_node_alias_addrs(slurm_node_alias_addrs_t **msg_ptr,
					 buf_t *buffer,
					 uint16_t protocol_version);
extern void slurm_pack_stepmgr_job_info(void *in,
					uint16_t protocol_version,
					buf_t *buffer);
extern int slurm_unpack_stepmgr_job_info(void **out,
					 uint16_t protocol_version,
					 buf_t *buffer);
extern void slurm_pack_hres_variable(void *object, uint16_t protocol_version,
				     buf_t *buffer);
extern void slurm_pack_node_hres_info(void *object, uint16_t protocol_version,
				      buf_t *buffer);
extern int slurm_unpack_node_hres_info(void **object, uint16_t protocol_version,
				       buf_t *buffer);

extern void pack_persist_init_req_msg(persist_init_req_msg_t *msg,
				      buf_t *buffer);
extern int unpack_persist_init_req_msg(persist_init_req_msg_t **msg,
				       buf_t *buffer);

extern void pack_persist_rc_msg(persist_rc_msg_t *msg, buf_t *buffer,
				uint16_t protocol_version);
extern int unpack_persist_rc_msg(persist_rc_msg_t **msg, buf_t *buffer,
				 uint16_t protocol_version);

/*
 * Translate ResumeTimeout between uint32_t and the uint16_t sent by protocol
 * versions older than 26.11. NO_VAL and INFINITE keep their meaning, and
 * finite values above 65533 (NO_VAL16 - 1) are capped to it.
 * When 26.05 is no longer supported, remove these functions.
 */
extern uint16_t xlate_resume_timeout_new2old(uint32_t resume_timeout);
extern uint32_t xlate_resume_timeout_old2new(uint16_t resume_timeout);

#endif
