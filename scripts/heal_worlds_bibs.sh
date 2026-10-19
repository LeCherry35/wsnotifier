#!/usr/bin/env bash
# One-off prod cleanup for the 2026 IWWF Worlds (26IWWF10, event c4266a62),
# whose start list stored 120 riders under their bib, `(56)`, on 2026-10-18.
# The story and the counts: docs/BIB_ISSUE_temp.md.
#
#   scripts/heal_worlds_bibs.sh            # check, print every change, write nothing
#   scripts/heal_worlds_bibs.sh --apply    # back up, then clean up
#
# Run from the repo root on the prod host, after the `namesakes` deploy and
# `wsnotifier migrate` (identity index with birth_year). It:
#   1. gives #690 (Solovev Andrei, IWF, the Grom medallist) birth year 2014, so
#      the re-record can tell him from the 1985 Solovev Andrei;
#   2. deletes the dedupe verdicts the bib rows caused: the `team:` keys naming a
#      rider, report #119's rider verdicts (191-208), any naming a bib row;
#   3. deletes the 120 bib rows (none holds a medal).
# Then it prints the re-record that writes the riders back from the start list.
# One transaction; stops before any write if prod is not as described.
set -euo pipefail

APPLY=0
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

EVENT=c4266a62-156b-4abf-bc02-82b34122bb44
EXEC=(docker compose --profile cron exec -T app)

if [ "$APPLY" -eq 1 ]; then
  BACKUP="worlds-bibs-before-$(date +%F-%H%M).sql.gz"
  echo "== 0. backing up sportsmen, medals, not_duplicates, events to $BACKUP"
  docker compose exec -T db pg_dump -U wsn \
    -t sportsmen -t medals -t not_duplicates -t events wsnotifier | gzip > "$BACKUP"
  [ -s "$BACKUP" ] || { echo "backup is empty; stopping" >&2; exit 1; }
fi

"${EXEC[@]}" env APPLY="$APPLY" EVENT="$EVENT" python - <<'PY'
import datetime as dt
import os
import re
import sys
import uuid

from sqlalchemy import delete, or_, select, text

from wsnotifier import athletes, dedupe, iwwfea
from wsnotifier.config import load_config
from wsnotifier.db import make_engine, make_session_factory
from wsnotifier.models import Medal, NotDuplicate, Sportsman

APPLY = os.environ["APPLY"] == "1"
EVENT = uuid.UUID(os.environ["EVENT"])
BIB = re.compile(r"^\(\d+\)$")
GROM = 690
REPORT_119_RIDER_VERDICTS = range(191, 209)


def stop(why: str) -> None:
    print(f"STOP: {why}. Nothing written.")
    sys.exit(1)


with make_session_factory(make_engine(load_config()))() as session:
    print("== 1. preflight")
    index = session.execute(
        text("SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_sportsmen_identity'")
    ).scalar()
    if not index or "birth_year" not in index:
        stop("identity index has no birth_year: deploy `namesakes` and run migrate first")
    sample = (
        '<tr><td>(56)</td><td>Chalaupka Luis</td><td>*AUT</td><td><img src="f.gif" '
        'alt="AUT" class="flag_aut"></td><td>U18 M</td><td>2010</td><td>Wake Surf</td></tr>'
    )
    entrant = iwwfea._entrant(sample)
    if entrant is None or entrant.name != "Chalaupka Luis" or entrant.bib != "56":
        stop(f"the deployed start-list reader is old: {entrant}")

    bibs = [
        r for r in session.scalars(select(Sportsman).order_by(Sportsman.id)) if BIB.match(r.name)
    ]
    if len(bibs) != 120:
        stop(f"{len(bibs)} bib rows, expected 120")
    strays = [r.id for r in bibs if r.first_seen_event_id != EVENT or r.last_seen_event_id != EVENT]
    if strays:
        stop(f"bib rows seen outside the Worlds: {strays}")
    if any(len(r.teams or []) != 1 for r in bibs):
        stop("a bib row has other than one team")
    ids = [r.id for r in bibs]
    medalled = session.scalars(select(Medal.id).where(Medal.sportsman_id.in_(ids))).all()
    if medalled:
        stop(f"bib rows hold medals: {medalled}")
    grom = session.get(Sportsman, GROM)
    if grom is None or (grom.name, grom.country) != ("Solovev Andrei", "IWF") or grom.birth_year not in (None, 2014):
        stop(f"#{GROM} is not the Solovev Andrei expected: {grom}")
    print(f"  ok: 120 bib rows (#{min(ids)}-#{max(ids)}), no medals, new reader and index")

    print(f"== 2. #{GROM} Solovev Andrei (IWF, Grom Boys medals) born 2014")
    grom.birth_year = 2014
    grom.updated_at = dt.datetime.now(dt.timezone.utc)
    session.flush()

    print("== 3. what the re-record will match each bib row to")
    matched = new = 0
    for row in sorted(bibs, key=lambda r: int(r.name.strip("()"))):
        name = row.teams[0]
        try:
            twin = athletes._find(session, name, row.country, row.birth_year)
        except athletes._Ambiguous:
            stop(f"{row.name} {name} ({row.country}, {row.birth_year}) is ambiguous")
        if twin is None or BIB.match(twin.name):
            new += 1
            print(f"  {row.name:>6} {name} ({row.country}, {row.birth_year}) -> new")
        else:
            matched += 1
            flag = "" if twin.country == row.country else f"  <-- CHECK: {twin.country}"
            print(
                f"  {row.name:>6} {name} ({row.country}, {row.birth_year}) -> "
                f"#{twin.id} {twin.name} ({twin.country}, {twin.birth_year}){flag}"
            )
    print(f"  {matched} to an existing rider, {new} new")

    print("== 4. dedupe verdicts the bib rows caused")
    keys = {dedupe.team_key(r.teams[0], r.country) for r in bibs}
    teams = session.scalars(
        select(NotDuplicate).where(
            NotDuplicate.kind == "location",
            or_(NotDuplicate.left_id.in_(keys), NotDuplicate.right_id.in_(keys)),
        )
    ).all()
    riders = session.scalars(
        select(NotDuplicate).where(NotDuplicate.id.in_(list(REPORT_119_RIDER_VERDICTS)))
    ).all()
    odd = [
        n.id for n in riders
        if n.kind != "sportsman"
        or n.created_at.astimezone(dt.timezone.utc).date() != dt.date(2026, 10, 18)
    ]
    if odd or len(riders) != 18:
        stop(f"verdicts 191-208 are not report #119's 18 rider verdicts: {odd or len(riders)}")
    named = [str(i) for i in ids]
    on_bibs = session.scalars(
        select(NotDuplicate).where(
            NotDuplicate.kind == "sportsman",
            or_(NotDuplicate.left_id.in_(named), NotDuplicate.right_id.in_(named)),
        )
    ).all()
    doomed = {n.id: n for n in (*teams, *riders, *on_bibs)}
    print(f"  {len(teams)} team verdicts naming a rider (expected 152)")
    print(f"  {len(riders)} rider verdicts of report #119 (to be asked again)")
    print(f"  {len(on_bibs)} verdicts naming a bib row")
    session.execute(delete(NotDuplicate).where(NotDuplicate.id.in_(list(doomed))))

    print(f"== 5. deleting {len(ids)} bib rows")
    session.execute(delete(Sportsman).where(Sportsman.id.in_(ids)))
    session.flush()

    if APPLY:
        session.commit()
        print("== committed")
    else:
        session.rollback()
        print("== dry run: rolled back, nothing written (--apply to write)")
PY

cat <<EOF
== next, by hand:
  ${EXEC[*]} wsnotifier record-results $EVENT --force --refresh-podiums
     expect: 120 rider(s) (~$((32 + 1)) new) and 57 medal(s), namesakes stored: Solovev Andrei 1985
  ${EXEC[*]} wsnotifier dedupe --riders --dry-run     # read the candidates file
  ${EXEC[*]} wsnotifier dedupe --riders
EOF
