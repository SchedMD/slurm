/*****************************************************************************\
 *  scrontab_parse-test.c - Test the values selected by crontab fields.
 *****************************************************************************
 *  This file is part of Slurm, a resource management program.
 *  For details, see <https://slurm.schedmd.com/>.
 *
 *  Slurm is free software; you can redistribute it and/or modify it under
 *  the terms of the GNU General Public License as published by the Free
 *  Software Foundation; either version 2 of the License, or (at your option)
 *  any later version.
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

#include <stdio.h>
#include <stdlib.h>

#include "src/scrontab/parse.c"

slurm_opt_t opt;

static int failures;

/*
 * Parse a crontab line and compare the values selected by one of its fields.
 * IN line - crontab line
 * IN field - 0 minute, 1 hour, 2 day of month, 3 month, 4 day of week
 * IN expect - selected values, NULL if the line has to be rejected
 */
static void _check(const char *line, int field, const char *expect)
{
	char *copy = xstrdup(line), *got = NULL;
	cron_entry_t *entry = cronspec_to_bitstring(copy);

	if (entry) {
		bitstr_t *fields[] = { entry->minute, entry->hour,
				       entry->day_of_month, entry->month,
				       entry->day_of_week };

		got = bit_fmt_full(fields[field]);
	}

	if (xstrcmp(got, expect)) {
		printf("\"%s\": got %s, expected %s\n", line,
		       got ? got : "rejected", expect ? expect : "rejected");
		failures++;
	}

	xfree(got);
	xfree(copy);
	free_cron_entry(entry);
}

int main(void)
{
	/* A step counts from the start of its range */
	_check("0 9-17/2 * * * cmd", 1, "9,11,13,15,17");
	_check("5-59/15 * * * * cmd", 0, "5,20,35,50");
	_check("0 0 11-20/3 * * cmd", 2, "11,14,17,20");
	_check("0 0 1 2-12/3 * cmd", 3, "2,5,8,11");
	_check("0 0 * * 0-6/2 cmd", 4, "0,2,4,6");

	/* and applies to that range only */
	_check("5,10-50/20 * * * * cmd", 0, "5,10,30,50");

	/* "*" in the day of week field starts on Sunday */
	_check("0 0 * * */2 cmd", 4, "0,2,4,6");

	/* The day has to exist in one of the months selected */
	_check("0 0 31 2-4/2 * cmd", 3, NULL);

	/* Unchanged: "*" in other fields, single values and names */
	_check("*/15 * * * * cmd", 0, "0,15,30,45");
	_check("0 0 */2 */3 * cmd", 3, "1,4,7,10");
	_check("0/15 * * * * cmd", 0, "0");
	_check("1,2,3/2 * * * * cmd", 0, "2");
	_check("0 0 * * mon/2 cmd", 4, "1");
	_check("5/15 * * * * cmd", 0, NULL);
	_check("1-5/2/3 * * * * cmd", 0, NULL);

	return failures ? EXIT_FAILURE : EXIT_SUCCESS;
}
