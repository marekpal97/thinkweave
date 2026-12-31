# Thinkweave — CLI & MCP reference

The full CLI subcommand reference, the MCP tool surface, the CLI↔MCP surface contract, and the environment variables. Thin operating guide: [CLAUDE.md](../CLAUDE.md). Structural narrative: [ARCHITECTURE.md](../ARCHITECTURE.md).

## Table of contents

- [CLI reference](#cli-reference)
- [MCP tool surface](#mcp-tool-surface)
- [Surface contract — CLI ↔ MCP](#surface-contract--cli--mcp)
- [Environment](#environment)

## CLI reference

The CLI exposes **59 subcommands** total via `_DISPATCH` in `surfaces/cli/__init__.py`. Agents work primarily through MCP tools (see below); the CLI is for setup, admin, and the small set of operations without MCP parity. The console command is `mem` (the Python package is `thinkweave`; the MCP server id is `thinkweave`).

Consolidations to keep in mind: wikilink materialisation lives under `weave index --materialize-links` (was `weave connect`, deleted 2026-05-21); the `weave_concepts*` MCP tools are folded into `weave_concepts(action=...)`; `weave_source_lens` + `weave_decisions_for_file` are folded into `weave_graph(filter=...)`. The Phase-4-C deprecation aliases for both CLI and MCP names were removed 2026-05-21 — call the canonical names.

```
weave init                                    # initialize vault + config/sources.yaml
weave config {show|set-vault PATH}            # inspect/persist user config (vault path);
                                            #   platform-resolved (XDG / %APPDATA%)
weave add --type {note|theme|...} "Title"     # create a note; --frontmatter-json FILE carries lists and texts with commas. A source saved in a session of `weave start` names it (`source_session`)
weave reject <id> --reason "…"                # the owner rejects a note: it stays, marked `review: rejected` with the reason, which saving the same source again prints
weave index [--full] [--embed] [--only-new|--since DATE] [--materialize-links]
                                            # rebuild SQLite index (+ wikilinks).
                                            # --embed --only-new is the keep-warm
                                            # cron path: re-embed only notes whose
                                            # updated_at > last cached embedding.
weave search "q" [--type X] [--concept Y] [--since D] [--until D]  # FTS / similarity / hybrid; both days are included
weave graph <id>                              # local graph
weave context "q" [--type X]                  # 3-layer retrieval (FTS → concept → recency)
weave stats                                   # vault health (deprecated → weave doctor)
weave doctor [--migrate]                      # coherence linter (+ optional data migrations)
weave doctor --mcp [--harness X]              # MCP wiring: registration scopes, launcher probe, venv, rsi-rail links (every profile's links into the policy repo resolve)
                                            # extras; on a native-MCP harness with a legacy
                                            # suppression package (Pi: pi-mcp-adapter) also warns
                                            # that package would replace the built-in client
weave health [--json]                         # jobs/queues/hooks/digest; exit 1 on flag; --json is /brief's contract
weave decide smoke [--backend B] [--model M]  # one end-to-end System 1 decision call: answers, cost, and the verdicts row it projects
weave decide sweep [--project P] [--since D] [--json]  # ex-post judge over every session it has not judged (wrap-finalize runs it per session)
weave decide readout [--project P] [--since D] [--threshold T] [--json]  # per question set and source: counts, served/rejected × used/unused, calibration, miss rate, latency p50/p95, cost
weave decide backfill-citations [--dry-run] [--json]  # per decision that cites no note: which served notes its reasoning relied on, appended as a `cites:` line of path links; --dry-run lists proposals and writes nothing
weave decide triage --source-type S [--limit N]  # stage-1 System 1 triage of a queue's head: JSON {id, verdict, theme_id, probability, reason} per item; `escalate` goes to the Haiku worker (/drain calls this)
weave learn check --note <id>                 # learn-note frontmatter contract; exit 1 on problems
weave learn probe --session <uuid|ses-id> --text "…"  # unanswered question → probe row
weave explain locate --session <uuid|ses-id> --scope session|diff --target <t>  # explain note id a re-run updates, or nothing
weave explain check --note <id>               # explain-note contract; exit 1 on problems
weave backlog [--project X]                   # todo notes + active queue items
weave decisions [--file <path>] [--project X] # decision ledger lookup
weave project {list|show|set-active}          # project registry on the vault
weave concepts {list|merge|hubs|drift|notes|prune}
weave hubs {status|plan|link|repair}          # concept-hub backfill (use `weave drain --target hubs` to execute)
weave themes rebuild-registry                 # rebuild themes.yaml from canonical theme files
weave drain --target hubs --via {inline|batch}  # batch path replaces `weave hubs run`
weave queue {list|inspect|peek|enqueue}       # per-source-type acquisition queues; enqueue <type> --item '<json>' runs the same dedup checks as weave_queue
weave hooks {install|uninstall|status}       # install first fans the configured rsi-rail repo out to every registered profile (skills/ folders into skills_dir, rules/agents + rules/output-styles into the Claude Code folders of those names, rules/RULES.md into instructions_file; linked, or spliced between sentinels when the file holds other content), idempotent
weave landing [--project X] [--doc all]       # regenerate DECISIONS/BACKLOG/STATE/THEMES
weave flow {list|show|run}                    # named workflow pipelines
weave schedule {list|install|uninstall}       # render scheduling.yaml onto the host
                                            # scheduler — crontab on Linux/macOS,
                                            # Windows Task Scheduler (schtasks).
                                            # [--dry-run] [--only j1,j2]
weave skill {list|show <name> [--full]}       # inspect commands/*.md frontmatter; --full prints the whole text. An installed copy holds only `wrap`
weave sources {list|show <slug>}              # inspect source-type registry
weave prune-orphans [--yes]                   # delete abandoned session folders (used by /wrap)
weave session-id                              # print the running harness's session id (its session_id_envs value: CLAUDE_CODE_SESSION_ID / PI_SESSION_ID / CODEX_SESSION_ID); exit 1 empty when headless. /wrap reads it to land on the hook-created note, harness-neutrally (#103)
weave start [--project X] [--harness H] [--model M]  # open a session where no hooks run: sync the vault, build a missing index, print the session id and the startup context the SessionStart hook serves. A vault that cannot sync still gets its session, and the output says why. Joins the session when hooks already record this harness thread. Exits 1 when the rsi-rail repo's thinkweave/weave-version names another commit than the one that runs
weave extract FILE [--session S] [--force]    # weave_extract for an agent without MCP: FILE is a JSON object with summary, insights, decisions; exits 1 when it writes nothing
weave sync                                    # commit the vault, merge the remote's main, index what changed and push; a vault with no remote only commits. A conflict changes neither main nor the files: it pushes the work to a conflict/ branch, lists the files and exits 1. A sync that died is undone by the next one. It stops when the remote's history was rewritten
weave sync setup [--remote URL]               # make the vault a git repository: ignore rules, union merge for the ledger, remote. Commits nothing; names files over GitHub's 100 MB limit
weave wrap-finalize <ses-id> [--project X]    # deterministic tail of /wrap: prompts→verdicts→prune→index→judge→landing→drift→sync (--json for headless; prompts are added only where no hook ran, from the harness's transcript or from --prompts FILE; only a vault in git syncs; --verdicts '<json>' appends the wrap LLM's prompt verdicts — feedback registers + probe labels — as events, #101)
weave seam {surface|commit}                   # memory-seam (CC auto-memory ↔ vault): dirty-diff + write durable map (dream-seam-worker's hands)
weave task {open|close <id>|render <id>|ledger|rounds|record-run <payload.json>|feedback <verdicts-json>}  # dispatch-seam task lifecycle: mint stub + task_open register row (prints the task id), record the boundary close + compile the envelope round, re-emit the dispatch descriptor JSON (#187); ledger lists one session's task boundaries as JSONL — the wrap declaration composer's view of the seam children (#189); record-run lands a devloop run as a route: devloop round on the open task of its issue's nearest epic — the issue itself when it has sub-issues, else its sub-issue parent; `epic_url` only when the lookup fails (#237); `open --asked <text>` records the ask on the stub; close digests the child's transcript (SubagentStop passes the subagent's; for a dispatched session, the transcript its UserPromptSubmit bound when the prompt named the task id) into asked/model/role, did.paths/commits, tool counts, duration and outputs (#238); close also adds every commit on any ref whose `Task: <id>` trailer names the task to did.commits; every round carries the replay pair — `base`, the commit its work started from (the worktree HEAD `open` recorded, the merge base of the branch `record-run` lands, or the HEAD at the session's first prompt, which the hook writes as a `base` event), and a feedback entry's `text`, the whole prompt beside its 120-character `prompt_ref`; every round also carries `manifest` — the policy it ran under: the rsi-rail repo's commit and dirty flag (when `rsi_rail` is configured), the harness id, and the reader versions (thinkweave commit, funloops pin, dev-linked plugin versions, and `project`: the root, commit and dirty flag of the git repo the round ran in) — stamped by the first prompt's hook for a session (beside the `base` event) and by `record-run` for a devloop run; `feedback <verdicts-json>` pins prompt verdicts (the `wrap-finalize --verdicts` shape) to the running session's live buffer mid-session — the entry point `/tweak` calls to pin a correction before the wrap lands it on the round; exit 1 when a verdict matched no prompt; `rounds [--since <n>d|<ISO date>] [--task <tsk-id>] [--path <file>] --json` is the one read across tasks (#391): one JSON object keyed by task id, each task's rounds carrying `manifest`, `feedback` (`register`, `about`, `text`, `prompt_ref`, `ts` — `about` joined from the feedback events of the session chain the round's ref names), `skills` (the chain's Skill rows; a devloop round's stage log), `nudges`, `tool_errors` (the round's own plus those of the per-dispatch tasks its session opened), `outcomes` (`done`, `attempts`, envelope outcomes, devloop `reviews`/`criteria`, the trajectory's judged verdicts), `served`, `decisions` (`id`, `status`, `file_paths`, `applied`) and `gaps` (each join that found nothing to read); a round is dated by the note its ref names; `--path` keeps rounds whose feedback words or decisions' `file_paths` name the file; a per-dispatch task is listed only when `--task` names it; reads the index and event files, writes nothing, adds no table
                                            # the descriptor's `instructions` tells the performer to
                                            # commit with a `Task: <id>` trailer and append one
                                            # envelope row (outputs + summary `outcome`)
                                            # render prints the descriptor plus the task's rounds
                                            # (each round's `base` and feedback `text`); only the
                                            # hook route wraps the descriptor in a
                                            # `thinkweave_task` key for context injection
weave rlvr export [--project] [--since] [--until] [--committed-only]  # JSONL stream of decision-context RLVR rows (decisions + loop trajectories)
weave trajectory judge [--phase both|1|2] [--limit N] [--json]  # deterministic issue-loop trajectory outcome judge (phase-2 dream-outcome-worker rail)
weave steering {evidence [--module PATH] | gate --proposals-json FILE} [--json]  # evidence-gated steering: per-module signals + drop-no-evidence/budget-cap gate the slow loop #61 calls
weave policy inventory {--toml | --json | --check PATH}  # the knob inventory derived from the Config field metadata (read_at per field, dec-db6baaab): --toml renders the rsi-rail thinkweave/config.toml template (serving-chain knobs, commented at their defaults), --json lists every knob, --check exits 1 naming the first line where a file departs from the rendering (its live lines aside)
weave update <note_id> [-f key=val ...]       # frontmatter / body-append for headless flows
weave import {claude-code|codex|claude-history|file|chatgpt|messenger} [path] [--via {inline|batch}]
                                              # --enrich synthesises pending sessions imported by the named source only — no cross-harness draining
                                              # codex: subagent sidecar rollouts (guardian approval judge, spawn_agent workers — session_meta.source carries a `subagent` key) are skipped and counted as skipped_subagent; --include-subagents imports them stamped `codex_subagent: <kind>`
weave intake {enumerate|archive}              # drop-folder helpers for /substack and friends
weave discover [--project X]                  # cross-project research gap analysis
weave show <id>                               # render a single note
weave link <src_id> <tgt_id> [--type X]       # add typed edge
weave install [--vault PATH] [--yes]          # register MCP server in ~/.claude.json
weave dev-link                                # clone-dev flagless plugin loading via a ~/.claude/skills/ symlink (@skills-dir); the single Claude Code route on a dev machine — rejects the checkout's .mcp.json (disabledMcpjsonServers) and removes bare-name .claude/commands links (#254)
weave dev-unlink                              # remove the dev-link symlink and re-approve the checkout's .mcp.json
weave mcp                                     # invoke the MCP server (used by ~/.claude.json)
```

**Agents shouldn't run** `weave doctor`, `weave stats`, `weave flow`, `weave intake`, `weave import`, `weave prune-orphans`, `weave install`, `weave mcp`, `weave init`, `weave config`, `weave hooks`, `weave schedule` directly — they belong in cron flows or interactive admin. There is no MCP parity for these subcommands.

### Scheduled jobs and a vault in git

A job that writes to a vault in git runs `weave sync` before and after its work. A headless run may fire no SessionStart hook, so nothing else pulls for it. In a crontab line:

```
0 3 * * *  weave sync; claude -p /dream; weave sync
```

Use `;`, not `&&`: the job then also runs when the remote cannot be reached, and the next sync sends its work. A `command` in `scheduling.yaml` holds one command only. Put the three in a script and name the script there, with `runner: direct`. Write the harness flags for unattended use into the script, because `weave schedule` adds them only to a harness command. A job and a session can sync at the same moment: the second one waits for the first.

## MCP tool surface

The MCP server (id `thinkweave`, so tools are addressed `mcp__thinkweave__weave_*` and the short names stay `weave_*`) exposes 17 tools:

`weave_search`, `weave_create`, `weave_read`, `weave_update`, `weave_link`, `weave_unlink`, `weave_context`, `weave_graph` (filter-dispatched), `weave_concepts` (action-dispatched), `weave_extract`, `weave_judge`, `weave_landing`, `weave_timeline`, `weave_project_snapshot`, `weave_queue`, `weave_sources_config`, `weave_prompts`.

## Surface contract — CLI ↔ MCP

The boundary principle: **MCP tools are the agent operation surface; the CLI is for admin, cron, and headless skill orchestration** — plus a small set of narrow *agent-Bash* entries that in-session agents and dream workers invoke from a Bash tool mid-flow: `weave start`, `weave extract`, `weave reject`, `weave wrap-finalize`, `weave sync`, `weave session-id` (the harness-neutral session-id resolver `/wrap` reads, #103), `weave hubs apply-linkage`, `weave landing --doc`, `weave judge --rejudge/--drain`, `weave learn` (the `/learn` rail, #171), `weave explain` (the `/explain` rail), and `weave health --json`. Everything else an agent needs goes through `weave_*` MCP tools; everything a human or crontab needs goes through `mem`. Where both surfaces exist for one operation, they are thin wrappers over the same `operations/` function (see [ARCHITECTURE.md §"Operations layer"](../ARCHITECTURE.md#operations-layer)). The contract is pinned mechanically by `tests/test_surface_contract.py` (schema↔dispatch wiring, doc-referenced subcommands, worker tool allowlists, inventory counts); `_DISPATCH` in `surfaces/cli/__init__.py` is grouped by the same audience labels.

Full inventory — 59 CLI subcommands × 17 MCP tools (audience: *agent* = MCP-only, *admin-cron* = CLI-only, *both* = paired surfaces; *agent-Bash* marks the CLI carve-outs):

| Operation | CLI subcommand | MCP tool | Audience |
|---|---|---|---|
| Search (FTS / similar / hybrid) | `weave search` | `weave_search` | both (CLI = retrieval debug) |
| Budgeted context blob | `weave context` | `weave_context` | both (CLI = retrieval debug) |
| Graph walk (filter-dispatched) | `weave graph` | `weave_graph` | both (CLI = retrieval debug) |
| Read one note | `weave show` | `weave_read` | both (CLI = retrieval debug) |
| Timeline window | `weave timeline` | `weave_timeline` | both (CLI = retrieval debug) |
| Project snapshot | `weave project-snapshot` | `weave_project_snapshot` | both (CLI = retrieval debug) |
| Prompt / probe surfacing | `weave prompts` | `weave_prompts` | both (CLI = retrieval debug) |
| Create note | `weave add` | `weave_create` | both (CLI = headless flows) |
| Update note | `weave update` | `weave_update` | both (CLI = headless flows) |
| Add typed edge | `weave link` | `weave_link` | both (CLI = headless flows) |
| Remove typed edge | `weave unlink` | `weave_unlink` | both (CLI = headless flows) |
| Concept ops (action-dispatched) | `weave concepts` | `weave_concepts` | both (CLI = hygiene orchestration) |
| Session extraction | `weave extract` | `weave_extract` | both — the CLI form is **agent-Bash** |
| Owner's rejection of a note | `weave reject` | — | **agent-Bash** |
| Decision / prediction judging | `weave judge` | `weave_judge` | both — `--rejudge/--drain` is **agent-Bash** |
| Landing docs regeneration | `weave landing` | `weave_landing` | both — `--doc` is **agent-Bash** |
| Acquisition-queue inspection | `weave queue` | `weave_queue` | both |
| Source-type registry | `weave sources` | `weave_sources_config` | both |
| /wrap deterministic tail | `weave wrap-finalize` | — | **agent-Bash** |
| Harness session-id resolver | `weave session-id` | — | **agent-Bash** |
| Open a session without hooks | `weave start` | — | **agent-Bash** |
| Vault git setup / sync | `weave sync` | — | **agent-Bash** — `setup` is admin-cron |
| Hub backfill / linkage | `weave hubs` | — | admin-cron — `apply-linkage` is **agent-Bash** |
| Decision ledger lookup | `weave decisions` | — | admin-cron |
| Todo backlog | `weave backlog` | — | admin-cron |
| SQLite index rebuild | `weave index` | — | admin-cron |
| Importers (claude-code / codex / chatgpt / …) | `weave import` | — | admin-cron |
| Vault health | `weave stats` | — | admin-cron |
| Coherence linter | `weave doctor` | — | admin-cron |
| System health (jobs / queues / hooks / digest) | `weave health` | — | admin-cron — `--json` is **agent-Bash** (`/brief`) |
| System 1 question sets (smoke / ex-post sweep / readout / citation backfill / triage) | `weave decide` | — | admin-cron |
| `/learn` rail (check / probe) | `weave learn` | — | agent-Bash (`/learn`); retrieval is the skill's job, its MCP calls land in context_served on their own (dec-696bacfb) |
| `/explain` rail (locate / check) | `weave explain` | — | agent-Bash (`/explain`); `locate` is the re-run lookup by (session, scope, target), `check` the explain-note contract |
| Named workflow pipelines | `weave flow` | — | admin-cron |
| Host scheduler render | `weave schedule` | — | admin-cron |
| Hook install / status | `weave hooks` | — | admin-cron |
| Vault init | `weave init` | — | admin-cron |
| User config (vault path) | `weave config` | — | admin-cron |
| MCP server registration | `weave install` / `weave uninstall` | — | admin-cron |
| Hook pause toggle | `weave pause` / `weave resume` | — | admin-cron |
| MCP server entry point | `weave mcp` | — | admin-cron (infrastructure) |
| Drop-folder intake helpers | `weave intake` | — | admin-cron |
| Skill registry inspection | `weave skill` | — | admin-cron |
| Queue drain (consumer rail) | `weave drain` | — | admin-cron (orchestration) |
| Discovery strategies (producer rail) | `weave discover` | — | admin-cron (orchestration) |
| Dream scan / apply | `weave dream` | — | admin-cron (orchestration) |
| Themes registry rebuild | `weave themes` | — | admin-cron |
| Project registry | `weave project` | — | admin-cron |
| Orphan session pruning | `weave prune-orphans` | — | admin-cron |
| RLVR substrate export | `weave rlvr` | — | admin-cron |
| Loop trajectory outcome judge | `weave trajectory` | — | admin-cron (dream-outcome-worker rail) |
| Evidence-gated steering gate | `weave steering` | — | admin-cron (slow-loop #61 proposal gate) |
| Knob inventory (rail template) | `weave policy` | — | admin-cron (regenerates and checks the rsi-rail template) |

## Environment

- `THINKWEAVE_VAULT` — vault root (default `~/vault`). The legacy `PERSONAL_MEM_VAULT` is honored as a migration fallback.
- `THINKWEAVE_PROJECT` — default project name. The legacy `PERSONAL_MEM_PROJECT` is honored as a migration fallback.
- `THINKWEAVE_WEAVE_DIR` — relocate the derived-state directory (`index.db`, `embeddings.db`, `buffer/`, logs — everything normally under `vault_root/.weave`) to a different path, independent of `vault_root`. The vault markdown must stay wherever Obsidian points at it, but this directory is derived/rebuildable, so pointing it at fast local disk helps when the vault lives on slow, remote, or virtualized storage (a Windows drive crossed from WSL2, a NAS, a Dropbox mount). `~` is expanded; a relative path resolves against `vault_root`. Same knob is settable as a `weave_dir` key in the user-scope `~/.config/thinkweave/config.toml` (this machine) or in `vault/config/config.toml` (every clone of the vault); the env var wins, then the user-scope file. See the "User configuration layout" section of [ARCHITECTURE.md](../ARCHITECTURE.md).
- `THINKWEAVE_RSI_RAIL` — path to the user's `rsi-rail` policy repo. Its `thinkweave/config.toml` merges over `vault/config/config.toml` (repo wins on a shared key; the vault fills the rest; `vault_root` is never read from it). Same knob is settable as the `rsi_rail` key in the user-scope `~/.config/thinkweave/config.toml`; this env var wins when both are set. Unset means no change. See the `rsi-rail` tier under "User configuration layout" in [ARCHITECTURE.md](../ARCHITECTURE.md).
- `THINKWEAVE_SESSION` — the session that `weave search`, `show`, `context`, `graph`, `add` and `extract` work in; `--session` wins over it. Unset, they use the running harness's session, then the one session that `weave start` opened on this machine and that was used in the last 24 hours. With several open, `add` and `extract` stop and ask; the reads answer, warn that they are not logged, and log nothing. A product started inside a session with hooks counts as a second one. With none open they log nothing.
- `OPENAI_API_KEY` — required by embeddings (`weave index --embed`), the ChatGPT importer, and the hub batch backfill (`weave hubs link --via batch`).

For a dev-link upgrade, close every Claude Code session, run `git pull`, `uv sync --extra all` and `uv run weave dev-link`, then reopen. Runtime MCP/hook launchers use `--no-sync` by design. Only the alternative machine-scope hook route also needs `uv run weave hooks install --scope user`.

On a dev-link machine the plugin is the **only** Claude Code route (#254): its tools are `mcp__plugin_thinkweave_thinkweave__weave_*` and its commands `/thinkweave:*`. `weave dev-link` rejects the committed `.mcp.json` for the checkout (`disabledMcpjsonServers` in `.claude/settings.local.json`, machine-local) and removes bare-name `.claude/commands/<name>.md → ../../commands/<name>.md` links; `weave dev-unlink` re-approves the file. `.mcp.json` itself stays committed for Pi (native), Codex (trusted project) and as the launch reference. `weave doctor --mcp` fails `registration scopes` when a plugin manifest and a bare-name scope both register the server, and `skill routes` when bare-name links or a top-level `skills/` sit beside the plugin.
