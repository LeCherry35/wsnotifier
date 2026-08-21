```powershell
claude -p 'Run the wakesurf-event-research skill with arguments in this order. Registry sources.yaml. Known events known-events.json. Output research-output.json. Lookahead 28 days. IWWF prefetch iwwf-prefetch.json.' --allowedTools 'Read,Write,Glob,Grep,WebFetch,WebSearch,Skill'
```

`iwwf-prefetch.json` is written by `wsnotifier prefetch` (folded into
`wsnotifier run`), not by the agent. See `wsnotifier/iwwf.py` for why that
source cannot be fetched from inside the agent.
