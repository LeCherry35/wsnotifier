"""Human-readable run summary on stdout."""

from __future__ import annotations

import sys

from wsnotifier.models import Report

#: Null fields are skipped, which is what lets one renderer serve both
#: pipelines: a research run has no `retired_count` and a resource run has no
#: `lookahead_days`, and neither prints a line for the other's numbers.
_FIELDS = (
    ("kind", "kind"),
    ("status", "status"),
    ("lookahead_days", "lookahead"),
    ("known_exported", "known exported"),
    ("new_count", "new"),
    ("changed_count", "changed"),
    ("verified_count", "verified"),
    ("retired_count", "retired"),
    ("unmatched_count", "unmatched"),
    ("agent_exit_code", "agent exit"),
    ("agent_duration_seconds", "agent seconds"),
    ("agent_cost_usd", "agent cost usd"),
)


def render(report: Report) -> str:
    lines = [f"run #{report.id}"]
    for attr, label in _FIELDS:
        value = getattr(report, attr)
        if value is not None:
            lines.append(f"  {label:<15} {value}")
    if report.error:
        lines.append(f"  {'error':<15} {report.error}")
    if report.comment:
        lines.append("")
        lines.append("agent comment:")
        lines.append(f"  {report.comment}")
    if report.suggested_sources:
        lines.append("")
        lines.append(f"suggested sources ({len(report.suggested_sources)}):")
        for source in report.suggested_sources:
            lines.append(f"  - {source.get('name')} {source.get('url')}")
            note = source.get("note")
            if note:
                lines.append(f"      {note}")
    return "\n".join(lines)


def use_utf8_stdout() -> None:
    """Event names carry emoji and Cyrillic; a cp1251 console would raise."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def print_summary(report: Report) -> None:
    use_utf8_stdout()
    print(render(report))
