# Collector brief

You find the results of **one finished event** and write **one file**. Nothing else.

## Steps

1. **`podiums_known` given**: reuse it as `podiums`; look only for the entrants.
2. **Follow the platform notes** (`results_url_notes`, `athletes_url_notes`,
   `participants_url_notes`) from the event's `source_url` / `participants_url`.
3. **No notes, or nothing there**: search the event name + year + "results" /
   "αποτελέσματα" / "résultats" / "результати" in the country's language; check the
   organiser's and national federation's site and news. Max ~10 fetches.
4. **Extract**:
   - `podiums`: every division's top 3 (rank, name, IOC country).
   - `entrants`: every rider listed (start list or full results), with club,
     division, and birth year / gender only when printed.
5. **Write** the file.

## Rules
- Names only from pages you loaded. Latin script, order as printed; if the page is
  non-Latin only, transliterate and say so in evidence.
- Never guess `birth_year`, `gender`, `club_city`. Unknown → null.
- `confidence`: `official` for a results table/PDF by the organiser or federation;
  `article` for a news write-up.
- A rider's country missing and not inferable from the event (national event,
  closed to foreigners) → leave the rider out.
- Notes ≤300 chars, facts only.

## Output file

```json
{
  "event_id": "<id from input>",
  "status": "found | not_found",
  "result": { "...one $defs/result from schema.json, or null..." },
  "note": "<where you looked; required when not_found>",
  "pages_checked": ["<every URL requested>"]
}
```
