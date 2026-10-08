# poecraftplanner

An attempt at making a PoE1 crafting planner/helper. Given a base item and
the modifiers you want on it, it enumerates the ways to get there and ranks
them by expected cost in chaos, with the real probabilities behind each step.

See [CRAFTING_PLANNER_DESIGN.md](CRAFTING_PLANNER_DESIGN.md) and
[ALGORITHM_PLAN.md](ALGORITHM_PLAN.md) for the design.

## Architecture

- `frontend/` — Next.js (App Router, TypeScript) UI. Every backend call goes
  through an explicit route handler under `src/app/api/` that proxies to the
  backend; there is no catch-all rewrite, so a new endpoint needs a new route
  file. The fossil search also runs here, in a Web Worker, because it is
  ~99% of what a plan would otherwise cost on the server.
- `backend/` — FastAPI service that loads RePoE data into memory once at
  startup and does the crafting cost calculations.
- `backend/app/archetypes/` — one module per crafting technique (chaos spam,
  essences, fossils, Harvest, eldritch block-and-exalt, exalt fill, annul
  cleanup, veiled orbs). `planner.py` enumerates foundation/finishing pairs
  across them and ranks the lot on total cost.
- `scripts/` — data fetchers and build steps, plus `plan_corpus.py` (below).

## Local development

```
# 1. Pull RePoE + currency data (repo root, once per league/patch)
python scripts/fetch_repoe_data.py
python scripts/fetch_currency.py

# 2. Backend (from backend/)
python -m venv .venv
.venv/Scripts/activate            # .venv/bin/activate on macOS/Linux
pip install -r requirements.txt
python -m uvicorn app.main:app --port 8000

# 3. Frontend (from frontend/, separate terminal)
npm install
npm run dev
```

Frontend runs at http://localhost:3000, backend at http://localhost:8000
(health check: http://localhost:8000/health). The frontend reads the backend
URL from `frontend/.env.local` (`BACKEND_URL`).

Two data files are deliberately NOT setup steps:

- `data/mod_pools.json` — the backend rebuilds it on startup whenever it is
  missing or was built from a different RePoE version or payload format.
  Forgetting costs one slow startup, not a stale dataset.
- `data/delve_mod_bases.json` — committed, because RePoE genuinely does not
  record which bases drop-only Delve modifiers appear on (they carry zero
  spawn weight everywhere). `scripts/build_delve_bases.py` regenerates it and
  explains the sourcing; you only need it when that list changes.

### Do not run the backend with `--reload`

`uvicorn --reload` spawns its real worker as a child process via
multiprocessing, with the listening socket handle duplicated into it. Killing
the PID that `netstat` reports leaves that child orphaned and *still serving*,
so edits appear not to take effect — we once found eight orphaned backends,
one of them three days old. It has also served a half-written module mid-save.
Restart the whole process chain by hand instead.

## Regression testing

There is no unit test suite. What there is instead is a golden corpus:

```
python scripts/plan_corpus.py --league <league> > before.json
# ...make a change...
python scripts/plan_corpus.py --league <league> > after.json
diff before.json after.json
```

It plans ~14 realistic requests (two-sided, OR-slots, single-side, influence,
delve, bench crafts, armour and non-armour classes) and dumps every pipeline,
step, cost and cost-line in canonical form. A change that is not supposed to
alter existing plans should produce an **empty diff**. Pin `--league` so a
currency refresh (24h TTL) cannot masquerade as a regression.

Probability models are cross-checked against Monte Carlo simulations rather
than trusted — see the validation scripts referenced in the archetype
docstrings. Several real bugs were only ever caught that way.
