# Coach Woogles

A local study dashboard: countdown to WSC 2027, daily quotas, Aerolith blank-bingo
scores, cardbox status, and position practice drawn from Jesse's own BestBot
mistakes. A prototype for an eventual Woogles feature.

```
python3 coach/positions.py   # build positions.json from data/woogles-snapshot.json
python3 coach/serve.py       # http://localhost:8765
```

- `positions.py` - Jesse's mistake turns, ranked by win% lost, each linked to
  `woogles.io/anno/<game>?turn=N` (the position before turn N).
- `serve.py` - serves this folder, records answers to `data/coach-log.jsonl`,
  and serves the Woogles dog from the sibling `~/projects/liwords` clone
  (Woogles' artwork - never committed here).
- `index.html` - reads only generated JSON, so the front end never knows where
  the data came from.

Boundaries: `coach/` may import from `scripts/`, never the reverse. Generated
data (`positions.json`) and the answer log stay out of git.

Position grading uses BestBot's candidate plays, which come from sims without
inference; treat them as provisional until Jesse's own re-sims replace them.

Mock data still in `index.html`: quota progress, cardbox counts, and the
Aerolith series (a Jan-Feb 2026 excerpt of the "2026 Aerolith" sheet).
