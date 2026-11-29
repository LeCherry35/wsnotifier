"""The crontab's days and times from the environment.

`docker/crontab` is a template: each line starts with a `{name}` placeholder,
filled at container start (`docker/entrypoint.sh`) from `CRON_<NAME>_DAYS` and
`CRON_<NAME>_TIME`, or for the two repeating lines `CRON_TICK_EVERY_MINUTES`
and `CRON_STREAM_TIMES_MINUTES`. Unset means the default below. A bad value
raises, so the container stops at start rather than missing a job. Reasoning
for the defaults: docs/schedule.md.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass

DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
DAILY = "DAILY"


class ScheduleError(ValueError):
    pass


@dataclass(frozen=True)
class Job:
    name: str
    days: str
    time: str

    @property
    def var(self) -> str:
        return f"CRON_{self.name.upper()}"


JOBS = (
    Job("research", "THU,SUN", "06:00"),
    Job("wsdb_audit", "MON,FRI", "06:00"),
    Job("record_results", DAILY, "04:40"),
    Job("results_all", "SUN", "21:00"),
    Job("results_yesterday", DAILY, "12:00"),
    Job("dedupe", "SUN", "22:00"),
    Job("agent_ping", DAILY, "05:50"),
    Job("roundups", "MON", "00:01"),
    Job("morning", DAILY, "07:02"),
    Job("review_feed", DAILY, "08:30"),
)
TICK_VAR, TICK_DEFAULT = "CRON_TICK_EVERY_MINUTES", "15"
STREAM_TIMES_VAR, STREAM_TIMES_DEFAULT = "CRON_STREAM_TIMES_MINUTES", "13,43"

_TIME = re.compile(r"(\d{1,2}):(\d{2})")
_PLACEHOLDER = re.compile(r"^\{([a-z_]+)\}", re.MULTILINE)


def _get(env: Mapping[str, str], var: str, default: str) -> str:
    return (env.get(var) or "").strip() or default


def parse_days(var: str, value: str) -> tuple[str, ...]:
    """`DAILY` or a comma list of MON..SUN, returned in week order."""
    value = value.upper().replace(" ", "")
    if value == DAILY:
        return DAYS
    days = value.split(",")
    bad = [d for d in days if d not in DAYS]
    if bad or len(set(days)) != len(days):
        raise ScheduleError(
            f"{var} must be {DAILY} or a comma list of {','.join(DAYS)} "
            f"without repeats, got {value!r}"
        )
    return tuple(d for d in DAYS if d in days)


def parse_time(var: str, value: str) -> tuple[int, int]:
    m = _TIME.fullmatch(value)
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise ScheduleError(f"{var} must be HH:MM (00:00-23:59), got {value!r}")
    return int(m[1]), int(m[2])


def _job_expr(env: Mapping[str, str], job: Job) -> tuple[str, tuple[str, ...], tuple[int, int]]:
    days = parse_days(f"{job.var}_DAYS", _get(env, f"{job.var}_DAYS", job.days))
    hour, minute = parse_time(f"{job.var}_TIME", _get(env, f"{job.var}_TIME", job.time))
    dow = "*" if days == DAYS else ",".join(days)
    return f"{minute} {hour} * * {dow}", days, (hour, minute)


def _tick_expr(env: Mapping[str, str]) -> str:
    value = _get(env, TICK_VAR, TICK_DEFAULT)
    if not value.isdigit() or int(value) >= 60 or int(value) == 0 or 60 % int(value):
        raise ScheduleError(f"{TICK_VAR} must divide 60 (1-30), got {value!r}")
    return f"*/{int(value)} * * * *"


def _stream_times_expr(env: Mapping[str, str]) -> str:
    value = _get(env, STREAM_TIMES_VAR, STREAM_TIMES_DEFAULT).replace(" ", "")
    parts = value.split(",")
    if not all(p.isdigit() and int(p) <= 59 for p in parts) or len(set(parts)) != len(parts):
        raise ScheduleError(
            f"{STREAM_TIMES_VAR} must be a comma list of minutes 0-59, got {value!r}"
        )
    return f"{','.join(str(m) for m in sorted(int(p) for p in parts))} * * * *"


def expressions(env: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """Every placeholder's cron expression, and warnings about the choice."""
    exprs: dict[str, str] = {}
    when: dict[str, tuple[tuple[str, ...], tuple[int, int]]] = {}
    for job in JOBS:
        exprs[job.name], days, at = _job_expr(env, job)
        when[job.name] = (days, at)
    exprs["tick"] = _tick_expr(env)
    exprs["stream_times"] = _stream_times_expr(env)

    warnings = []
    (r_days, r_at), (a_days, a_at) = when["research"], when["wsdb_audit"]
    if r_at == a_at and set(r_days) & set(a_days):
        warnings.append(
            "research and wsdb-audit start together; both need agent-no-web's "
            "one slot, so one of them is locked out"
        )
    if when["roundups"][0] != ("MON",):
        warnings.append(
            "roundups not on MON only: post-week always shows the Mon-Sun week "
            "it is posted in, keyed on its Monday"
        )
    return exprs, warnings


def render(template: str, env: Mapping[str, str]) -> tuple[str, list[str]]:
    exprs, warnings = expressions(env)
    names = set(_PLACEHOLDER.findall(template))
    if unknown := names - exprs.keys():
        raise ScheduleError(f"unknown placeholder(s) in crontab: {sorted(unknown)}")
    if missing := exprs.keys() - names:
        raise ScheduleError(f"crontab lacks placeholder(s): {sorted(missing)}")
    return _PLACEHOLDER.sub(lambda m: exprs[m[1]], template), warnings


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("usage: python -m wsnotifier.schedule TEMPLATE OUT", file=sys.stderr)
        return 2
    with open(args[0], encoding="utf-8") as f:
        template = f.read()
    try:
        text, warnings = render(template, os.environ)
    except ScheduleError as exc:
        print(f"schedule: {exc}", file=sys.stderr)
        return 1
    for w in warnings:
        print(f"schedule: warning: {w}", file=sys.stderr)
    with open(args[1], "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
