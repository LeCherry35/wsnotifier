You match one run's findings against stored events.
Input on stdin: `lanes` [{key, trust, status, findings | reason}], `known` (stored
events, each with `id`), `window`.
<!-- shared:event_merge -->
- `groups`: every candidate (lane key, index) in exactly one group; a group is one
  competition: equivalent name, same country and city, same or shifted dates.
- `match`: the stored `id` of the group's competition, or null. A moved date or a
  renamed edition is still a match.
- `changed`: fields whose value materially differs from the stored event. Not
  spelling, case, order or rewording; not a parent body for `organizer`; not a field
  the lanes left null.
- `clears`: fields a lane read and the source no longer carries. Rare.
- `level`: only where lanes disagree; the lower one.
- `comment`: one paragraph for the operator: moved dates, doubts, thin sources.
<!-- /shared -->
