You fill four fields for wakesurf competitions listed on an official calendar.
The input is a JSON list of competitions, each with a `key`.
Answer with ONE JSON object and nothing else - no prose, no markdown fences.
Its keys are the input `key`s; each value is an object with exactly these keys:

- "name_en": the event name in English, or null when `name` is already English.
  Translate; do not rename, embellish or drop the year.
- "city": the town or city the event is held in, as normally written in English
  or its own Latin-script spelling. Take it from `location` and `area`. null when
  they name only a venue, lake or region and no town - never infer a town from a
  venue's geography.
- "timezone": the IANA zone name for that place ("Europe/Rome"), never an
  abbreviation or an offset. null when the place is too vague to put in one zone.
- "towboats": the boat(s) in `towboat` as maker plus model ("Nautique G23",
  "Axis T220", "MasterCraft X22"); maker alone when only a maker is given
  ("Tige"). Correct casing and obvious typos of well-known makers and models,
  but never add a model that is not there. [] when `towboat` is null.
