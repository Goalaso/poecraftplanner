from __future__ import annotations

import dataclasses
import gzip
import hashlib
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app import influence
from app.base_catalog import list_available_mods, list_base_groups
from app.currency import (
    DIVINE_ORB_ID,
    build_currency_names,
    league_rates,
    list_leagues,
    load_rates,
    price_repoe_id,
)
from app.item_parser import parse_item_text
from app.mod_pools import load_payload
from app.mod_resolver import TargetModResolution, resolve_crafted_target_mod, resolve_target_mod
from app.fossil_client_data import build_client_data, job_json
from app.fossil_jobs import FossilSearchBroker
from app.fossils import FossilComboResult
from app.planner import Pipeline, plan as run_planner, slot_validation_errors
from app.repoe_data import RepoeData, RepoeIndex, build_index, load
from app.unveil import effective_offers, p_offered, veiled_pool

state: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    data = load()
    state["repoe"] = data
    state["index"] = build_index(data)
    # Influence needs two hand-written tables (item class -> slot tag, and
    # affix name -> influence) that RePoE cannot supply, so they can go
    # stale on a data update with no other symptom than wrong pools. This
    # cross-checks them against the data and raises here rather than
    # letting a stale table surface as a confidently wrong plan -- it has
    # already caught one incorrect assumption during development.
    influence.validate(state["index"])
    state["currency_rates"] = load_rates()
    state["currency_names"] = build_currency_names(data)
    # Built once here rather than per request: it is ~3s of work whose
    # answer only changes when data/repoe does. `load_payload` reuses the
    # precomputed file unless its RePoE version has gone stale.
    raw, rebuilt = load_payload(data, state["index"])
    state["mod_pools"] = raw
    # Compressed ONCE at startup, not per request. The payload is ~2MB of
    # highly repetitive JSON that gzips to ~4% of that, and it is
    # byte-identical for every visitor until RePoE changes, so
    # re-compressing it per request would be pure waste.
    state["mod_pools_gz"] = gzip.compress(raw, 9)
    state["mod_pools_etag"] = '"' + hashlib.sha256(raw).hexdigest()[:32] + '"'
    if rebuilt:
        print(f"[mod_pools] rebuilt for RePoE {data.version} ({len(raw)/1024/1024:.2f} MB)")
    # Best-effort — a live poe.ninja call should never be able to block
    # startup or crash the app if the network's unavailable. Falls back to
    # whatever `load_rates()` already loaded above (the on-disk snapshot).
    try:
        state["default_league"] = list_leagues()[0]
    except Exception:
        state["default_league"] = None
    yield
    state.clear()


app = FastAPI(title="Crafting Planner API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health() -> dict:
    repoe = state["repoe"]
    index = state["index"]
    return {
        "status": "ok",
        "repoe_version": repoe.version,
        "mod_count": len(repoe.mods),
        "normal_mod_count": len(index.normal_mods),
        "essence_count": len(repoe.essences),
        "fossil_count": len(repoe.fossils),
        "bench_option_count": len(repoe.bench_options),
        "base_item_count": len(repoe.base_items),
    }


class TargetMod(BaseModel):
    text: str
    min_tier: int | None = None
    bench_crafted: bool = False
    """True if this mod is only obtainable via the crafting bench (e.g.
    parsed from a pasted item's "Master Crafted" affix) — routes to
    resolve_crafted_target_mod instead of the normal reroll/essence/
    exclusive-domain search, which would otherwise misresolve it (see
    that function's docstring)."""
    slot: int | None = None
    """Which target SLOT this mod belongs to. Mods sharing a slot id are
    ALTERNATIVES — any one of them satisfies that requirement, and the slot
    still occupies just one of the item's 3-per-side mod slots. `None`
    means "its own slot", which is what every request looked like before
    slots existed, so omitting it keeps the old behaviour exactly.

    Kept flat (an id per mod) rather than nesting mods inside slot objects
    so `resolved_mods` stays positionally aligned with `target_mods`, which
    the frontend and the two-phase fossil replay both rely on."""


class PlanRequest(BaseModel):
    base_item: str
    item_level: int = Field(ge=1, le=100)
    influences: list[str] = []
    target_mods: list[TargetMod]
    league: str | None = None
    """Which league's currency rates to price this plan against — see
    `get_rates_for_league`. `None` uses the server's default (startup)
    snapshot, same as before this field existed."""
    include_fossils: bool = False
    """Whether to search fossil combinations for this plan. Off by
    default because it dominates request time by a wide margin —
    measured at ~22.5s with it vs ~0.09s without on a real request (see
    `planner.plan`'s own docstring). Every other archetype combined is
    effectively instant, so this is the one knob that decides whether a
    plan feels immediate or takes half a minute."""
    defer_fossil_search: bool = False
    """With `include_fossils`, run phase 1 of the two-phase flow: return
    the fossil SEARCH JOBS (plus the data needed to run them) instead of
    computing them here, so a client can do that work in a Web Worker and
    post the answers back to `/api/plan/fossil-results`. Ignored when
    `include_fossils` is false. See app/fossil_jobs.py."""


class PlanStep(BaseModel):
    description: str
    probability: float | None = None
    cost_chaos: float | None = None
    cost_display: str | None = None
    """Pre-formatted native price ("4x Exalted Orb") to show instead of a
    chaos/divine figure — see the dataclass field of the same name."""
    unpriced: list[str] = []
    precondition: bool = False
    is_fracture: bool = False
    cost_lines: list[dict] = []
    """Per-currency breakdown of this step's price — see the dataclass
    field of the same name."""
    is_influence_acquisition: bool = False
    #: This step puts a VEILED modifier on the item and unveils it.
    #: The frontend needs it to show that modifier as unveiled rather
    #: than rolled -- a veiled modifier has zero spawn weight, so any
    #: weight-based display would read it as impossible.
    is_veiled: bool = False
    fractured_mod_text: str | None = None


class ArchetypeResultModel(BaseModel):
    name: str
    applicable: bool
    reason: str | None = None
    steps: list[PlanStep]
    total_cost_chaos: float
    notes: list[str] = []


class PlannedMethod(BaseModel):
    name: str
    foundation: ArchetypeResultModel
    finishing: ArchetypeResultModel | None
    steps: list[PlanStep]
    total_cost_chaos: float
    notes: list[str] = []
    foundation_side: str | None = None
    """"prefix"/"suffix" the foundation phase targeted, `None` for a joint
    technique that settles both sides at once — see Pipeline.foundation_side."""
    finishing_side: str | None = None
    """"prefix"/"suffix" the finishing phase targeted, `None` when there's
    no finishing phase — see Pipeline.finishing_side."""
    influence: str | None = None
    """Which influence this method crafts the item as, as the player-facing
    name ("Redeemer", not the data's internal `eyrie`) so a UI can print it
    directly. `None` for a plain item. Two methods in one ranking can
    differ here: an ambiguous influence target is planned once per
    candidate influence and the results ranked together."""
    foundation_steps: list[PlanStep]
    """Same steps as `foundation.steps` — duplicated here (rather than
    making the frontend reach into `foundation.steps`) so a step-by-step
    UI can walk foundation/finishing/crafted steps as three separate,
    unambiguous ranges without re-deriving them from the flattened,
    fracture-resorted `steps` field below (which can reorder a step
    across the foundation/finishing seam — see `_pipeline_model`)."""
    finishing_steps: list[PlanStep] | None = None
    """Same steps as `finishing.steps`, or `None` when there's no
    finishing phase — see `foundation_steps`."""
    crafted_steps: list[PlanStep]
    """The deterministic bench-craft-only steps, always last — see
    `foundation_steps`."""


class TierEntryModel(BaseModel):
    mod_id: str
    name: str
    text: str
    required_level: int
    tier: int | None
    reachable: bool
    source: str
    is_essence_only: bool
    essence_names: list[str]
    weight: int | None


class ModResolutionModel(BaseModel):
    raw_text: str
    base_item: str
    type_family: str | None = None
    generation_type: str | None = None
    groups: list[str] | None = None
    tier_ladder: list[TierEntryModel] | None = None
    essence_tiers: list[TierEntryModel] | None = None
    exclusive_tiers: dict[str, list[TierEntryModel]] = {}
    requested_tier: int | None = None
    resolved: TierEntryModel | None = None
    reachable: bool = False
    error: str | None = None
    slot_id: int | None = None
    """Echoes the request's `TargetMod.slot`, so a client can group these
    back into slots for display without re-deriving the grouping."""


class PlanResponse(BaseModel):
    resolved_mods: list[ModResolutionModel]
    methods: list[PlannedMethod]
    divine_rate: float
    """Chaos-equivalent price of 1 Divine Orb, at whichever league's rates
    priced this plan — lets the frontend show a chaos/divine-both display
    without a second round-trip."""
    fossil_jobs: list[dict] | None = None
    """Phase 1 of the two-phase fossil flow only (see
    `PlanRequest.defer_fossil_search`): fully-specified searches for the
    client to run. `methods` in that response has no fossil pipelines in
    it yet — post these back to `/api/plan/fossil-results` to get the
    merged ranking."""
    fossil_client_data: dict | None = None
    """The fossil/resonator data those jobs need, pre-computed so the
    client needs no RePoE mod database (see app/fossil_client_data.py)."""
    fossil_jobs_consumed: int | None = None
    """Phase 2 only: how many client-supplied results were actually used.
    Paired with `fossil_fallback_computes` this makes a silent failure
    visible — without it, results that never got consumed just look like
    a plan with no fossil pipeline in it."""
    fossil_fallback_computes: int | None = None
    """Phase 2 only: how many searches the server had to run itself
    anyway (a job the client never reported, or whose `input_hash` didn't
    match). Non-zero means the client-side path silently didn't do its
    job — the request still returns correct results, just slowly."""


class FossilJobResultModel(BaseModel):
    job_id: int
    input_hash: str
    """Echoed back from the job so the server can detect a shifted
    enumeration rather than pairing a result with the wrong job."""
    result: dict | None
    """`None` means "searched, found no viable combination" — a real
    answer, deliberately distinct from the job being absent, which means
    the client never reported on it (see fossil_jobs.py)."""


class FossilResultsRequest(BaseModel):
    request: PlanRequest
    """The ORIGINAL plan request, replayed verbatim so the server walks
    the exact same job enumeration it did in phase 1."""
    results: list[FossilJobResultModel]


def _plan_step_model(s) -> PlanStep:
    return PlanStep(
        description=s.description,
        probability=s.probability,
        cost_chaos=s.cost_chaos,
        cost_display=s.cost_display,
        unpriced=s.unpriced,
        precondition=s.precondition,
        is_fracture=s.is_fracture,
        cost_lines=s.cost_lines,
        is_influence_acquisition=s.is_influence_acquisition,
        is_veiled=s.is_veiled,
        fractured_mod_text=s.fractured_mod_text,
    )


def _archetype_result_model(result) -> ArchetypeResultModel:
    return ArchetypeResultModel(
        name=result.name,
        applicable=result.applicable,
        reason=result.reason,
        steps=[_plan_step_model(s) for s in result.steps],
        total_cost_chaos=result.total_cost_chaos,
        notes=result.notes,
    )


_ARCHETYPE_LABELS = {
    "chaos_spam": "Chaos Orb spam",
    "essence_spam": "Essence spam",
    "eldritch_block_exalt": "Eldritch block & exalt",
    "fossil_combo": "Fossil crafting",
    "harvest": "Harvest reforge",
    "annul_cleanup": "Essence spam + Annulment cleanup",
    "chaos_annul_finish": "Chaos Orb spam 2 + Annulment cleanup",
    "harvest_annul_finish": "Harvest reforge 2 + Annulment cleanup",
    "chaos_any_two": "Chaos Orb spam any 2 of 3",
    "harvest_any_two": "Harvest reforge any 2 of 3",
    "veiled_exalt": "Veiled Exalted Orb",
    "veiled_chaos": "Veiled Chaos Orb",
}


def _method_name(pipeline: Pipeline) -> str:
    # Fracturing is a shared, optional precondition any foundation OR
    # finishing technique can take (see planner.py) — surfaced here as its
    # own visible step in the name, on whichever side actually used it,
    # rather than hidden inside whichever archetype happened to use it.
    # Deliberately checks `is_fracture`, NOT the more general
    # `precondition` flag — `harvest.run_finishing`'s bench-lock step also
    # sets `precondition=True` for an unrelated ordering reason, and once
    # `annul_cleanup`'s combined foundation result started folding
    # harvest's steps in, checking `precondition` here mislabeled plenty
    # of genuinely fracture-free pipelines as "Fractured base + ..." (a
    # real bug, caught via a live planner result that named a fracture
    # nowhere in its own steps).
    def fracture_label(steps: list) -> str | None:
        step = next((s for s in steps if s.is_fracture), None)
        if step is None:
            return None
        if step.fractured_generation_type == "prefix":
            return "Fractured prefix"
        if step.fractured_generation_type == "suffix":
            return "Fractured suffix"
        return "Fractured base"  # fallback, shouldn't happen in practice

    foundation_label = _ARCHETYPE_LABELS.get(pipeline.foundation.name, pipeline.foundation.name)
    foundation_fracture = fracture_label(pipeline.foundation.steps)
    if foundation_fracture:
        foundation_label = f"{foundation_fracture} + {foundation_label}"
    if pipeline.finishing is None:
        return foundation_label
    finishing_fracture = fracture_label(pipeline.finishing.steps)
    # "fracture_lock" (base.try_fracture_lock, via planner.py) isn't a real
    # technique with its own steps beyond the fracture itself — permanently
    # fracturing other_side's one required mod IS the entire finishing
    # phase, so `finishing_fracture` alone already says everything;
    # appending "+ fracture_lock" would be redundant technique-name noise.
    if pipeline.finishing.name == "fracture_lock" and finishing_fracture:
        finishing_label = finishing_fracture
    else:
        finishing_label = _ARCHETYPE_LABELS.get(pipeline.finishing.name, pipeline.finishing.name)
        if finishing_fracture:
            finishing_label = f"{finishing_fracture} + {finishing_label}"
    return f"{foundation_label} → {finishing_label}"


def _pipeline_model(pipeline: Pipeline) -> PlannedMethod:
    # Foundation always executes first (it's the full-item reroll that
    # establishes the state finishing then works from), then finishing,
    # then any bench-craft-only mods last (safe regardless of which side
    # they're on — see planner.py's module docstring).
    steps = (
        list(pipeline.foundation.steps)
        + (list(pipeline.finishing.steps) if pipeline.finishing else [])
        + list(pipeline.crafted_steps)
    )
    # EXCEPT a fracture: acquiring a base with a mod already fractured is
    # a precondition on the item's STARTING state, not a step that
    # happens partway through — you can't fracture a base after you've
    # already begun crafting on it. Concatenation alone can put it in
    # the middle (e.g. the finishing phase is the one that fractures,
    # landing its step after all of foundation's) — a real bug, caught
    # via a live planner result that showed the fracture-acquisition
    # step sandwiched between essence/harvest steps that would have
    # already needed to run on the fractured base. A stable sort on
    # `is_fracture` alone (NOT the more general `precondition`, which
    # also covers e.g. harvest's bench-lock step — that one genuinely
    # belongs mid-sequence, only after the mods it's locking already
    # exist) hoists it to the front while leaving everything else's
    # relative order untouched.
    # `is_influence_acquisition` hoists for the same reason and is never
    # ordered against `is_fracture` (an influenced item cannot be
    # fractured, so no pipeline carries both).
    steps = sorted(
        steps, key=lambda s: 0 if (s.is_fracture or s.is_influence_acquisition) else 1
    )
    notes = list(pipeline.foundation.notes) + (
        list(pipeline.finishing.notes) if pipeline.finishing else []
    )
    return PlannedMethod(
        name=_method_name(pipeline),
        foundation=_archetype_result_model(pipeline.foundation),
        finishing=_archetype_result_model(pipeline.finishing) if pipeline.finishing else None,
        steps=[_plan_step_model(s) for s in steps],
        total_cost_chaos=pipeline.total_cost_chaos,
        notes=notes,
        foundation_side=pipeline.foundation_side,
        finishing_side=pipeline.finishing_side,
        # Translated at the API boundary, once: the data's internal names
        # (`eyrie`, `basilisk`, `adjudicator`) are not what players call
        # these, and a frontend that has to keep its own copy of that
        # mapping is a frontend that will eventually disagree with it.
        influence=(
            influence.DISPLAY_BY_INTERNAL[pipeline.influence]
            if pipeline.influence
            else None
        ),
        # NOT derived from the flattened, fracture-resorted `steps` above —
        # that sort can hoist a step across the foundation/finishing seam,
        # which would silently corrupt a naive length-based slice. These
        # three are built directly from the pipeline's own separate step
        # lists instead, each already in its own correct order.
        foundation_steps=[_plan_step_model(s) for s in pipeline.foundation.steps],
        finishing_steps=(
            [_plan_step_model(s) for s in pipeline.finishing.steps]
            if pipeline.finishing
            else None
        ),
        crafted_steps=[_plan_step_model(s) for s in pipeline.crafted_steps],
    )


class LeaguesResponse(BaseModel):
    leagues: list[str]
    default: str | None


@app.get("/api/leagues", response_model=LeaguesResponse)
def leagues() -> LeaguesResponse:
    """Every league poe.ninja currently tracks, for the league-picker
    dropdown — a live call should never be able to 500 this endpoint or
    the app as a whole (see lifespan's own try/except around the same
    call), so on failure this just degrades to whatever default the app
    already resolved at startup (possibly None if that failed too)."""
    try:
        available = list_leagues()
    except Exception:
        available = [state["default_league"]] if state.get("default_league") else []
    return LeaguesResponse(leagues=available, default=state.get("default_league"))


def get_rates_for_league(league: str) -> dict[str, float]:
    """Chaos-equivalent rates for `league`. All of the caching lives in
    `app.currency.league_rates` (a day-old snapshot is reused as-is, so
    poe.ninja sees at most one pull per league per day however many
    people are using the site); this only adds the last-resort fallback
    to the server's startup rates, so a bad league name or a first-ever
    fetch with no network can't fail an otherwise fine `/api/plan`."""
    try:
        return league_rates(league)
    except Exception:
        return state["currency_rates"]


def _resolve_and_plan(request: PlanRequest, fossil_broker=None):
    """Shared by both phases of the fossil flow. Phase 2 MUST walk the
    exact same job enumeration phase 1 did, so both go through this one
    path rather than duplicating the resolve/plan sequence."""
    index: RepoeIndex = state["index"]
    base = index.base_items_by_name.get(request.base_item)
    rates = get_rates_for_league(request.league) if request.league else state["currency_rates"]

    # An influence the caller declared ("Hunter Item" off a paste, or the
    # picker's chips) decides which of two identical-reading modifiers is
    # meant: "+(1.1-1.5)% to Spell Critical Strike Chance" exists as both
    # Shaper and Hunter, and without this a Hunter item resolved to "of
    # Shaping" -- a modifier it cannot carry.
    prefer = next(
        (
            influence.INTERNAL_BY_DISPLAY[name]
            for name in request.influences
            if name in influence.INTERNAL_BY_DISPLAY
        ),
        None,
    )
    raw_resolutions: list[TargetModResolution] = [
        resolve_crafted_target_mod(index, request.base_item, base.item_class, tm.text)
        if tm.bench_crafted and base is not None
        else resolve_target_mod(
            index, request.base_item, request.item_level, tm.text, tm.min_tier,
            prefer_influence=prefer,
        )
        for tm in request.target_mods
    ]
    slot_ids = [tm.slot for tm in request.target_mods]
    resolutions = [
        ModResolutionModel(**dataclasses.asdict(r), slot_id=sid)
        for r, sid in zip(raw_resolutions, slot_ids)
    ]

    # Slot groupings this planner refuses to model (mixing bench-crafted
    # with random alternatives, mixing sides, two slots that can be
    # satisfied by the same mod, two slots from one mutually-exclusive
    # group). Surfaced on the resolutions themselves so the existing
    # red-error path in the UI shows them, rather than as a bare 4xx that
    # loses which slot was at fault — and planning is skipped entirely,
    # because every one of these produces a silently wrong number rather
    # than an obviously broken one.
    # base/ilvl let the veiled refusals check the actual pool for this
    # base, instead of only catching the shape errors.
    slot_errors = slot_validation_errors(
        raw_resolutions, slot_ids, index,
        # request.base_item, not base.name: `base` may be None here (an
        # unknown base is reported further down), and this is the exact
        # string veiled_pool keys on anyway.
        base_item=request.base_item, item_level=request.item_level,
    )
    if slot_errors:
        joined = " ".join(slot_errors)
        for r, sid in zip(resolutions, slot_ids):
            if sid is not None:
                r.error = joined if r.error is None else f"{r.error} {joined}"
        return index, base, rates, resolutions, []

    pipelines = []
    if base is not None:
        keep = [
            (r, sid) for r, sid in zip(raw_resolutions, slot_ids)
            if r.resolved is not None and r.generation_type
        ]
        pipelines = run_planner(
            index,
            base.tags,
            base.item_class,
            request.item_level,
            [r for r, _ in keep],
            rates,
            state["currency_names"],
            base.excluded_mod_tags,
            include_fossils=request.include_fossils,
            fossil_broker=fossil_broker,
            slot_ids=[sid for _, sid in keep],
            # Stops being dead plumbing here. Only a tie-breaker: the
            # influence is settled by the targets, and this narrows the
            # answer when they leave more than one open (nine of the
            # influence modifiers on a pair of boots read identically
            # under two influences). See `planner.plan` for why a
            # declaration that contradicts the targets loses to them.
            declared_influences=request.influences,
        )

    return index, base, rates, resolutions, pipelines


@app.post("/api/plan", response_model=PlanResponse)
def plan(request: PlanRequest) -> PlanResponse:
    """Resolves each target mod (ALGORITHM_PLAN.md §2), then builds ranked
    two-phase (foundation + finishing) pipelines (§5, §7) — see
    app/planner.py's module docstring for the current archetype set and
    combination rules.

    With `include_fossils` AND `defer_fossil_search`, this is phase 1 of
    the client-side fossil flow: the returned `methods` contain no fossil
    pipelines, and `fossil_jobs`/`fossil_client_data` carry everything a
    client needs to compute them itself.
    """
    defer = request.include_fossils and request.defer_fossil_search
    broker = FossilSearchBroker(mode="collect") if defer else None

    index, base, rates, resolutions, pipelines = _resolve_and_plan(request, broker)
    methods = [_pipeline_model(p) for p in pipelines[:3]]
    divine_rate = price_repoe_id(rates, state["currency_names"], DIVINE_ORB_ID) or 1.0

    fossil_jobs = None
    fossil_client_data = None
    if defer and base is not None:
        fossil_jobs = [job_json(index, j) for j in broker.jobs]
        fossil_client_data = build_client_data(
            index, base.tags, rates, state["currency_names"]
        )

    return PlanResponse(
        resolved_mods=resolutions,
        methods=methods,
        divine_rate=divine_rate,
        fossil_jobs=fossil_jobs,
        fossil_client_data=fossil_client_data,
    )


@app.post("/api/plan/fossil-results", response_model=PlanResponse)
def plan_with_fossil_results(payload: FossilResultsRequest) -> PlanResponse:
    """Phase 2 of the client-side fossil flow: take the searches the
    client ran and reassemble the full ranked plan.

    All pipeline reasoning still happens here — which side is the
    foundation, whether to fracture, how the other side is finished — by
    re-running `plan()` with the client's answers slotted in where the
    fossil search would have been. The client only ever answered "given
    exactly this pool and these targets, which fossil combo is cheapest".
    """
    results: dict[int, FossilComboResult | None] = {}
    hashes: dict[int, str] = {}
    for r in payload.results:
        hashes[r.job_id] = r.input_hash
        results[r.job_id] = None if r.result is None else FossilComboResult(**r.result)

    # Force the fossil flags rather than trusting the replayed request:
    # posting fossil results only makes sense with fossils enabled, and a
    # client that echoes back its ORIGINAL request (the natural thing to
    # do, since phase 2 must replay it verbatim to reproduce the same job
    # enumeration) may well have had `include_fossils` set only on the
    # phase-1 call. Without this the server would silently skip fossils,
    # consume nothing, and quietly return a plan with no fossil pipeline
    # in it -- looking like the client's results were wrong.
    request = payload.request.model_copy(
        update={"include_fossils": True, "defer_fossil_search": False}
    )

    broker = FossilSearchBroker(mode="consume", results=results, result_hashes=hashes)
    _index, _base, rates, resolutions, pipelines = _resolve_and_plan(request, broker)

    methods = [_pipeline_model(p) for p in pipelines[:3]]
    divine_rate = price_repoe_id(rates, state["currency_names"], DIVINE_ORB_ID) or 1.0
    return PlanResponse(
        resolved_mods=resolutions,
        methods=methods,
        divine_rate=divine_rate,
        fossil_jobs_consumed=len(broker.jobs) - broker.fallback_computes,
        fossil_fallback_computes=broker.fallback_computes,
    )


class ParsedAffixModel(BaseModel):
    kind: str
    name: str
    tier: int | None
    category: str
    bench_crafted: bool
    fractured: bool
    text: str
    resolution: ModResolutionModel | None = None
    name_matches: bool | None = None


class ParseItemRequest(BaseModel):
    raw_text: str


class ParseItemResponse(BaseModel):
    base_item: str | None
    item_level: int | None
    influences: list[str]
    base_item_known: bool
    affixes: list[ParsedAffixModel]
    implicits: list[str]
    warnings: list[str]


@app.post("/api/parse-item", response_model=ParseItemResponse)
def parse_item(request: ParseItemRequest) -> ParseItemResponse:
    """Paste an item tooltip (Advanced Item Description format, i.e. with
    `{ Prefix Modifier "X" (Tier: N) ... }` tags) and cross-check each
    affix's claimed name/tier against what ALGORITHM_PLAN.md §2's resolver
    independently computes from the base item + ilvl.
    """
    index: RepoeIndex = state["index"]
    parsed = parse_item_text(request.raw_text)

    warnings = list(parsed.warnings)
    base_item_known = parsed.base_item in index.base_items_by_name
    if parsed.base_item is not None and not base_item_known:
        warnings.append(f"Unknown base item: {parsed.base_item!r}")

    # The item's own footer decides which of two identical-reading
    # influence modifiers is meant, so the paste resolves against it the
    # same way a plan request does. "Searing Exarch"/"Eater of Worlds"
    # lines are ignored here: they are eldritch implicits, not one of the
    # six influences a modifier can belong to.
    prefer = next(
        (
            influence.INTERNAL_BY_DISPLAY[name]
            for name in parsed.influences
            if name in influence.INTERNAL_BY_DISPLAY
        ),
        None,
    )

    affix_models: list[ParsedAffixModel] = []
    for affix in parsed.affixes:
        resolution_model: ModResolutionModel | None = None
        name_matches: bool | None = None

        if affix.bench_crafted:
            # Bench-craftable ("domain: crafted") mods aren't in the
            # normal roll pool, so they need the crafted-only resolver --
            # they used to be left unresolved entirely, which looked
            # harmless but wasn't: without a resolution the frontend fell
            # back to the RAW pasted text, rolled value and all ("Minions
            # deal 20(10-20)% increased Damage"). That text exists nowhere
            # in the mod pool, so the first pool decode after the paste
            # pruned the target as "not available on this base" and the
            # crafted modifier silently vanished. Parsing a second time
            # appeared to fix it only because the base and item level were
            # already set, so no decode happened and nothing pruned.
            if base_item_known and parsed.base_item is not None:
                resolution = resolve_crafted_target_mod(
                    index,
                    parsed.base_item,
                    index.base_items_by_name[parsed.base_item].item_class,
                    affix.text,
                )
                resolution_model = ModResolutionModel(**dataclasses.asdict(resolution))
                if resolution.resolved is not None:
                    name_matches = resolution.resolved.name == affix.name
        elif base_item_known and parsed.item_level is not None:
            resolution = resolve_target_mod(
                index, parsed.base_item, parsed.item_level, affix.text, affix.tier,
                prefer_influence=prefer,
            )
            resolution_model = ModResolutionModel(**dataclasses.asdict(resolution))
            if resolution.resolved is not None:
                name_matches = resolution.resolved.name == affix.name

        affix_models.append(
            ParsedAffixModel(
                kind=affix.kind,
                name=affix.name,
                tier=affix.tier,
                category=affix.category,
                bench_crafted=affix.bench_crafted,
                fractured=affix.fractured,
                text=affix.text,
                resolution=resolution_model,
                name_matches=name_matches,
            )
        )

    return ParseItemResponse(
        base_item=parsed.base_item,
        item_level=parsed.item_level,
        influences=parsed.influences,
        base_item_known=base_item_known,
        affixes=affix_models,
        implicits=parsed.implicits,
        warnings=warnings,
    )


@app.get("/api/base-items", response_model=dict[str, dict[str, list[str]]])
def base_items() -> dict[str, dict[str, list[str]]]:
    """Base-item browser for the Craft-of-Exile-style picker:
    group -> archetype label -> base item names. See
    app/base_catalog.py's module docstring for how groups/archetypes are
    derived (not hardcoded per item — computed from real spawn-weight
    data)."""
    index: RepoeIndex = state["index"]
    return list_base_groups(index)


class AvailableModsRequest(BaseModel):
    base_item: str
    item_level: int = Field(ge=1, le=100)


class TierModel(BaseModel):
    tier: int
    text: str
    required_level: int
    weight: int
    reachable: bool


class EssenceTierModel(BaseModel):
    text: str
    required_level: int
    reachable: bool
    essence_names: list[str]


class CraftedTierModel(BaseModel):
    text: str
    required_level: int
    reachable: bool


class ModFamilyModel(BaseModel):
    family: str
    tags: list[str]
    tiers: list[TierModel]
    essence_tiers: list[EssenceTierModel]
    crafted_tiers: list[CraftedTierModel]
    weight: int
    side_pct: float
    weight_pct: float


class SideTotalsModel(BaseModel):
    tier_count: int
    weight: int


class AvailableModsResponse(BaseModel):
    prefixes: list[ModFamilyModel]
    suffixes: list[ModFamilyModel]
    prefix_totals: SideTotalsModel
    suffix_totals: SideTotalsModel


@app.get("/api/mod-pools")
def mod_pools(request: Request) -> Response:
    """The entire mod-availability dataset, in one cacheable response.

    This replaces per-click POSTs to /api/available-mods (below, kept for
    other callers): the client fetches this once and answers every
    (base_item, item_level) query locally, so browsing bases and editing
    the item level cost no requests at all. See app/mod_pools.py.

    Carries a strong ETag with `no-cache`, which means "you may store
    this, but always ask before reusing it". Every page load then costs
    one conditional request that answers 304 with no body, and the
    ~100KB payload only crosses the wire when it actually changed.

    NOT a long max-age, though the payload is immutable for a given
    RePoE version: with `max-age` the browser reuses its copy without
    asking at all, so a client that fetched an older FORMAT keeps
    decoding against it until the age expires. That shipped once and
    broke the picker with "delve.map is not a function" when a field was
    added -- the browser was a week away from ever noticing. Saving one
    tiny revalidation per page load is not worth being unable to change
    the format.
    """
    etag = state["mod_pools_etag"]
    headers = {
        "ETag": etag,
        "Cache-Control": "public, no-cache",
        # The body differs by encoding, so caches must key on it too.
        "Vary": "Accept-Encoding",
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    if "gzip" in request.headers.get("accept-encoding", ""):
        return Response(
            content=state["mod_pools_gz"],
            media_type="application/json",
            headers={**headers, "Content-Encoding": "gzip"},
        )
    return Response(content=state["mod_pools"], media_type="application/json", headers=headers)


@app.post("/api/available-mods", response_model=AvailableModsResponse)
def available_mods(request: AvailableModsRequest) -> AvailableModsResponse:
    """Every prefix/suffix family reachable on `base_item` at
    `item_level` — reroll ladder plus essence-forceable — for the
    picker's PREFIXES/SUFFIXES columns. See app/base_catalog.py."""
    index: RepoeIndex = state["index"]
    if request.base_item not in index.base_items_by_name:
        raise HTTPException(status_code=404, detail=f"Unknown base item: {request.base_item!r}")
    result = list_available_mods(index, request.base_item, request.item_level)
    return AvailableModsResponse(**result)


class UnveilRequest(BaseModel):
    base_item: str
    item_level: int = Field(default=100, ge=1, le=100)
    #: Mod ids the crafter would accept. Treated as an OR across the
    #: whole set, and split by side internally, so one request answers
    #: "what if the veiled affix is a prefix" and "what if it is a
    #: suffix" at once.
    selected: list[str] = Field(default_factory=list)
    #: Veiled mod ids the crafter has MANUALLY marked as already on the
    #: item. Jun will not offer a modifier conflicting with one the item
    #: already has, so each of these removes its whole group from the
    #: pool, which raises everything else: one less group competes for
    #: the offers.
    on_item: list[str] = Field(default_factory=list)
    #: Raw mod text for modifiers the item ALREADY PHYSICALLY CARRIES,
    #: resolved here so the same exclusion happens automatically. The
    #: caller sends text rather than groups because mod groups are a
    #: backend concept that never reaches the payload.
    item_mods: list[str] = Field(default_factory=list)
    #: Raw mod text for modifiers the craft is AIMING at but has not
    #: landed yet. They exclude a group too, for a different reason: two
    #: modifiers sharing a group can never coexist, so wanting one makes
    #: the veiled modifiers in that group unreachable on the finished
    #: item no matter when you unveil.
    planned_mods: list[str] = Field(default_factory=list)
    #: Escape hatch: veiled mod ids whose group should stay LIVE even
    #: though `item_mods` excluded it. Needed because "already on the
    #: item" depends on WHEN you unveil -- a modifier you plan to annul
    #: first, or that lands later in the craft, is not there yet.
    off_item: list[str] = Field(default_factory=list)


class VeiledModModel(BaseModel):
    mod_id: str
    name: str
    text: str
    required_level: int
    weight: int
    #: Share of this side's live pool, i.e. the odds on a SINGLE draw.
    weight_pct: float
    #: Odds this modifier alone is among the offers. Lower than its
    #: group's figure whenever the group has several members, because
    #: only one member of a group can ever be offered.
    p_offered: float
    tags: list[str]


class UnveilGroupModel(BaseModel):
    key: str
    mods: list[VeiledModModel]
    weight: int
    weight_pct: float
    #: Odds SOME member of this group is offered. This is the number
    #: that makes boots movement speed look guaranteed.
    p_offered: float
    #: Excluded: nothing in this group can be offered.
    on_item: bool
    #: WHY it is excluded. "on_item" = the item already carries a
    #: modifier from this group. "planned" = the craft is aiming at one,
    #: which can never coexist with a veiled modifier of the same group.
    #: "manual" = an explicit toggle (the standalone tab only).
    reason: str | None
    #: The modifier that claimed the group, for either inferred reason.
    matched_text: str | None


class UnveilSideModel(BaseModel):
    groups: list[UnveilGroupModel]
    total_weight: int
    pool_size: int
    group_count: int
    #: How many modifiers actually get offered: OFFER_COUNT, or the
    #: number of live groups when that is smaller.
    offers: int
    selected_count: int
    p_any_selected: float
    p_any_selected_uniform: float


class UnveilResponse(BaseModel):
    base_item: str
    item_class: str
    prefix: UnveilSideModel
    suffix: UnveilSideModel
    #: Entries of `item_mods` that could not be matched to a modifier on
    #: this base, and so excluded nothing. Surfaced rather than swallowed:
    #: a silently unmatched modifier makes the odds quietly too low.
    unresolved_item_mods: list[str] = Field(default_factory=list)
    #: The item already carries a veiled modifier. An item can hold only
    #: ONE at a time -- a fractured one included -- so there is nothing
    #: to unveil toward and the whole calculation is moot.
    item_has_veiled_mod: bool = False


def _claimed_groups(
    index: RepoeIndex,
    base_item: str,
    item_level: int,
    on_item: list[str],
    planned: list[str],
) -> tuple[dict[str, tuple[str, str]], list[str], bool]:
    """Resolve the modifiers an item carries OR is aiming at down to mod
    GROUP names, so each claimed group drops out of the unveil pool.

    Both kinds exclude, for different reasons. A modifier already on the
    item is not offered at all. A modifier the craft is AIMING at is
    still a hard conflict, because two modifiers sharing a group can
    never coexist -- wanting a plain movement-speed prefix makes the
    veiled movement-speed hybrids unreachable on the finished item no
    matter when you unveil. Without this the planner happily described an
    item carrying two modifiers from one group.

    Returns (group name -> (reason, the modifier that claimed it), texts
    that resolved to nothing, whether one of them is itself a veiled
    modifier). Groups are compared by NAME, never as a whole tuple: two
    modifiers are mutually exclusive when they share ANY group, so an
    exact tuple match would miss real conflicts.
    """
    groups: dict[str, tuple[str, str]] = {}
    unresolved: list[str] = []
    has_veiled = False
    # `on_item` second so its reason wins where a modifier is both
    # already there and restated as a target -- "you have it" is the more
    # useful thing to say than "you asked for it".
    for reason, texts in (("planned", planned), ("on_item", on_item)):
        for text in texts:
            stripped = text.strip()
            if not stripped:
                continue
            resolution = resolve_target_mod(index, base_item, item_level, stripped)
            if resolution.resolved is None or not resolution.groups:
                if reason == "on_item" and stripped not in unresolved:
                    unresolved.append(stripped)
                continue
            if resolution.resolved.source == "unveiled":
                has_veiled = True
            for name in resolution.groups:
                if reason == "on_item" or name not in groups:
                    groups[name] = (reason, stripped)
    return groups, unresolved, has_veiled


def _unveil_side(
    pool: list,
    chosen: set[str],
    manual_on: set[str],
    off_item: set[str],
    auto_groups: dict[str, tuple[str, str]],
) -> UnveilSideModel:
    """One side's veiled pool, grouped, with the odds for each group and
    each modifier. See app/unveil.py for the offer model."""
    # Grouped in the pool's own weight order, and groups keep their slot
    # whether or not they are excluded: toggling "already on my item"
    # should grey a row out, not make the list jump around underneath
    # the cursor.
    order: list[tuple[str, ...]] = []
    members: dict[tuple[str, ...], list] = {}
    for m in pool:
        if m.groups not in members:
            members[m.groups] = []
            order.append(m.groups)
        members[m.groups].append(m)

    # A modifier the item already has takes its whole group out of play.
    # `off_item` overrides that, because whether the item "has" a
    # modifier depends on when in the craft you unveil.
    kept_live = {m.groups for m in pool if m.mod_id in off_item}
    manual_groups = {m.groups for m in pool if m.mod_id in manual_on}
    dead: dict[tuple[str, ...], tuple[str, str | None]] = {}
    for key in order:
        if key in kept_live:
            continue
        hit = next((auto_groups[g] for g in key if g in auto_groups), None)
        if hit is not None:
            reason, text = hit
            dead[key] = (reason, text)
        elif key in manual_groups:
            dead[key] = ("manual", None)

    live = [m for m in pool if m.groups not in dead]
    live_total = sum(m.weight for m in live)
    here = {m.mod_id for m in live} & chosen

    groups: list[UnveilGroupModel] = []
    for key in order:
        ms = members[key]
        reason, matched = dead.get(key, (None, None))
        is_dead = key in dead
        gw = sum(m.weight for m in ms)
        groups.append(
            UnveilGroupModel(
                key="/".join(key),
                mods=[
                    VeiledModModel(
                        mod_id=m.mod_id,
                        name=m.name,
                        text=m.text,
                        required_level=m.required_level,
                        weight=m.weight,
                        weight_pct=(
                            0.0 if is_dead or not live_total else m.weight / live_total
                        ),
                        p_offered=(0.0 if is_dead else p_offered(live, {m.mod_id})),
                        tags=list(m.tags),
                    )
                    for m in ms
                ],
                weight=gw,
                weight_pct=(0.0 if is_dead or not live_total else gw / live_total),
                p_offered=(
                    0.0 if is_dead else p_offered(live, {m.mod_id for m in ms})
                ),
                on_item=is_dead,
                reason=reason,
                matched_text=matched,
            )
        )

    return UnveilSideModel(
        groups=groups,
        total_weight=live_total,
        pool_size=len(live),
        group_count=len({m.groups for m in live}),
        offers=effective_offers(live),
        selected_count=len(here),
        p_any_selected=p_offered(live, here),
        p_any_selected_uniform=p_offered(live, here, weighted=False),
    )


@app.post("/api/unveil", response_model=UnveilResponse)
def unveil_odds(request: UnveilRequest) -> UnveilResponse:
    """Veiled-modifier pool for a base, grouped, plus the odds of being
    offered a chosen subset of it. See app/unveil.py for the offer model
    and for which part of it is assumed rather than known."""
    index: RepoeIndex = state["index"]
    if request.base_item not in index.base_items_by_name:
        raise HTTPException(status_code=404, detail=f"Unknown base item: {request.base_item!r}")
    pools = veiled_pool(index, request.base_item, request.item_level)
    auto_groups, unresolved, has_veiled = _claimed_groups(
        index,
        request.base_item,
        request.item_level,
        request.item_mods,
        request.planned_mods,
    )
    chosen = set(request.selected)
    manual_on = set(request.on_item)
    off_item = set(request.off_item)

    return UnveilResponse(
        base_item=request.base_item,
        item_class=index.base_items_by_name[request.base_item].item_class,
        prefix=_unveil_side(pools["prefix"], chosen, manual_on, off_item, auto_groups),
        suffix=_unveil_side(pools["suffix"], chosen, manual_on, off_item, auto_groups),
        unresolved_item_mods=unresolved,
        item_has_veiled_mod=has_veiled,
    )
