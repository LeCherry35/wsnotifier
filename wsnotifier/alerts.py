"""Agent failures, told to a Telegram chat - once per kind, then a reminder, then all-clear.

The same chat also gets what `dedupe` changed (`notify_dedupe`), failed feed
reviews (`notify_review`), yesterday's events still without results
(`notify_results_missing`) and each wsdb audit (`notify_audit`), unsuppressed:
each is one message per run.

Without them an expired CLAUDE_CODE_OAUTH_TOKEN looks like a quiet week: the
roundups keep posting, because they do not call the agent.

Everything here is best-effort and **never raises**, the rule `agent.write_log`
follows for the same reason: a run must not fail, or be reported as failing
differently, because the message about it could not be sent.

Repeats are suppressed through a small JSON file in WORK_DIR. A failure is keyed
by its kind alone when the kind is about the agent as a whole - an expired token
fails every pipeline the same way, and one message says so - and by pipeline and
kind otherwise, since one skill writing bad output says nothing about the rest.
A key is reported when first seen and again every ALERT_REPEAT_HOURS while it
lasts; the next success that clears it sends one all-clear.
"""

from __future__ import annotations

import datetime as dt
import json
import socket
import sys
from pathlib import Path
from typing import Any

from wsnotifier import telegram
from wsnotifier.agent import AgentFailure
from wsnotifier.config import Config

#: Kinds that mean the agent cannot work at all, whichever pipeline ran it.
GLOBAL_KINDS = frozenset({"not_installed", "auth", "limit", "api_error"})

#: A source Python reads itself - EMS, thecwsa.org - that could not be read
#: or no longer parses. No agent is involved, but it is the same kind of
#: silent gap, so it goes through the same open/remind/clear bookkeeping.
SOURCE_KIND = "source"

STATE_NAME = "alert-state.json"

#: Room left under Telegram's 4096 for the header and summary around the detail.
_DETAIL_CHARS = 2500


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _key(pipeline: str, kind: str) -> str:
    return kind if kind in GLOBAL_KINDS else f"{pipeline}:{kind}"


def _state_path(cfg: Config) -> Path:
    return cfg.work_dir / STATE_NAME


def _load(cfg: Config) -> dict[str, Any]:
    """The suppression state. Unreadable means empty, which means "send"."""
    try:
        data = json.loads(_state_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(cfg: Config, state: dict[str, Any]) -> None:
    try:
        _state_path(cfg).write_text(json.dumps(state, indent=2), encoding="utf-8")
    except OSError as exc:
        _warn(f"could not write {STATE_NAME}: {exc}")


def _warn(message: str) -> None:
    print(f"alerts: {message}", file=sys.stderr, flush=True)


def send(cfg: Config, text: str, reply_markup: dict[str, Any] | None = None) -> bool:
    """Send one HTML message to every alert chat. True if any got it; never raises.

    One chat refusing - a user who blocked the bot - must not cost the others
    their alert, so each is tried on its own.
    """
    if not cfg.alert_chat_ids:
        return False
    if not cfg.alert_bot_token:
        _warn("alert chats are set but their bot token is not; alert dropped")
        return False
    delivered = False
    for chat_id in cfg.alert_chat_ids:
        try:
            telegram.send_message(
                cfg.alert_bot_token, chat_id, text, reply_markup=reply_markup
            )
        except Exception as exc:  # noqa: BLE001 - an alert must never fail the run
            _warn(f"could not send to {chat_id}: {exc}")
            continue
        delivered = True
    return delivered


def _parse_time(raw: object) -> dt.datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        return dt.datetime.fromisoformat(raw)
    except ValueError:
        return None


def render_failure(
    pipeline: str,
    failure: AgentFailure,
    *,
    report_id: int | None = None,
    entry: dict[str, Any] | None = None,
    buttons: bool = False,
) -> str:
    esc = telegram.escape
    repeat = entry is not None and entry.get("count", 1) > 1
    if repeat:
        head = "still failing"
    else:
        head = "source unreadable" if failure.kind == SOURCE_KIND else "agent failed"
    lines = [f"⚠️ <b>{esc(pipeline)}</b> {head}: <b>{esc(failure.kind)}</b>"]
    if repeat and entry is not None:
        lines.append(
            f"{entry['count']} failed runs since {esc(str(entry.get('first_seen', '?')))[:16]} UTC"
            f" ({esc(', '.join(entry.get('pipelines', [])))})"
        )
    lines.append(esc(failure.summary))
    where = [socket.gethostname()]
    if report_id is not None:
        where.append(f"report #{report_id}")
    lines.append(esc(" · ".join(where)))
    detail = failure.detail
    if len(detail) > _DETAIL_CHARS:
        detail = detail[:_DETAIL_CHARS] + " [...]"
    lines.append(f"<pre>{esc(detail)}</pre>")
    if buttons:
        lines.append("<i>Press Explain, or reply to ask about it.</i>")
    return "\n".join(lines)


def explain_button(report_id: int | None) -> dict[str, Any]:
    """The [Explain] inline button. Its data names the report, when there is one.

    Telegram caps callback_data at 64 bytes; `explain:<id>` is a fraction of it.
    The chat bot reads the alert's own text off the pressed message, so nothing
    else needs to ride along.
    """
    data = "explain" if report_id is None else f"explain:{report_id}"
    return {"inline_keyboard": [[{"text": "Explain", "callback_data": data}]]}


def notify_failure(
    cfg: Config,
    pipeline: str,
    failure: AgentFailure,
    *,
    report_id: int | None = None,
) -> bool:
    """Record one failure and alert if its key is new or due a reminder.

    Returns whether a message went out. Off entirely when alerts are off,
    state included, so a machine with no alerts keeps no file.
    """
    if not cfg.alerts_enabled:
        return False
    try:
        now = _now()
        state = _load(cfg)
        key = _key(pipeline, failure.kind)
        entry = state.get(key)
        if not isinstance(entry, dict):
            entry = {"first_seen": now.isoformat(), "count": 0, "pipelines": []}
        entry["count"] = int(entry.get("count", 0)) + 1
        if pipeline not in entry.setdefault("pipelines", []):
            entry["pipelines"].append(pipeline)

        last = _parse_time(entry.get("last_sent"))
        due = last is None or now - last >= dt.timedelta(hours=cfg.alert_repeat_hours)
        sent = False
        if due:
            sent = send(
                cfg,
                render_failure(
                    pipeline,
                    failure,
                    report_id=report_id,
                    entry=entry,
                    buttons=cfg.alert_buttons,
                ),
                explain_button(report_id) if cfg.alert_buttons else None,
            )
            if sent:
                entry["last_sent"] = now.isoformat()
        state[key] = entry
        _save(cfg, state)
        return sent
    except Exception as exc:  # noqa: BLE001
        _warn(f"notify_failure: {exc!r}")
        return False


def notify_source_failure(
    cfg: Config, pipeline: str, message: str, *, report_id: int | None = None
) -> bool:
    """A prefetch step could not read its source. Cleared by `notify_success(pipeline)`.

    `pipeline` is the step's own name (`cwsa-source`, `iwwf-source`), apart
    from the agent pipeline it runs before, so the agent succeeding does not
    clear it and its success does not clear the agent's.
    """
    failure = AgentFailure(kind=SOURCE_KIND, summary=f"{pipeline}: {message}", detail=message)
    return notify_failure(cfg, pipeline, failure, report_id=report_id)


def notify_success(cfg: Config, pipeline: str) -> bool:
    """Clear what a successful run of `pipeline` disproves, and say so once.

    A success clears every global kind - the agent evidently authenticates and
    answers - and this pipeline's own kinds, but not another pipeline's: one
    skill working says nothing about another writing bad output.
    """
    if not cfg.alerts_enabled:
        return False
    try:
        state = _load(cfg)
        cleared = {
            key: entry
            for key, entry in state.items()
            if key in GLOBAL_KINDS or key.startswith(f"{pipeline}:")
        }
        if not cleared:
            return False
        for key in cleared:
            del state[key]
        _save(cfg, state)
        runs = sum(int(e.get("count", 0)) for e in cleared.values() if isinstance(e, dict))
        kinds = ", ".join(sorted(cleared))
        text = (
            f"✅ <b>{telegram.escape(pipeline)}</b> OK again - cleared "
            f"{telegram.escape(kinds)} after {runs} failed run(s)\n"
            f"{telegram.escape(socket.gethostname())}"
        )
        return send(cfg, text)
    except Exception as exc:  # noqa: BLE001
        _warn(f"notify_success: {exc!r}")
        return False


def notify_dedupe(
    cfg: Config, applied: Any, *, trigger: str = "dedupe", report_id: int | None = None
) -> bool:
    """What a dedupe run changed, in one message. Silent when nothing changed.

    `applied` is a `dedupe.Applied` (typed loosely: dedupe imports models,
    which this module must not). `trigger` names who asked - the weekly
    dedupe or a feed review that found a duplicate. `report_id` is the run's
    `kind='dedupe'` row; None for `--from-output`, which keeps none.
    """
    if not cfg.alerts_enabled or not applied.changed:
        return False
    try:
        esc = telegram.escape
        counts = (
            f"merged {applied.events_merged} event(s), {applied.riders_merged} rider(s), "
            f"{applied.places_merged} place(s); {applied.aliases} club alias(es), "
            f"{applied.distinct} new distinct pair(s), {applied.clubs_linked} rider(s) given a club"
        )
        run = f" #{report_id}" if report_id is not None else ""
        lines = [f"🧹 <b>{esc(trigger)}{run}</b>: {esc(counts)}"]
        lines += [f"• {esc(line)}" for line in applied.lines[:30]]
        if len(applied.lines) > 30:
            lines.append(f"… and {len(applied.lines) - 30} more")
        if applied.skipped:
            lines.append(f"{len(applied.skipped)} pair(s) skipped; see the log")
        lines.append(esc(socket.gethostname()))
        return send(cfg, "\n".join(lines))
    except Exception as exc:  # noqa: BLE001
        _warn(f"notify_dedupe: {exc!r}")
        return False


def notify_results_missing(
    cfg: Config, day: dt.date, missing: list[tuple[str, str]]
) -> bool:
    """The events that ended on `day` still without results, each with why. Silent when none."""
    if not cfg.alerts_enabled or not missing:
        return False
    try:
        esc = telegram.escape
        lines = [f"📭 <b>results missing</b> for {len(missing)} event(s) that ended {day.isoformat()}"]
        lines += [f"• {esc(name)}: {esc(reason[:300])}" for name, reason in missing[:30]]
        if len(missing) > 30:
            lines.append(f"… and {len(missing) - 30} more")
        lines.append(esc(socket.gethostname()))
        return send(cfg, "\n".join(lines))
    except Exception as exc:  # noqa: BLE001
        _warn(f"notify_results_missing: {exc!r}")
        return False


def notify_bad_countries(
    cfg: Config, lines: tuple[str, ...], *, report_id: int | None = None
) -> bool:
    """The records `ingest` refused for a country that is not one. Silent when none.

    Sent every run that refuses one: the event stays out of the catalogue until
    `countries.py` learns the name, and nothing else will say so.
    """
    if not cfg.alerts_enabled or not lines:
        return False
    try:
        esc = telegram.escape
        run = f" #{report_id}" if report_id is not None else ""
        text = [f"🌍 <b>unrecognised country</b>{run}: {len(lines)} record(s) not stored"]
        text += [f"• {esc(line[:300])}" for line in lines[:30]]
        if len(lines) > 30:
            text.append(f"… and {len(lines) - 30} more")
        text.append(esc(socket.gethostname()))
        return send(cfg, "\n".join(text))
    except Exception as exc:  # noqa: BLE001
        _warn(f"notify_bad_countries: {exc!r}")
        return False


def notify_bad_rider_names(cfg: Config, rejected: list[Any], *, source: str) -> bool:
    """Events whose results were not stored: a rider name was not a name, or
    fit two namesakes with nothing to choose between them.

    `rejected` is `athletes.RefusedRiders` (`BadRiderNames`, `AmbiguousRiders`).
    Silent when empty. Sent every run that refuses one: the event stays
    unrecorded until its source is read right or a person settles the
    namesakes, and nothing else will say so.
    """
    if not cfg.alerts_enabled or not rejected:
        return False
    try:
        esc = telegram.escape
        text = [
            f"🚫 <b>rider names refused</b> ({esc(source)}): "
            f"{len(rejected)} event(s) not recorded"
        ]
        for refusal in rejected[:10]:
            names = ", ".join(
                f"{esc(repr(name))} ({esc(where)})" for name, where in refusal.names[:5]
            )
            more = f" and {len(refusal.names) - 5} more" if len(refusal.names) > 5 else ""
            why = getattr(refusal, "reason", "refused")
            why = "" if why == "refused" else f"{esc(why)}: "
            text.append(f"• {esc(refusal.event_name)}: {why}{names}{more}")
        if len(rejected) > 10:
            text.append(f"… and {len(rejected) - 10} more event(s)")
        text.append(esc(socket.gethostname()))
        return send(cfg, "\n".join(text))
    except Exception as exc:  # noqa: BLE001
        _warn(f"notify_bad_rider_names: {exc!r}")
        return False


def notify_namesakes(
    cfg: Config, found: list[tuple[str, list[str]]], *, source: str
) -> bool:
    """Recorded events that stored a rider beside a same-name, same-country
    rider born another year (`athletes.Recorded.namesakes`).

    Two people, usually; sometimes a mistyped birth year that split one rider
    in two, which dedupe will not catch (it skips riders born apart). Silent
    when empty.
    """
    if not cfg.alerts_enabled or not found:
        return False
    try:
        esc = telegram.escape
        text = [f"👥 <b>namesakes stored</b> ({esc(source)}): {len(found)} event(s)"]
        for event_name, lines in found[:10]:
            text.append(f"• {esc(event_name)}: " + "; ".join(esc(line) for line in lines[:5]))
        if len(found) > 10:
            text.append(f"… and {len(found) - 10} more event(s)")
        text.append(esc(socket.gethostname()))
        return send(cfg, "\n".join(text))
    except Exception as exc:  # noqa: BLE001
        _warn(f"notify_namesakes: {exc!r}")
        return False


def notify_roster_mismatch(
    cfg: Config, mismatches: list[tuple[str, list[str]]], *, source: str
) -> bool:
    """Recorded events whose participants and podiums disagree.

    `mismatches` is (event name, `athletes.Recorded.gaps` lines). The results
    were stored all the same: this says the participant list was read short,
    so a person can re-read it. Silent when empty.
    """
    if not cfg.alerts_enabled or not mismatches:
        return False
    try:
        esc = telegram.escape
        text = [
            f"⚠️ <b>participants and podiums disagree</b> ({esc(source)}): "
            f"{len(mismatches)} event(s)"
        ]
        for event_name, lines in mismatches[:10]:
            text.append(f"• {esc(event_name)}: " + "; ".join(esc(line) for line in lines))
        if len(mismatches) > 10:
            text.append(f"… and {len(mismatches) - 10} more event(s)")
        text.append(esc(socket.gethostname()))
        return send(cfg, "\n".join(text))
    except Exception as exc:  # noqa: BLE001
        _warn(f"notify_roster_mismatch: {exc!r}")
        return False


def notify_review(
    cfg: Config, payload: dict[str, Any], *, report_id: int | None, channel: str
) -> bool:
    """A failed feed review: its cause and every issue, with links to the posts."""
    if not cfg.alerts_enabled or payload.get("review_passed", True):
        return False
    try:
        esc = telegram.escape
        username = channel[1:] if channel.startswith("@") else None
        lines = [f"🔎 <b>feed review failed</b>: <b>{esc(str(payload.get('cause')))}</b>"]
        for issue in payload.get("issues", [])[:15]:
            posts = ", ".join(
                f'<a href="https://t.me/{username}/{m}">{m}</a>' if username else str(m)
                for m in issue.get("message_ids", [])
            )
            lines.append(f"• {esc(issue.get('cause', '?'))}: {esc(str(issue.get('note', ''))[:300])} [{posts}]")
        if payload.get("comment"):
            lines.append(f"<i>{esc(payload['comment'])}</i>")
        where = [socket.gethostname()] + ([f"report #{report_id}"] if report_id else [])
        lines.append(esc(" · ".join(where)))
        return send(cfg, "\n".join(lines))
    except Exception as exc:  # noqa: BLE001
        _warn(f"notify_review: {exc!r}")
        return False


#: At most this many issue bullets in one audit message; the rest are counted.
AUDIT_MAX_ISSUES = 15


def audit_message(
    subject: dict[str, Any],
    answer: dict[str, Any],
    unverified: list[str],
    *,
    report_id: int | None,
    host: str | None = None,
) -> str:
    """The audit as one HTML message under Telegram's limit.

    A clean run is the rider's bio and the rider most like them. Anything
    wrong - an issue the agent found, or an id of its answer the database
    does not hold - turns the header into a warning and is listed under it.
    Too long: issue bullets go first, then the bio is cut.
    """
    esc = telegram.escape
    issues = list(answer.get("issues") or [])
    problems = len(issues) + len(unverified)
    who = f"{subject.get('name')}" + (f" ({subject['country']})" if subject.get("country") else "")
    ref = f"#{subject.get('id')}"
    if problems:
        head = f"⚠️ <b>wsdb audit: {problems} problem(s)</b> · {esc(who)} {esc(ref)}"
    else:
        head = f"🏄 <b>{esc(who)}</b> {esc(ref)}"
    similar = answer.get("similar")
    if similar:
        like = (
            f"<b>Most similar:</b> {esc(str(similar.get('name')))} #{esc(str(similar.get('sportsman_id')))}"
            f" - {esc(str(similar.get('reason', '')))}"
        )
    else:
        like = "<b>Most similar:</b> none found"
    bullets = [
        f"• {esc(str(issue.get('kind')))} {esc(str(issue.get('table')))} "
        f"{esc(', '.join(map(str, issue.get('row_ids') or [])))}: {esc(str(issue.get('note', ''))[:300])}"
        for issue in issues
    ] + [f"• unverified: {esc(line)}" for line in unverified]
    where = [host or socket.gethostname()] + ([f"report #{report_id}"] if report_id else [])
    foot = esc(" · ".join(where))
    bio = str(answer.get("bio", ""))

    def build(shown: int, bio_chars: int) -> str:
        text = bio if len(bio) <= bio_chars else bio[: max(bio_chars - 1, 0)] + "…"
        lines = [head, esc(text), like]
        if bullets:
            lines.append("")
            lines += bullets[:shown]
            if shown < len(bullets):
                lines.append(f"… and {len(bullets) - shown} more in the report")
        lines.append(foot)
        return "\n".join(lines)

    shown, bio_chars = min(len(bullets), AUDIT_MAX_ISSUES), len(bio)
    message = build(shown, bio_chars)
    while telegram.message_length(message) > telegram.MAX_MESSAGE_CHARS and shown > 0:
        shown -= 1
        message = build(shown, bio_chars)
    while telegram.message_length(message) > telegram.MAX_MESSAGE_CHARS and bio_chars > 0:
        bio_chars = max(bio_chars - 200, 0)
        message = build(shown, bio_chars)
    return message


def notify_audit(
    cfg: Config,
    subject: dict[str, Any],
    answer: dict[str, Any],
    unverified: list[str],
    *,
    report_id: int | None,
) -> bool:
    """Every wsdb audit, clean or not: the bio always, the problems when there are any."""
    if not cfg.alerts_enabled:
        return False
    try:
        return send(cfg, audit_message(subject, answer, unverified, report_id=report_id))
    except Exception as exc:  # noqa: BLE001
        _warn(f"notify_audit: {exc!r}")
        return False
