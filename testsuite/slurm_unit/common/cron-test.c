/*****************************************************************************\
 *  cron-test.c - Test the next start of cron entries with a "*" minute.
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
#include <string.h>
#include <time.h>

static time_t _get_wall_time(time_t *now);

#define time(now) _get_wall_time(now)

#include "src/common/cron.c"

#undef time

static time_t wall_time;
static int failures;

/*
 * Supply a fixed wall clock.
 * OUT now - optional wall timestamp
 * RET fake wall timestamp
 */
static time_t _get_wall_time(time_t *now)
{
	if (now)
		*now = wall_time;
	return wall_time;
}

static time_t _date(int year, int month, int day, int hour, int min)
{
	struct tm tm = {
		.tm_year = year - 1900,
		.tm_mon = month - 1,
		.tm_mday = day,
		.tm_hour = hour,
		.tm_min = min,
	};

	return slurm_mktime(&tm);
}

static void _set_field(cron_entry_t *entry, bitstr_t *b, int wild_flag,
		       const char *value)
{
	if (!strcmp(value, "*")) {
		bit_set_all(b);
		entry->flags |= wild_flag;
	} else if (bit_unfmt(b, value)) {
		abort();
	}
}

/*
 * Compare the next start of an entry with a "*" minute.
 * IN hour, day, month, weekday - crontab fields
 * IN now - wall clock time at which the next start is computed
 * IN expect - expected next start
 */
static void _check(const char *hour, const char *day, const char *month,
		   const char *weekday, time_t now, time_t expect)
{
	cron_entry_t *entry = new_cron_entry();
	time_t next;

	_set_field(entry, entry->minute, CRON_WILD_MINUTE, "*");
	_set_field(entry, entry->hour, CRON_WILD_HOUR, hour);
	_set_field(entry, entry->day_of_month, CRON_WILD_DOM, day);
	_set_field(entry, entry->month, CRON_WILD_MONTH, month);
	_set_field(entry, entry->day_of_week, CRON_WILD_DOW, weekday);
	if (!valid_cron_entry(entry))
		abort();

	wall_time = now;
	next = calc_next_cron_start(entry, 0);
	if (next != expect) {
		char got_str[32], expect_str[32], now_str[32];
		struct tm tm;

		strftime(now_str, sizeof(now_str), "%a %F %R",
			 gmtime_r(&now, &tm));
		strftime(got_str, sizeof(got_str), "%a %F %R",
			 gmtime_r(&next, &tm));
		strftime(expect_str, sizeof(expect_str), "%a %F %R",
			 gmtime_r(&expect, &tm));
		printf("\"* %s %s %s %s\" at %s: got %s, expected %s\n", hour,
		       day, month, weekday, now_str, got_str, expect_str);
		failures++;
	}

	free_cron_entry(entry);
}

int main(void)
{
	setenv("TZ", "UTC0", 1);
	tzset();

	/* 2026-12-14 is a Monday. Minute 59 rolls into the next hour */
	_check("8", "*", "*", "*", _date(2026, 12, 14, 8, 59),
	       _date(2026, 12, 15, 8, 0));
	_check("*", "*", "*", "1-5", _date(2026, 12, 18, 23, 59),
	       _date(2026, 12, 21, 0, 0));
	_check("8-17", "*", "*", "1-5", _date(2026, 12, 18, 17, 59),
	       _date(2026, 12, 21, 8, 0));
	_check("23", "*", "*", "5", _date(2026, 12, 18, 23, 59),
	       _date(2026, 12, 25, 23, 0));
	_check("*", "14", "*", "*", _date(2026, 12, 14, 23, 59),
	       _date(2027, 1, 14, 0, 0));
	_check("*", "*", "12", "*", _date(2026, 12, 31, 23, 59),
	       _date(2027, 12, 1, 0, 0));

	/* Within the schedule the next minute is used */
	_check("8", "*", "*", "*", _date(2026, 12, 14, 8, 30),
	       _date(2026, 12, 14, 8, 31));
	_check("8-17", "*", "*", "1-5", _date(2026, 12, 14, 8, 59),
	       _date(2026, 12, 14, 9, 0));

	return failures ? EXIT_FAILURE : EXIT_SUCCESS;
}
