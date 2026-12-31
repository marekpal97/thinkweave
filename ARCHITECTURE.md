# Thinkweave — Architecture

The narrative reference hub. CLAUDE.md is the thin in-session operating guide; the lookup catalogs (lifecycles, skills, CLI/MCP) live under `docs/`. This doc carries the conceptual story — how the layers fit, why the abstractions are shaped the way they are.

## Table of contents

- [Document roles](#document-roles)
- [Two layers](#two-layers)
- [The source primitive](#the-source-primitive)
- [Capability lanes](#capability-lanes)
  - [Source-type acquisition spine](#source-type-acquisition-spine)
  - [Dream orchestrator (two-phase, mirrors /drain)](#dream-orchestrator-two-phase-mirrors-drain)
  - [Memory seam — CC auto-memory ↔ vault reconciliation](#memory-seam--cc-auto-memory--vault-reconciliation)
- [Ontology as the joint vocabulary](#ontology-as-the-joint-vocabulary)
- [Adding a new source type](#adding-a-new-source-type)
- [Themes vs concept hubs](#themes-vs-concept-hubs)
- [Queue primitive](#queue-primitive)
- [User configuration layout — `vault/config/`](#user-configuration-layout--vaultconfig)
- [Discovery strategies](#discovery-strategies)
- [Decision lifecycle](#decision-lifecycle)
- [Coherence — how the vault avoids duplication](#coherence--how-the-vault-avoids-duplication)
- [Invocation surface](#invocation-surface)
- [Operations layer](#operations-layer)
- [LLM provider abstraction](#llm-provider-abstraction--coreagent_clientpy--coreembedding_providerpy)
- [A note on the importers](#a-note-on-the-importers-under-srcthinkweaveacquisitionimporters)

## Document roles

| Doc | Audience | Purpose |
|---|---|---|
| `README.md` | New users | Pitch, quickstart, install. |
| `CLAUDE.md` | Agents in-session | Thin operating guide: what Thinkweave is, the retrieval cheatsheet, operational rules, and a reference index pointing here + to `docs/`. |
| `ARCHITECTURE.md` (this) | Contributors | Layer boundaries, source primitive, capability lanes, coherence mechanics — the conceptual narrative. |
| [`docs/LIFECYCLES.md`](docs/LIFECYCLES.md) | Contributors + agents | Full lifecycle deep-dives (session, concept, theme, decision, source, prompt, context-served). |
| [`docs/SKILLS.md`](docs/SKILLS.md) | Contributors + agents | Skills catalog + subagent-worker roster + dual-route convention. |
| [`docs/CLI-AND-MCP.md`](docs/CLI-AND-MCP.md) | Contributors + agents | CLI subcommand reference, MCP tool surface, CLI↔MCP contract, environment. |
| [`docs/SCHEMA.md`](docs/SCHEMA.md) | Contributors | Every SQL table the index produces — name, purpose, key columns, `CREATE` site — plus the rebuild/migration story. |

If you're answering a user question in-session, read `CLAUDE.md` first and follow its reference index. If you're reading code or adding a new source type, you're in the right place.

## Two layers

Thinkweave splits cleanly into two layers with a one-way dependency.

```
┌─────────────────────────────────────────────────────────────────────────┐
│ Claude Code layer                                                       │
│   commands/*.md (skills) + surfaces/hooks/ (SessionStart, Pre, Post, Stop)│
└────────────────────────────────────┬────────────────────────────────────┘
                                     │  (imports only)
                                     ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ Knowledge layer (src/thinkweave/)                                     │
│   core/         schemas, config, vault, indexer, embeddings, events     │
│   retrieval/    search, context, temporal                               │
│   synthesis/    hubs, concepts, themes, landing, judge                  │
│   acquisition/  the discover → drain spine                              │
│     sources/      registry, frontmatter, queue, intake, extractors      │
│     discover/     strategy registry (decision_review, rss_poll, mail_poll, …)│
│     importers/    one-shot CLI importers (chatgpt, claude_history, …)   │
│   operations/   pure functions consumed by both surfaces                │
│   surfaces/     cli/, mcp/, hooks/                                      │
└─────────────────────────────────────────────────────────────────────────┘
```

Dependency rule: `core/` imports nothing from the rest; `retrieval/` and `synthesis/` import only from `core/` and their neighbors; `operations/` may import any of the above but never from `surfaces/`. Surfaces are thin shells that delegate to `operations/`. If you find yourself wanting to import `surfaces.*` from `core/`, you're mixing concerns.

The harness interaction layer sits on top: lifecycle hooks feed session events
into the knowledge layer via the CLI, while skills drive it through MCP tools.
Claude Code consumes `commands/**/*.md` and `agents/*.md` directly. Codex
consumes small generated adapters under `codex/skills/`; those adapters point back to
the same command and worker contracts and translate only harness vocabulary
(including native subagent dispatch). Both harnesses are clients of the
knowledge API; neither is a peer.

The knowledge layer's persisted state is two SQLite files (`index.db`, `embeddings.db`) under `vault/.weave/` — both derived and rebuildable from markdown via `weave index --full`. For the full table-by-table enumeration (name, purpose, key columns, `CREATE` site), see [`docs/SCHEMA.md`](docs/SCHEMA.md).

## The source primitive

A **source** is a note of `type: source` representing external content — a paper, repo, article, newsletter post, conversation export. Every source type is declared once in `src/thinkweave/acquisition/sources/registry.py` as a `SourceTypeSpec`:

```python
SourceTypeSpec(
    slug="paper",
    bucket="papers",
    layout="folder",            # flat | folder | author_folder
    aliases=("arxiv",),
    skills=("research", "discover"),
    temporal_grain="concept",   # event | concept | none
)
```

`VaultManager.create_note` reads the registry, normalises the incoming `source_type`, and dispatches on `spec.layout`:

- **`flat`** — single file at `bucket/<slug>.md`. Used by `conversation` (ChatGPT exports).
- **`folder`** — `bucket/<slug>/source.md` with companion files (`raw.md`, `snapshot.md`, `paper.pdf`, …) alongside. The usual choice.
- **`author_folder`** — `bucket/<author>/<slug>/source.md`. Used by substack so each publication's corpus clusters under one folder. Falls back to `folder` when `author` is missing.

`temporal_grain` decides whether the source type produces theme signals: `event` (news, substack, newsletter-events, podcast-events, youtube-events) triggers theme floating in `/dream`; `concept` (paper, repo, article, newsletter-concepts, podcast-concepts, youtube-concepts) routes to concept hubs; `none` (conversation) does neither.

**The registry is open-world** — a source with an unregistered `source_type` falls through to the `folder` layout with an empty bucket. Behaviour (drain, dedup, queue path) is closed-world — `/drain --source-type undeclared` errors. This asymmetry is intentional: experimentation is cheap, but production paths require a registry entry.

## Capability lanes

A source type can sit on up to four capability lanes. Each is optional; most types implement one or two.

```mermaid
flowchart LR
    classDef lane fill:#1f2937,stroke:#9ca3af,color:#f9fafb,rx:6,ry:6
    IM[IMPORT<br/>one-shot URL/file<br/>→ one source note]:::lane
    AC[ACQUIRE<br/>batch drain over<br/>queue or inbox]:::lane
    DI[DISCOVER<br/>strategy registry<br/>→ queue items / gap reports]:::lane
    SY[SYNTHESIS<br/>vault-wide aggregation<br/>→ hubs / themes / landing]:::lane
    DI --> AC
    IM --> SY
    AC --> SY
```

Each lane maps to skill files under `commands/`:

| Lane | Skills | Owns |
|---|---|---|
| import | `/research`, `/research-paper`, `/research-repo`, `/research-article`, `/news`, `/capture`, `/ingest-paper-file` (the last three are agent-internal — invoked by routers/workers, not symlinked as public `/` commands) | URL/file → one source note |
| acquire | `/drain`, `/substack`, `/newsletter`, `/youtube`, `/podcast` | Queue/inbox → many source notes |
| discover | `/discover` | Strategy registry: internal-state gap emitters (`decision_review`, `prompt_gap`) + external-trigger enqueuers (`rss_poll`, `mail_poll`, `external_tool_runner`) |
| synthesis | `/update-hubs`, `/tighten`, `/dream`, `/wrap` | Concept hubs, theme hubs, landing docs, ontology hygiene, session wrap (`/tighten` replaced the split `/mem-resolve-concepts` + `/themes-resolve` skills, 2026-06-13) |

The four lanes are verb-distinct on purpose. **Import** is one-shot (a URL or file the user hands you). **Acquire** is batch (a queue or inbox the user has been accumulating). **Discover** finds what's missing. **Synthesis** aggregates what's already in the vault — concept-hub backfill, theme dedup, landing-doc regeneration. None of these is a sub-mode of another; mixing them is what produced the historical naming drift the Phase 1 rename sweep (1.1) cleaned up.

Skills declare their lane via YAML frontmatter `capabilities: [...]`. `weave skill list` reads these headers.

### Source-type acquisition spine

The discover → drain spine is the only producer/consumer rail. Every source type lands on this shape:

```mermaid
flowchart LR
    classDef st fill:#1f2937,stroke:#60a5fa,color:#f9fafb,rx:6,ry:6
    classDef store fill:#0f172a,stroke:#a78bfa,color:#f9fafb,rx:6,ry:6
    D[/discover/]:::st -->|gap or enqueue| Q[queue JSONL<br/>vault/.weave/queues/]:::store
    Q -->|peek + claim| DR[/drain/]:::st
    DR -->|Path A: sequential Skill<br/>Path B: Task subagent fan-out| W[Worker]:::st
    W -->|weave_create| N[source note]:::store
    W -->|archive| QA[_processed/YYYY-MM-DD/]:::store
```

Path A (sequential) is for `paper`, `repo`, `article`. Path B (subagent fan-out) is for `news`, `youtube-*`, `newsletter-*`, `podcast-*` — high item-count source types where parallel writers pay off.

Some flows legitimately skip discover: `/substack` and `weave import {chatgpt|claude-history}` because the user (or an external export) has already done the discovery step; `/news <url>` and `/research <url>` because they're one-shot URL bypasses.

### Dream orchestrator (two-phase, mirrors /drain)

`/dream` is the second orchestrator in the repo. Same idiom as `/drain` (config-driven dispatch from a typed registry, scoped per-domain workers with strict JSON outcome contract, parallel fan-out, deterministic apply tail), specialised for the synthesis + composition + consumption lane instead of acquisition:

```mermaid
flowchart LR
    classDef st fill:#1f2937,stroke:#60a5fa,color:#f9fafb,rx:6,ry:6
    classDef store fill:#0f172a,stroke:#a78bfa,color:#f9fafb,rx:6,ry:6
    SC[weave dream scan]:::st --> P1[Phase 1<br/>5 synthesis workers]:::st
    P1 -->|plan fragments| AP[weave dream apply]:::st
    AP --> P2A[Phase 2 wave A<br/>wrap + judge + seams]:::st
    P2A --> P2B[Phase 2 wave B<br/>digest]:::st
    AP --> ML[(maintenance.jsonl)]:::store
    P2B --> DG[(digests/YYYY-MM-DD-{concept,event}.md)]:::store
```

- **Phase 1 (synthesis)** — 5 workers in parallel: `dream-{promotion,merge,theme,essence,priority}-worker`. Each emits a `plan_fragment` JSON outcome. Orchestrator merges, calls `weave dream apply` (one index rebuild, one `maintenance.jsonl` line).
- **Phase 2 (composition + consumption)** — 5 workers in dependency waves. Wave A in parallel: `dream-wrap-worker` (catch-up unwrapped sessions, subsumes the standalone `/wrap` cron) + `dream-judge-worker` (drain rejudge queue, subsumes `/judge-prediction --drain`) + `dream-seam-link-worker` (drain `.weave/seam_link_queue.jsonl` — cross-parent catalyst linkage on hubs folded by merges) + `dream-seam-worker` (reconcile the CC-auto-memory↔vault **memory seam** — see below). Wave B after wave A: `dream-digest-worker` (compose up to two grain-split `type: digest` notes at `vault/digests/YYYY-MM-DD-{concept,event}.md`, each leading with a `## In brief` + `## Most actionable` narrative over the inventory detail). Phase-2 workers write directly; they emit a `side_effects` list, not plan fragments.

**Extensibility seam.** `src/thinkweave/operations/dream_tasks.py::DreamTaskSpec` is the typed registry, structurally analogous to `sources/registry.py::SourceTypeSpec`. A new judgment, composition, or consumption domain plugs in via one `REGISTRY` entry (`surface_key, worker_name, plan_keys, has_signal, phase, depends_on`) plus one `.claude/agents/<worker>.md` file — no skill-text or orchestrator-code edits. Dependency edges (`depends_on`) let the orchestrator topologically sort the fan-out without per-domain branching.

**Operational vs epistemic separation (per dec-719e47e0 + n-d31cc330).** The dream report at `vault/reports/dream/<cycle_id>.md` is *operational* (what apply did this cycle). The digests at `vault/digests/YYYY-MM-DD-{concept,event}.md` are *epistemic* (what your knowledge gained today). The epistemic layer is two-tier: a **narrative lead** (`## In brief` synthesizes the through-line; `## Most actionable` ranks the day's arrivals against *behavioral* focus — projects with sessions in the last 14d + concepts under probe pressure, recomputed each cycle rather than read from a hand-maintained list) over an **inventory detail** (the grouped, wikilinked receipts). Same orchestrator, separate workers, separate output files, separate prompt framings — no data-level conflation despite shared dispatch.

### Memory seam — CC auto-memory ↔ vault reconciliation

Two always-on knowledge channels feed every session and are assembled *independently*: **Claude Code auto-memory** (`~/.claude/projects/*/memory/*.md`, the *durable* layer — preferences, feedback, hard-won lessons) and **the vault SessionStart payload** (the *fresh* layer — open tasks / recent sessions / decisions, regenerated each session and sized to land inside the harness's inline context cap). The seam is the missing reconciliation between them — an active correctness guard that keeps the durable layer from going **stale** against, or silently **duplicating**, the fresh layer (empirically, staleness concentrates in `project`-type CC facts that race the vault — "14 MCP tools" when the vault has 17 — and almost never in durable `feedback` facts).

The mechanic splits deterministic-Python from agent-judgment, exactly like concepts/themes:

- **`synthesis/memory_seam.py`** (embedding-free) walks the CC memory files into fact records keyed by content hash + mtime, diffs them against the durable state map (`vault/.weave/memory_seam.json`) to find the **dirty** set (new / edited / previously-unresolved / recheck-due), computes the deterministic `project`-type+age stale prior, and renders the report. It resolves no twins and calls no embedding API — so the dream *scan* keeps its API-free contract.
- **`dream-seam-worker`** (phase 2, Wave A) does the irreducibly-semantic half: for each dirty fact it resolves the vault twin via `weave_search(mode='similar')`, bands the cosine (`seam.cosine_twin` / `seam.cosine_none`), reads the twin, and rules `confirmed-fresh` / `stale` / `diverged` / `durable-unique`. It writes verdicts back through **`weave seam commit`**, which recomputes the durable map from the *current* CC files (so a verdict can never attach to stale text), carries forward clean facts' priors, and renders `vault/.weave/memory_seam.md`.

The map is incremental — steady-state cost is ~0 (a clean cycle spawns no worker). Verdicts persist in the JSON map; unresolved ones (`stale`/`diverged`) re-validate every cycle, resolved ones re-validate every `seam.recheck_days` to catch *vault* drift.

**Serving is a session-scoped lens, not a banner.** The map is *not* dumped at SessionStart. `synthesis/memory_seam.py:session_guard_section` builds a reverse index (`twin_note_id → flagged fact`) over the `stale`/`diverged` verdicts and intersects it against the note ids the boot payload actually served (`parse_returned_ids(payload)` in the SessionStart hook). A guard line is injected at the top of the payload **only** when a note the model is about to rely on is the twin of a durable CC memory the seam flagged — "memory X may be stale: 14 tools vs 17 → cross-check `[[dec-…]]` (in your context)". No served twin matches → nothing injected (the common case). Because the intersection runs first, the live drift re-check (re-hash the CC file to flag "edited since this verdict") only touches the handful of facts whose twins are in context, not all ~138 — so the hook stays fast.

**Two consumers, by design — and deliberately no third.** (1) The full `memory_seam.md` is the human-facing **maintenance report** — "these N durable CC memories have drifted from the vault, go fix the files" — which is where stale flags earn their keep. (2) The boot guard is a zero-cost-when-silent correctness interrupt for the rare case both a stale memory and its fresh counterpart land in the same boot context. A **mid-session on-the-fly guard was considered and rejected** (2026-06-13): it's redundant. The seam's `verdict_reason` carries the substance (the pointer id is disposable); within-session supersession chains are the model's own edits (it already knows); and cross-session-but-pre-dream supersessions are *recent decisions* that the standard boot payload (`build_project_context`) already serves via the `supersedes:` chain + STATE. The only residual case (model fetches an old twin whose contradiction is too subtle to read off the note itself) is too thin to justify a hook on every retrieval.

## Ontology as the joint vocabulary

The ontology is what glues the knowledge layer together. Every note — regardless of type or project — can carry a `concepts` frontmatter list. Notes that share ≥`concept_edge_threshold` concepts (default 1) auto-link in the graph. Concept hubs (`vault/concepts/topics/{concept}.md`) aggregate learning artifacts across the whole vault.

Loading is centralised in `src/thinkweave/synthesis/concepts.py:load_ontology` — a minimal YAML parser with no external dependencies. Skills read the file directly (no MCP round-trip) because it's small and changes rarely.

New terms a skill encounters go into `proposed_concepts`, not `concepts`. The gate is **server-enforced** — `weave_extract`, `weave_create`, and the importers all run incoming concept lists through the merged ontology and shunt non-matches to `proposed_concepts` automatically. Promotion to canonical requires `/tighten` review (or the nightly `dream-promotion-worker`; threshold: config `dream.promotion_threshold`, default `count ≥ 5`).

The ontology ties everything together because it's the only vocabulary shared across sources, decisions, sessions, notes, and concept hubs. A concept named in any of these places is the same concept. That's how a paper's finding can inform a decision on an unrelated project — they share a concept, so the graph connects them.

The shipped `ontology.yaml` is a minimal seed. The framework is opinion-free about which domains a vault grows; `ontology.example.yaml` shows one mature vault's shape but no domain hierarchy is privileged.

## Adding a new source type

The five-step pattern — registry entry (`SourceTypeSpec` in `sources/registry.py`) → config defaults (`sources.yaml`) → skill file (`commands/<slug>.md`) → optional research subskill / worker → smoke test — is all it takes; the `podcast-events` / `podcast-concepts` pair is the worked reference (registry spec + config block, zero skill code, because `/podcast` discovers every `podcast-*` type from config). Nothing else in the framework should need to change.

## Themes vs concept hubs

Both hubs share the same spine (`## Essence` + append-only `## Catalyst log` using the flag grammar `new` / `agrees` / `contradicts` / `extends`), implemented exactly once in `synthesis/hub.py`. They differ on identity, lifecycle, and citation direction:

|  | **Concept hub** | **Theme hub** |
|---|---|---|
| Identity | vocabulary term (e.g. `finance/regime`) | UUID (e.g. `thm-aaaa1111`) |
| Auto-update | yes (`/update-hubs` extracts) | no (mint + extend via `/dream`) |
| Lifecycle | none — concepts don't die | `active → dormant → resolved` (manual only) |
| Citation | `concepts: [...]` frontmatter | `relates_to: [thm-X]` frontmatter |
| Resolution skill | `/tighten` (both families) | `/tighten` (both families) |
| Storage | `vault/concepts/topics/{name}.md` | `vault/themes/{thm-X}-{slug}.md` |

The disambiguation test, registry mechanics (`themes.yaml`), and per-source-type theme floating (event-grain vs concept-grain) live in [docs/LIFECYCLES.md §"Theme"](docs/LIFECYCLES.md#theme) — that's the agent-facing rules-of-the-road. ARCHITECTURE.md only carries the structural hub-spine view.

The temporal DAG renderer (Mermaid catalysts + decisions) is shared infrastructure in `retrieval/temporal.py`: both concept hubs and themes parse the same `flag[ ref]` log grammar, build a `TemporalGraph`, and render via the same primitive.

## Queue primitive

Per-source-type acquisition state lives in plain JSONL on disk — never inside the vault's note graph:

```
vault/.weave/queues/
  paper.jsonl                 # active queue (one JSON per line)
  _processed/2026-05-03/paper.jsonl   # archived items, status stamped
```

The `Queue` class (`sources/queue.py`) is the single API:

```python
q = Queue.for_source_type("paper", vault_root)
q.enqueue({"url": "...", "title": "..."})
item = q.dequeue()                  # FIFO; skips claimed
q.archive(item_id, status="done")   # → dated archive
conflict = q.dedup_check(item)      # active + N-day archive + SQLite URL check
```

Items get a UUID `id` and `enqueued_at` timestamp on enqueue if absent. Claims are written via tempfile + `os.replace` (atomic per-process); the design assumes a single user, not concurrent workers.

`dedup_check` consults the active queue + the last `SourceTypeSpec.dedup_lookback_days` of archive (7 for news, 30 for slower types) **plus** the SQLite indexer (URL already a `type: source` note). The indexer guard covers re-emits months later that the archive lookback misses. Keys come from `sources.<type>.dedup_keys` in `sources.yaml`.

The queues directory is excluded from the SQLite index — acquisition state is not knowledge.

## User configuration layout — `vault/config/`

All human-edit configuration files live under `vault/config/`. The hidden `vault/.weave/` directory is for runtime/derived state only (SQLite DBs, JSONL queues, batch buffers, logs).

```
vault/
├── config/                        # human-edit, top-level, visible
│   ├── PRIORITIES.yaml            # focus signals + intake registries (Phase 3.1)
│   ├── sources.yaml               # per-source-type behaviour overlay
│   ├── source_types.yaml          # registry overlay (optional)
│   ├── ontology.yaml              # canonical concept vocabulary
│   ├── concept_aliases.yaml       # near-dup mappings
│   ├── themes.yaml                # theme registry (code appends mints)
│   └── flows.yaml                 # cron flow definitions
├── .weave/                          # runtime state only
│   ├── config.toml                # engine policy knobs (see below)
│   ├── embeddings.db, index.db*, queues/, buffer/, hubs_*, …
│   └── (no other human-edit files)
└── …                              # vault content (concepts/, sources/, themes/, …)
```

Loaders use a backwards-compatible fallback (`vault/config/<filename>` → `vault/.weave/<filename>`) so pre-Phase-3.1 vaults keep working. Writes always commit forward to `vault/config/`. Legacy-location reads emit a one-per-session stderr deprecation warning.

### `vault/config/config.toml` — engine policy knobs

The vault-internal TOML (tier 3 of `core/config.py:load_config`) owns the engine-level policy values: embedding provider, edge-generation thresholds, and the behavioural knobs below. Every knob has a built-in default equal to the value the engine shipped with — an absent file or block changes nothing. This file is deliberately **not** PRIORITIES.yaml (research focus + intake registries) and not sources.yaml (per-source-type operational tuning); it is the "how the machine behaves" layer.

```toml
weave_dir = "/fast/local/disk/weave-state"  # relocate derived state off the vault path (default: vault_root/.weave)

[embeddings]      # model, api_key_env, api_url

[edges]           # concept_threshold (1), concept_max_freq_pct (0.05),
                  # tag_threshold (2), tag_max_freq_pct (0.10), tag_exclude

[dream]
enqueue_priority_signals = false   # gate: priority signals may write queues
compute_pagerank = false           # per-concept PageRank after rebuilds
essence_cap = 12                   # essence candidates surfaced per scan (0 = unlimited)
cosine_threshold = 0.8             # drift-v2 centroid-cosine merge floor
drift_cap = 15                     # drift pairs surfaced per scan (0 = unlimited)
coarsen_threshold = 0.85           # near-clique floor for grain coarsening (stricter than cosine_threshold)
coarsen_cap = 3                    # coarsen clusters surfaced per scan, per family (concept + theme)
coarsen_max_size = 6               # max members in one coarsening cluster
coarsen_apply = true               # true = nightly auto-applies the fold; false = surface-only for /tighten approval
seam_link_cap = 10                 # folded hubs the seam-link worker drains per cycle
promotion_threshold = 5            # min proposed-concept count for promotion eligibility
promotion_cap = 20                 # promotion candidates surfaced per scan
probe_window_days = 14             # probe-pressure lookback (recent_probes + knowledge-delta)
rejudge_cap = 20                   # rejudge entries handed to the judge worker per cycle
trajectory_phase2_days = 14        # closed-horizon delay before the loop-trajectory delayed-signal (rework-blame) pass
trajectory_rework_threshold = 0.5  # merged-diff rewrite fraction above which phase-2 rules reworked-post-merge
trajectory_agent_identities = "claude, noreply@anthropic.com"  # substrings marking a PR commit as agent-produced
knowledge_delta_hours = 24         # digest-worker knowledge-delta window
essence_max_catalysts = 10         # catalysts shipped per essence candidate
essence_placeholder_max_catalysts = 25  # …for placeholder essences (compose-fresh needs more)

[seam]                             # CC-auto-memory ↔ vault reconciliation (dream-seam-worker)
cosine_twin = 0.70                 # ≥ this = a real vault twin exists (worker inspects it)
cosine_none = 0.55                 # < this = no twin → durable-unique (CC-only knowledge)
stale_age_days = 30                # project-type CC fact untouched this long → stale prior
recheck_days = 14                  # re-validate resolved verdicts after this long (catch vault drift)
cap = 20                           # dirty CC facts handed to the seam worker per cycle

[extract]
insights_cap = 3                   # max insight notes per weave_extract call

[salience]                         # behavioural active-focus window (digest "## Most actionable")
activity_window_days = 14          # recent-session + probe-pressure lookback; PRIORITIES focus.* are pins on top

[enrich]                           # inline CC backfill fan-out (/seed-enrich)
fanout_threshold = 12              # pending ≤ this → synthesise in-process; above → fan out subagents
batch_size = 6                     # sessions per fan-out worker
parallelism = 3                    # max concurrent fan-out workers (distinct from api.yaml batch_concurrency)

[themes]                           # cluster detection (synthesis/theme_candidates)
min_cluster_size = 3               # smallest concept cluster that surfaces a signal
recent_days = 30                   # event-grain source lookback
min_shared_concepts = 2            # concepts a concept-cluster must share
name_family_jaccard = 0.5          # slug-token Jaccard that folds proposed_theme variants
generic_concept_ratio = 0.5        # df ratio above which a concept is "generic"
resolve_after_days = 60            # active theme with no catalyst entry in N days auto-resolves (0 = disabled)

[landing]
open_probes_cap = 20               # prompt-probes gathered into the landing context
probes_display_cap = 10            # probes shown in STATE.md "Open Probes"

[retrieval]
rrf_k = 60                         # RRF fusion constant for hybrid search

[retrieval.prompt_time]            # R2 enrichment (enabled, min_similarity, caps, …)

[health]                           # `weave health` collector
stale_factor = 1.5                 # job is stale when last-run age > cadence × this
backlog_days = 7                   # queue item counts as backlog after N days unclaimed
```

The `weave dream scan` flags (`--promotion-cap`, `--promotion-threshold`, `--essence-cap`) override their config fields per-invocation; cron (which passes no flags) is steered by the file.

#### The `rsi-rail` tier — harness-level knobs read from the policy repo

The user's private `rsi-rail` repo (one folder per reader; see dec-6d5f1913) may carry a `thinkweave/config.toml`. `load_config` merges it over the vault file after tier 3 with the same key handling, so a key present in both resolves to the repo value and a key only in the vault file keeps the vault value. Intended contents are the harness-level knobs the user tunes — `[retrieval]`, `[retrieval.prompt_time]`, `[landing]` — while `sources.yaml`, `PRIORITIES.yaml`, `api.yaml` and the ontology stay in the vault (knowledge-layer preferences, not policy). The repo is located by `THINKWEAVE_RSI_RAIL` or the user-scope `rsi_rail` key in `~/.config/thinkweave/config.toml` (env wins); the resolved path is `Config.rsi_rail`. Nothing configured means nothing changes. A configured repo whose `thinkweave/config.toml` is missing raises at load time rather than silently serving the vault value. The repo file carries only those serving-chain sections plus `[extract]` (dec-45c5fd5b); any other key, `vault_root` included, raises a `ValueError` naming the key and the file. The repo's other two reader folders reach the harnesses through the same install path: `weave hooks install` links every `skills/<name>` folder into each registered profile's `skills_dir`, `rules/agents` and `rules/output-styles` into the profile's `agents_dir` / `output_styles_dir` when it names them (Claude Code only), and `rules/RULES.md` into its `instructions_file` (a symlink, or a sentinel-wrapped splice when the file already holds other content), idempotently and for every profile in `PROFILES`, and `weave doctor --mcp` fails its `rsi-rail links` row naming any link that is missing, dangling or aimed elsewhere. The repo layout stays harness-neutral; the profile paths are the only harness knowledge used. A `thinkweave/weave-version` file may name one full commit of thinkweave; `weave start` then stops on any other. Hooks and other commands do not read it.

`weave_dir` relocates the derived-state directory (`index.db`, `embeddings.db`, `buffer/`, logs) independently of `vault_root` — a top-level key, resolved like `vault_root`/`default_project` above (absolute paths pass through, `~` expands, relative paths anchor at `vault_root`). Use it when the vault markdown lives on slow, remote, or virtualized storage — a Windows drive crossed from WSL2 via 9P (measured ~30x slower SQLite reads there), a NAS, a Dropbox mount — while keeping the markdown itself wherever Obsidian expects it: everything under `weave_dir` is derived and rebuildable via `weave index --full`, so it's safe to point at fast local disk. A `weave_dir` key in the user-scope `~/.config/thinkweave/config.toml` wins over the vault's file, because a cloned vault carries the first machine's path; the `THINKWEAVE_WEAVE_DIR` env var wins over both.

### The vault in git

`weave sync setup` makes the vault a git repository and `weave sync` keeps its `main` level with a remote. Both live in `core/vault_git.py`, the only module that runs git on the vault. A vault that is not the top level of its own repository is untouched by all of this.

- **What is tracked.** The notes, `config/`, and the session ledger (`events.jsonl`, `retrieval_log.jsonl`, `verdicts.jsonl`). Machine state (`.weave/`, a `weave_dir` inside the vault), `.obsidian/`, `.trash/`, `.env`, the regenerated landing files and imported ChatGPT conversations are ignored. The rules sit in a marked block in the vault's `.gitignore`.
- **What travels before the wrap.** A sync first copies each live session buffer into its session folder, prompts and reads alike, and keeps the buffer.
- **When it runs.** On `weave sync`, at `weave start`, and as the last step of `weave wrap-finalize`. A sync that fails there does not fail the start or the wrap. A remote that does not answer ends it after 20 seconds.
- **What the SessionStart hook does.** On `startup` and `clear` it only pulls, before it builds the context. The pull commits nothing. It takes in the remote's `main` when there is nothing to merge and the changed files fit in the time that is left: at most 8 seconds, and less where the harness waits less. That is settled before a file is touched. Otherwise the vault stays as it is, `hooks.log` says why, and the next sync does the work. The same holds when someone moved or removed a file here that changed on the remote. It also undoes a move that died, when that fits.
- **How a merge runs.** Commit, fetch, combine outside the working tree, check the files both sides changed, then let git move the live files. If a file changes or goes meanwhile, nothing moves, and the sync commits that and starts again. This needs git 2.38 or later.
- **How the live files move.** `git read-tree -m -u` writes them, with a private copy of git's index. For that time `refs/weave/moving/` names the commits that it moves from and to, and `.git/index.lock` holds weave's own mark. After a death, the next sync or session-start pull puts back each file that is missing, or that is the new version or a cut-off beginning of it. Any other text is someone's edit: it stays, and the sync merges it. If someone went on with git by hand after the death, no file is touched. A lock without weave's mark is never removed: git left it, and git's message names it.
- **How two versions combine.** `git read-tree` takes the files that only one side changed. Git stores notes, ledgers and config with `\n` line ends, also when a program on Windows wrote others. `*.jsonl` uses git's union merge, so both sides' lines stay. A task note goes through `merge_task_notes` in `operations/tasks.py`: rounds combine by session ref, list fields item by item, and a single value comes from the side that changed it. So does the text around the rounds. Every other file that both sides changed uses git's three-way merge.
- **What never happens.** An edit never lands in another note. Git takes a note for a renamed one when two texts are alike, so weave never lets it look for renames. These are conflicts: a file changed on one side and moved or removed on the other, a path that holds another note on one side, and a note that each side moved to a place of its own.
- **Two sources at one path.** The remote's note stays. The local one moves to a free name (`<slug>-1`) with the files beside it, and the links in the notes that this machine changed follow it.
- **What is checked.** Each file that a merge combined may hold no conflict marker, and a note's frontmatter must be valid YAML with no field set twice. A task note must also pass its contract. A defect that one side already had does not block the sync. A merge that someone finished by hand gets the same check before the push.
- **What it reports.** A pulled source with the same dedup key as one saved here; both notes stay. A git repository inside the vault, because git does not save its files.
- **When it stops.** When commits that the remote's `main` once had are gone from it and this vault still has them, someone took them out, and a push would bring them back. `refs/weave/remote` holds the remote's `main` as the last sync saw it, and git's own log of the remote branch knows of a fetch, pull or push by hand. Two histories with no common commit stop it too. Both messages say how to go on.
- **What a wrap deletes.** In a vault in git, a wrap prunes a stub session only if this machine opened it and nothing was served to it. `weave prune-orphans` keeps its full reach.
- **What happens to a conflict.** `main` and the live files stay as they were. The machine's commits go to a branch `conflict/<host>-<commit>`, and the files are listed. The `git merge` command that the message prints, run in the vault, and another sync resolve it. The command names a committer where the machine has none, and keeps git from pairing notes that are only alike. In such a merge the sync settles the task notes that nobody touched since git marked them. Every other file is left to the person, also two sources at one path. A conflict branch whose work reached `main` is removed by the next push.
- **How the index follows.** Before the push, a sync indexes every file changed since the last commit it indexed (`refs/weave/indexed`, local to the clone). That includes deleted notes and ledger files whose `session.md` did not change. If indexing fails, the push still runs and the next sync tries again.

### `PRIORITIES.yaml` — discover bias + intake registries

Two-section file owning the user-steerable surface that governs `/discover` mechanics and what external-trigger strategies enqueue:

`focus.*` is an **optional pin layer**, not the source of truth. "Active" projects / themes / concepts are computed *behaviourally* by default — recent session activity + probe pressure (the digest's "## Most actionable" block in `operations/dream.py`; the SessionStart active-themes section). The lists below are appended as pins/boosts so a deliberately-watched but currently-quiet entry still surfaces; an empty/missing `focus` block yields pure behavioural salience (steered by `[salience].activity_window_days`).

```yaml
focus:                              # optional pins — boost, don't replace, behavioural salience
  active_projects: [...]            # surface even when momentarily quiet
  watch_themes: [thm-...]           # float to top of active-themes + bias /discover
  research_concepts: [...]          # interest-driven discovery (focus_research strategy)
intake:
  news:               {outlets, drain_window_days}
  podcast_events:     {outlets}
  podcast_concepts:   {outlets}
  youtube_events:     {channels, lookback_days, drain_batch_max}
  youtube_concepts:   {channels, lookback_days, drain_batch_max}
  newsletter_events:  {senders, mail_query, label_overrides}
  newsletter_concepts:{senders, mail_query, label_overrides}
```

Loaded by `sources/priorities.py`. Read by `rss_poll` and `mail_poll` strategies (PRIORITIES.yaml wins; legacy paths fall back).

**Per-strategy thresholds + per-project strategy lists stay in `sources.yaml`** (operational tuning, not priorities — they're set once during onboarding and rarely revisited).

## User configuration — `sources.yaml`

`vault/config/sources.yaml` overlays per-vault defaults onto the shipped `DEFAULT_CONFIG` in `src/thinkweave/acquisition/sources/config.py`. Four top-level sections, all optional:

```yaml
sources:                       # per-source-type overrides
  paper:
    queue: vault/.weave/queues/papers.jsonl
    dedup_keys: [arxiv_id, doi, url, title]
    url_patterns: [arxiv.org, openreview.net]
projects:                      # per-project knobs
  default: {discover_strategies: []}
  myresearch:
    discover_strategies: [decision_review]
    decision_review: {stale_days: 45}
landing_files:                 # filename overrides
  state: STATE.md
  decisions: DECISIONS.md
auto_todo_extraction: true
```

The optional `vault/config/source_types.yaml` overlay (loaded by `sources/registry.py`) registers new `SourceTypeSpec` entries at runtime — vault-side source-type extensions without forking the framework. This mirrors the open/closed asymmetry above: the overlay opens the *registry* (a new type appears), while drain/dedup behaviour stays closed-world until the type is fully specified.

`weave_sources_config` MCP exposes the merged dict to skills that don't want to re-parse the YAML themselves. The CLI exposes `weave sources list` / `weave sources show <slug>` for the registry view.

## Discovery strategies

`/discover` is the producer rail. It loads `projects.<name>.discover_strategies` from `sources.yaml`, dispatches to a registered strategy, and returns gap descriptors or queue items.

| Strategy | Flavor | What it does |
|---|---|---|
| `decision_review` | internal-state | Surfaces `proposed`/`accepted` decisions older than `stale_days` |
| `prompt_gap` | internal-state | Surfaces hyphenated-compound terms probed about that aren't in the ontology |
| `rss_poll` | external-trigger | Polls RSS feeds (news outlets, YouTube channels); directly enqueues |
| `mail_poll` | external-trigger | Composes a Gmail query → emits a plan `/newsletter` executes against Gmail MCP |
| `external_tool_runner` | external-trigger | Shells out to user-defined commands; reads JSONL stdout, merges into gap list |

Internal-state strategies describe a need (concept/decision metadata); external-trigger strategies write the queue. Forcing gap-emitters to enqueue would conflate "scan and report" with "decide what to do" — the latter legitimately lives in `/discover`.

Each strategy lives in its own file under `src/thinkweave/acquisition/discover/strategies/` and implements the `Strategy` protocol (`_protocol.py`) — adding a new one is **one file plus one `register()` line** in `strategies/__init__.py`. This directory is the framework's growth axis post-launch.

## Decision lifecycle

A decision note has a `status` frontmatter field with four legal values:

```mermaid
stateDiagram-v2
    [*] --> proposed: weave_create / weave_extract<br/>(outcome: abandoned/partial,<br/>or outcome: committed with<br/>no matching session commit)
    proposed --> accepted: weave_extract finds<br/>commit matching file_paths
    accepted --> superseded: new decision declares<br/>supersedes: [dec-X]
    proposed --> superseded: same as above
    accepted --> deprecated: weave_update<br/>status=deprecated
    proposed --> deprecated: same as above
```

- `synthesis/judge.py` is **read-only** — emits a verdict (`kept`/`superseded`/`reverted`/`unknown`) from structural evidence (was the file committed? did tests pass? was it re-edited later?). Never writes back. Verdict-to-status writeback lives in `operations/decisions.weave_judge_and_writeback` (`kept→accepted`, `superseded→superseded`, `reverted→deprecated`, `unknown→no change`).
- The only auto-flip in the system is the `supersedes`-declared one above, where the writer made the relationship explicit.
- Decisions can carry a `predicted_outcome:` prose string with claim + manifestation pointer. The `/judge-prediction` skill (not an API call — the running session IS the judge) writes verdicts to `prediction_history`.

The full 4-state transition table, evidence-gated supersession doctrine (2026-06-13), and the predicted-outcome / RLVR substrate (five verdicts, three invocation paths, the context-served projection, and the `weave rlvr export` feed) live in [docs/LIFECYCLES.md §"Decision"](docs/LIFECYCLES.md#decision).

Note frontmatter is open-set — the indexer preserves unrecognized keys without modification, so downstream consumers can extend the schema (e.g. with `pipeline`, `run_id`, or other integration-specific keys) without forking the framework.

## Coherence — how the vault avoids duplication

Six distinct dedup mechanisms, each scoped to a different kind of overlap:

| Scenario | Mechanism | Where |
|---|---|---|
| Concept overlap (near-dupes) | drift v2: string rules ∪ centroid-cosine ≥ 0.8 (`synthesis/geometry.py`), verdict-history-excluded | `/dream` scan (`drift_pairs`); `weave doctor` / `weave concepts drift` for the advisory view |
| Concept merge | rename across notes + FOLD hub into winner + archive tombstone + seam-link enqueue | `weave concepts merge`, `/dream` apply (`merges`) |
| Source slug collision | filesystem check, auto-increments (`<slug>-1`, `-2`, …) | `VaultManager.create_note` |
| Note content dup | SHA-256 over body | indexer (skips on insert) |
| Theme dedup | drift v2 cosine over theme embeddings → `merge_theme_into` (fold + repoint + `merged-into:` tombstone) | `/dream` (`theme_dup_candidates` → `theme_merges`); `/tighten` on demand |
| Queue item dedup | `dedup_keys` from `sources.yaml` + indexer URL check | `Queue.dedup_check` |

Since the 2026-06-11 drift-v2 doctrine, dedup-merge for both hub families mutates automatically inside `/dream` — logged in the maintenance line's `verdicts` block (which doubles as the judgment memory the next scan excludes against) and reversible (folded hubs are archived/status-tombstoned, never deleted). Everything else either flags (`doctor`), silently sidesteps (slug auto-increment, hash skip), or defers to the on-demand skills.

**Seam-link invariant: entries never change hubs without a seam-link pass.** A fold (concept or theme merge — and any future hub *split*) produces two disjoint catalyst DAGs in one file; the fold stamps `fold_pending_from`/`fold_pending_dates` and enqueues the winner on `.weave/seam_link_queue.jsonl`. The phase-2 `dream-seam-link-worker` judges cross-parent entry pairs only and writes through `weave hubs apply-linkage` (`validate_linkage_revision`-gated; `--clear-fold` clears the stamps and retires the queue item atomically).

**Embeddings freshness.** Hybrid and similarity retrieval read from `<vault>/.weave/embeddings.db` (rebuildable from markdown). Missing setup and provider/trust failures are explicit; hybrid never presents FTS-only output as a successful hybrid query. New notes still need embedding, so the keep-warm contract is a cron line (`weave index --embed --only-new`) that embeds the delta. `weave doctor` flags a stale DB (`embeddings.db` mtime > 7 days) when `OPENAI_API_KEY` is set.

## Invocation surface

The framework's *internal* contracts (layer dependencies, operations seam, retrieval modalities) are codified above. This section codifies the *external* contracts — every name an outside system (Claude Code, cron, another agent) can bind to. **These are public API. Renaming any of them breaks consumers we can't see.**

| Surface | Name | Stability | What breaks if it moves |
|---|---|---|---|
| Console script | `weave` | stable | every shell invocation, every cron job, every `claude -p` autopilot line |
| Console script | `weave-hook` | stable | every Claude Code session (registered in `.claude/settings.json` by `weave hooks install`) |
| Console script | `weave-mcp` | stable | every MCP-server config that addresses the `thinkweave` MCP server |
| MCP tool name | `weave_search`, `weave_create`, `weave_read`, `weave_update`, `weave_link`, `weave_unlink`, `weave_context`, `weave_graph`, `weave_concepts`, `weave_extract`, `weave_judge`, `weave_landing`, `weave_timeline`, `weave_project_snapshot`, `weave_queue`, `weave_sources_config`, `weave_prompts` | stable | every skill that calls the tool by name |
| Module entry | `python -m thinkweave.surfaces.mcp.server` | stable | rare — prefer the `weave-mcp` console script |
| Module entry | `python -m thinkweave.mcp.server` | back-compat shim | external configs that haven't migrated to `weave-mcp` yet |
| Hook subcommands | `weave-hook {session_start,user_prompt_submit,pre_tool_use,post_tool_use,stop}` | stable | every entry in `.claude/settings.json` written by `weave hooks install` |
| Skill files | `commands/<name>.md` filenames | stable | `/<name>` invocations and the `.claude/plugins/thinkweave/` symlinks |
| Codex skill projection | `codex/skills/thinkweave-<name>/SKILL.md` | generated | `$thinkweave-<name>` discovery; regenerate via `python -m thinkweave.core.skill_projection` |
| YAML keys | `sources.<slug>.{queue,research_skill,drain_strategy,dedup_keys,url_patterns,intake_folder}`, `projects.<name>.{discover_strategies,…}`, `landing_files.{state,backlog,decisions,themes,research_focus}`, `auto_todo_extraction` | stable | every user's `vault/config/sources.yaml` |

The rule: when restructuring internal modules, treat anything in this table as an immovable identifier. Internal layout (`thinkweave/foo/bar.py`) is private; the names here are the contract. If you must rename one, add a back-compat alias for one release before removing.

### Surface contract — CLI ↔ MCP

The boundary principle: **MCP tools are the agent operation surface; the CLI is for admin, cron, and headless skill orchestration** — plus a small set of narrow *agent-Bash* entries that in-session agents and dream workers invoke from a Bash tool mid-flow: `weave start`, `weave extract`, `weave reject`, `weave wrap-finalize`, `weave sync`, `weave hubs apply-linkage`, `weave landing --doc`, `weave judge --rejudge/--drain`, `weave health --json`, `weave learn`, and `weave explain`. Everything else an agent needs goes through `weave_*` MCP tools; everything a human or crontab needs goes through `weave`. Where both surfaces exist for one operation, they are thin wrappers over the same `operations/` function (see "Operations layer" below). The contract is pinned mechanically by `tests/test_surface_contract.py` (schema↔dispatch wiring, doc-referenced subcommands, worker tool allowlists, inventory counts); `_DISPATCH` in `surfaces/cli/__init__.py` is grouped by the same audience labels.

The full inventory — 59 CLI subcommands × 17 MCP tools, with the per-operation audience labels (*agent* / *admin-cron* / *both* / *agent-Bash*) — lives in [docs/CLI-AND-MCP.md §"Surface contract"](docs/CLI-AND-MCP.md#surface-contract--cli--mcp).

## Operations layer

`src/thinkweave/operations/` is the seam between surfaces (CLI, MCP) and the two lower layers: the knowledge layer (`core/`, `retrieval/`, `synthesis/`) and the acquisition layer (`acquisition/` — the discover → drain spine: `acquisition/sources/`, `acquisition/discover/`, `acquisition/importers/`). Note creation, concept queries, hub backfill, etc. are implemented exactly once here, then consumed by both surfaces.

```
surfaces/cli/  surfaces/mcp/         ← thin wrappers (5-10 LOC per handler)
       │             │
       └──────┬──────┘
              ▼
    operations/                      ← pure functions
      notes.py        create / read / update / link / unlink
      search.py       query_fts / query_similar / query_hybrid / query_context / query_prompts
      concepts.py     list / tighten / merge / drift / source_counts / search
      decisions.py    list_by_file / judge_and_writeback
      verdicts.py     System 1 question sets: ask_question_set / record_verdict / record_miss / judge_duplicate; session Ledger; ex_post_pass / sweep / readout; backfill_citations
      queue.py        list_queues / peek / inspect / enqueue (auto-dedup)
      hubs_batch.py   run_hubs_batch — orchestrator over agent_client.batch_completions_sync
      _backfill_route.py  choose_route — picks inline (CC skill) vs batch (wrapper fan-out)
      dream.py        scan + apply for /dream synthesis + hygiene cycle
      wrap.py         /wrap deterministic tail (prune → index → judge → landing → drift)
      rlvr_export.py  decision-context RLVR substrate export
              ▼
   core/, retrieval/, synthesis/  acquisition/   ← knowledge + acquisition layers
```

Dependency rule: operations may import from `core/`, `retrieval/`, `synthesis/`, `acquisition/`, but never from `surfaces/`. CLI and MCP handlers import from operations, not from the knowledge layer directly. So `cmd_add` (CLI) and `weave_create` (MCP) both delegate to `operations.notes.create_note(cfg, …)` — the same call, the same code path.

Operations functions take a `Config` (or `VaultManager` / `Indexer`) plus parameters and return data. They don't `print` and they don't call `sys.exit`. Surfaces own input shape (argparse / JSON) and output shape (text / JSON).

## LLM provider abstraction — `core/agent_client.py` + `core/embedding_provider.py`

Pre-2026-06-06 Thinkweave talked to three providers (OpenAI, Anthropic, Gemini) through three SDKs and four httpx call sites, with provider-specific Batches dances in `operations/hubs_batch.py` and `onboarding/enrich_batch.py`. After the API consolidation refactor (plan: `.claude/plans/go-back-to-the-scalable-firefly.md`):

```
            vault/config/api.yaml
            completion.{provider, model, max_tokens, batch_concurrency}
            embeddings.{provider, model}
            overrides.<op>.{provider, model, ...}
                            │
                            ▼ resolve_for_op() / embeddings_config()
            ┌───────────────┴───────────────┐
            ▼                               ▼
core/agent_client.py            core/embedding_provider.py
(AsyncOpenAI + per-provider     EmbeddingProvider protocol
 base_url for Anthropic /         OpenAI (httpx, default)
 Gemini OpenAI-compat)            SentenceTransformer (local)
                                  LiteLLM passthrough
get_completion / batch_completions     embed(texts) -> vectors
            │                               │
            ▼                               ▼
   Consumers (backfill ops)        Consumers (embedding paths)
   • operations/hubs_batch.py      • core/embeddings.py
   • onboarding/enrich_batch.py    • retrieval/search.py (mode='similar')
   • importers/chatgpt.py          • weave index --embed
   • surfaces/cli/_hubs_link.py
   (news-triage subagent stays on
    CC Task path, not the wrapper)

CARVE-OUT:
   • sources/extractors/gemini_extract.py — podcast audio Files API
     (direct google.genai; no chat-completion shape covers it)
```

Dual-route surfaces (`--via {inline,batch}`) pick between the wrapper (batch) and a CC skill (inline) via `operations/_backfill_route.choose_route`.

A third layer, `core/decision_provider.py`, serves System 1 decision models: `decide(state, questions)` returns one typed answer (`noul` or `choice`, with probabilities) per question. Backends live in `api.yaml::decisions.backends` (machine keys; default Jev via OpenRouter over the `systemone` wire format). Each question set's policy is `[verdicts.<question_set>]` in the rsi-rail `thinkweave/config.toml` (default off): the keys are knobs declared on `core.config.QuestionSet`, so the loader, the rail allowlist and `weave policy inventory` derive them, and the round manifest records the question sets in force. Its state-assembly text is the rail's `thinkweave/questions/<question_set>.toml`, else the packaged default in `operations/questions/` (dec-1c881919). `operations/verdicts.run_question_set` writes every call as a `verdict` event, which the indexer projects into `verdicts` (dec-5db0ba83). The first live question_set is `prompt_gate`: the prompt-submit hook fuses an any-term BM25 arm and the similarity arm by RRF, asks one `noul` per candidate of the top `pool_size`, serves those at or above `accept` within the prompt-time caps, and on an error, a 429 or a missed deadline serves the ungated RRF top and writes a `verdict_miss` event (dec-571afe3a). The second is `ex_post`: Stop closes each turn with a `turn_end` event (sequence, final assistant message, files touched), and `wrap-finalize` reads the session's ledger to ask, per closed turn, whether its work relied on each prompt-gate candidate and on-the-fly note, and once per session the same of startup items; `weave decide sweep` judges sessions no wrap judged and `weave decide readout` reports the verdicts per question set and source (dec-f03fbd3d). The third and fourth share one operation, `operations/verdicts.judge_duplicate`: one `choice` over a subject's nearest neighbours plus `new`, recorded as a session-less verdict (dec-ff8427ce). `acquisition_dedup` runs in `operations/queue.enqueue` for concept-grain source types only: the neighbours are the any-term BM25 top `pool_size` sources for the item's title, and an item judged a duplicate at or above `accept` is not enqueued. `concept_guard` runs behind the ontology gate (`weave_create`, `weave_update`, `weave_extract`): `operations/verdicts.ConceptGuard.gate` owns the split and returns the note's concept frontmatter. It judges each term bound for `proposed_concepts`, once per guard and never a proposed term the note already carries, against the canonical concepts `suggest_similar` finds; at or above `accept` the note carries the canonical concept and `concept_synonyms: {original: canonical}`, below it the term stays proposed with `concept_hints: {term: canonical}`. A failed call, or a choice that was never offered, writes a `verdict_miss` and changes nothing. Two batch question sets run from `weave decide`. `citation` (`operations/verdicts.backfill_citations`, `weave decide backfill-citations [--dry-run]`): for each decision that cites no note id and whose session has `context_served` rows, one `noul` per served note asks whether the reasoning relied on it; notes at or above `accept` are appended to the decision body as a `cites:` line of path links, which the RLVR export's citation join reads, and the index rebuilds once. Each call is a session-less verdict whose `source` is the decision id, so a judged decision is never asked again. `news_triage` (`operations/news_triage.triage`, `weave decide triage`): per queued item one `choice` of keep, keep_unfiled or drop and one `choice` over the active theme ids plus `none`. An item whose top verdict probability falls inside the `escalate` band (default 0.35 to 0.65) goes to the `news-triage-worker` Haiku subagent, as does every item while the question set is off or when its call fails; System 1 decides the rest.

## A note on the importers under `src/thinkweave/acquisition/importers/`

These are **one-shot CLI importers**, not skills. They're called via `weave import <source> <path>` and handle bulk migration from external formats: ChatGPT exports, claude-history databases, Messenger self-exports, plain text files. They live next to the knowledge layer because they speak directly to `VaultManager`, but they're not part of the capability model — a contributor adding a new source type should usually write a skill (procedural markdown) rather than a CLI importer (Python module). The importers exist because some source formats predate the skill model; new work should go through skills.
