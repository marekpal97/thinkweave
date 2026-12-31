#!/usr/bin/env bash
# The task-360 driver: real interactive sessions in a throwaway sandbox repo,
# run through herdr. Every session's hooks, MCP server and CLI calls see
# THINKWEAVE_VAULT set to a throwaway vault, so the live vault is never touched.
# Codex and pi run from per-run homes built off this checkout, so a run changes
# nothing under ~/.codex or ~/.pi and shares no Codex app-server daemon.
#
#   drive.sh setup             fresh sandbox repo, throwaway vault, herdr workspace
#   drive.sh run S2            run S2, its prerequisites first (setup when none)
#   drive.sh check [S2 ...]    the oracle's verdicts over the throwaway index
#   drive.sh finish            close the workspace and every pane in it
#
# The verbs scenarios are built from:
#   start <label> <claude|codex|pi>   split a pane and start a session in it
#   say <label> <prompt>              hand over the prompt as a file, wait for the turn
#   settle <label>                    wait until idle with no shell still running
#   wrap <label>                      settle, run the harness's wrap skill, settle
#   stop <label>                      settle, then exit the session; the pane stays
#   screen <label> [lines]            the session's recent terminal text
#
# No session starts with a permission-bypass flag: the sandbox's own project
# settings grant what the scenarios need (see RUNBOOK.md for the harness that
# cannot, and the step a human runs there).

set -uo pipefail

HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$HERE/../.." && pwd)
ROOT=${TASK360_ROOT:-$HOME/.local/state/task360}
STATE=$ROOT/state.json
SANDBOX=$ROOT/sandbox
VAULT=$ROOT/vault
HOMES=$ROOT/home
PROJECT=task360_sandbox
REPO=task360/sandbox
TIMEOUT_MS=${TIMEOUT_MS:-1200000}   # 20 minutes per wait
PI_MODEL=${PI_MODEL:-openrouter/deepseek/deepseek-v4-flash}   # S24's OpenRouter model
TREE=marekpal97/thinkweave   # the mini run's refs: the real #184 → #243 → #256, read only

declare -A HOME_VAR=([codex]=CODEX_HOME [pi]=PI_CODING_AGENT_DIR)
declare -A WRAP=([claude]="/wrap" [codex]='$thinkweave-wrap' [pi]="/skill:wrap")
# Keys that end a session at an empty input; a slash command sent as a prompt
# reaches the model, not the harness. A spare press would exit the pane's shell.
declare -A EXIT=([claude]="ctrl+d ctrl+d" [codex]="ctrl+d" [pi]="ctrl+d")

# Each scenario's prerequisites: the scenarios whose state it builds on.
# S24 runs the whole mini run, S23 before S21: S23 continues the task S21 closes.
declare -A NEEDS=(
  [S0]="" [S1]=S0 [S2]=S1 [S3]=S2 [S4]=S3 [S5]=S4 [S6]=S5 [S7]=S0 [S8]=S1
  [S9]=S1 [S10]=S9 [S11]=S10 [S12]=S7 [S13]=S7 [S14]=S7 [S15]=S7
  [S20]="" [S21]=S20 [S22]="" [S23]="S20 S22" [S24]="S23 S21"
)

# ---------------------------------------------------------------------------
# Scenarios

scenario_S0() { start S0 claude && say S0 "$(prompt S0)" && stop S0; }
scenario_S1() { _solo S1; }
scenario_S2() { _solo S2; }

scenario_S3() {  # two background helpers that outlive the parent's turn
  start S3 claude && say S3 "$(prompt S3.1)" || return 1
  helpers_closed S3 2 && settle S3 && say S3 "$(prompt S3.2)" && wrap S3 && stop S3
}

scenario_S4() { _solo S4; }

scenario_S5() {
  _worker S5 claude 1 "greet --banner" \
    "Add a '--banner' flag to dogfood greet that prints a line of = above the greeting."
}

scenario_S6() {  # a correction mid-session, then late feedback as a note
  start S6 claude && say S6 "$(prompt S6.1)" && say S6 "$(prompt S6.2)" \
    && wrap S6 && stop S6 || return 1
  local task; task=$(_work_task 1)
  (cd "$SANDBOX" && _weave add "Review of #1" --project "$PROJECT" \
    -f "feedback_for=[\"$task\"]" -b "$(prompt S6.feedback)")
}

scenario_S7() { _solo S7; }

scenario_S8() {  # the devloop route: a trajectory payload lands as a round
  local payload=$ROOT/s8-payload.json id
  sed "s#__REPO__#$REPO#g" "$HERE/s8-payload.json" >"$payload"
  local -a fm
  mapfile -t fm < <(jq -r '.frontmatter | to_entries[]
    | "-f", "\(.key)=\(if (.value|type)=="string" then .value else (.value|tojson) end)"' "$payload")
  id=$(cd "$SANDBOX" && _weave add "loop trajectory #1: greet CLI" --project "$PROJECT" \
    --tags loop-run "${fm[@]}" -f 'concepts=["task-trajectory","agentic-development"]' \
    | grep -o '\[[^]]*\]' | tr -d '[]')
  (cd "$SANDBOX" && _weave task record-run "$payload" --trajectory "$id" --project "$PROJECT")
}

scenario_S9() {  # a second wrap must change nothing
  start S9 claude && say S9 "$(prompt S9)" && wrap S9 || return 1
  # Captured before writing: the snapshot itself reads s9-before.json.
  local before
  before=$(oracle snapshot | jq --arg r "github:$REPO#1" \
    '[.tasks[] | select(.grain=="work" and .asked==$r)][0]') || return 1
  printf '%s\n' "$before" >"$ROOT/s9-before.json"
  wrap S9 && stop S9
}

scenario_S10() { _solo S10; }
scenario_S11() { :; }  # read-back only: the checkpoint is the scenario
scenario_S12() { _solo S12 codex; }

scenario_S13() {
  _worker S13 codex 3 "version --pretty" "Add --pretty to 'dogfood version --json'."
}

scenario_S14() {
  _worker S14 pi 3 "version --indent" "Add --indent N to 'dogfood version --json'."
}

scenario_S15() { _solo S15 codex; }

# The mini run: the epic's routing through real harnesses, on the real tracker tree.
scenario_S20() { _solo S20; }

scenario_S21() {  # #243 done; a seeded #184 task shows that done reaches no further
  (cd "$SANDBOX" && _weave task open --grain work --title "epic 184" --asked "$TREE#184" \
    --session task360-seed >/dev/null) && _solo S21
}

scenario_S22() {  # left running: S23 re-wraps this same session
  start S22 claude && say S22 "$(prompt S22)" && wrap S22 || return 1
  # The wrap's report lives on its screen; the same command over the same session reprints it.
  local ses; ses=$(oracle snapshot | jq -r '.sessions.S22.id // empty')
  [ -n "$ses" ] || { echo "S22: no session note in the index" >&2; return 1; }
  (cd "$SANDBOX" && _weave wrap-finalize "$ses" --no-prune) >"$ROOT/s22-wrap.txt" 2>&1
  return 0  # a non-zero exit is part of the report the S22 check reads
}

scenario_S23() {  # S22's session again: a re-wrap continuing the S20 task
  local task; task=$(_work_task "$TREE#243")
  [ -n "$task" ] || { echo "S23: no work task for $TREE#243" >&2; return 1; }
  _state "s['labels']['S23'] = dict(s['labels']['S22'])"
  say S23 "$(TASK=$task envsubst '${TASK}' <"$HERE/prompts/S23.txt")" && wrap S23 && stop S23
}

scenario_S24() {
  start S24 pi --model "$PI_MODEL" && note S24 want_model "$PI_MODEL" \
    && say S24 "$(prompt S24)" && wrap S24 && stop S24
}

_solo() {  # _solo <label> [harness]: one prompt, a wrap, a stop
  start "$1" "${2:-claude}" && say "$1" "$(prompt "$1")" && wrap "$1" && stop "$1"
}

_worker() {  # _worker <label> <worker kind> <ticket> <title> <work>
  local label=$1
  start "$label" claude || return 1
  say "$label" "$(TICKET=$3 TITLE=$4 WORK=$5 KIND=$2 WORKER="$(_name "$label")w" \
    envsubst '${TICKET} ${TITLE} ${WORK} ${KIND} ${WORKER}' <"$HERE/prompts/worker.txt")" \
    || return 1
  # Read from the index, not the screen: a TUI on the alternate screen keeps no scrollback.
  local task; task=$(_dispatch_task "$3" "$4")
  [ -n "$task" ] || { echo "$label: the session opened no dispatch task for #$3" >&2; return 1; }
  note "$label" task_id "$task"
  wrap "$label" && stop "$label"
}

# ---------------------------------------------------------------------------
# Run, check, setup, finish

run() {  # run <label>: prerequisites first, each once per setup
  local label=${1:?run <label>} need
  [ -n "${NEEDS[$label]+x}" ] || { echo "unknown scenario $label" >&2; return 2; }
  [ -f "$STATE" ] || setup || return 1
  [ "$(_get "labels.$label.done")" = true ] && return 0
  for need in ${NEEDS[$label]}; do run "$need" || return 1; done
  echo "== $label"
  "scenario_$label" || { echo "$label: scenario failed; panes stay open for a look" >&2; return 1; }
  _state "s['labels'].setdefault('$label', {})['done'] = True"
  # A later scenario's wrap may prune this one's notes: score the state it ended on.
  oracle freeze "$label" && check "$label" || true
}

check() { oracle check "$@"; }

oracle() { uv run --project "$REPO_ROOT" --no-sync python "$HERE/oracle.py" --root "$ROOT" "$@"; }

setup() {  # a fresh sandbox repo and an empty throwaway vault, in a new workspace
  if [ -e "$ROOT" ] && [ ! -f "$STATE" ] && [ -n "$(ls -A "$ROOT")" ]; then
    echo "refusing to wipe $ROOT: it is not a task-360 run root" >&2; return 1
  fi
  finish 2>/dev/null
  rm -rf "$ROOT" && mkdir -p "$ROOT" "$VAULT"
  cp -r "$HERE/sandbox" "$SANDBOX" && mv "$SANDBOX/gitignore" "$SANDBOX/.gitignore"
  git -C "$SANDBOX" init -q -b main
  git -C "$SANDBOX" remote add origin "git@github.com:$REPO.git"
  git -C "$SANDBOX" add -A && git -C "$SANDBOX" commit -q -m scaffold
  local live
  live=$(env -u THINKWEAVE_VAULT -u THINKWEAVE_WEAVE_DIR \
    uv run --project "$REPO_ROOT" --no-sync weave config show | sed -n 's/^vault_root: //p')
  _weave init >/dev/null
  # The live ontology, read-only, so concept gating behaves as it does live.
  cp "$live/config/ontology.yaml" "$live/config/concept_aliases.yaml" "$VAULT/config/"
  _homes || return 1
  _state "s.update(root='$ROOT', sandbox='$SANDBOX', vault='$VAULT', live_vault='$live',
    project='$PROJECT', repo='$REPO')"
  _workspace task360 || return 1
  echo "task360: sandbox $SANDBOX, throwaway vault $VAULT"
}

finish() {  # close the run's workspace and stop its Codex daemon; the run root stays
  local ws; ws=$(_get workspace)
  [ -n "$ws" ] && herdr workspace close "$ws" >/dev/null && echo "task360: closed workspace $ws"
  if [ -d "$HOMES/codex/app-server-daemon" ]; then
    CODEX_HOME=$HOMES/codex codex app-server daemon stop >/dev/null 2>&1 \
      && echo "task360: stopped the run's Codex daemon"
  fi
  return 0
}

# ---------------------------------------------------------------------------
# Session verbs

start() {  # start <label> <claude|codex|pi> [harness args ...]
  local label=$1 kind=$2 name out pane from dir args=()
  [ $# -gt 2 ] && args=(-- "${@:3}")
  name=$(_name "$label")
  from=$(_get last_pane); dir=down
  [ -z "$from" ] && { from=$(_get root_pane); dir=right; }
  _pane_env
  out=$(herdr pane split --pane "$from" --direction "$dir" --cwd "$SANDBOX" "${PANE_ENV[@]}") \
    || return 1
  pane=$(jq -r .result.pane.pane_id <<<"$out")
  _state "s['last_pane'] = '$pane'
s['labels'].setdefault('$label', {}).update(harness='$kind', name='$name', pane='$pane')"
  if ! herdr agent start "$name" --kind "$kind" --pane "$pane" --timeout 60000 "${args[@]}" \
    >/dev/null 2>&1; then
    _answer_trust "$label" || { echo "$label: start failed"; screen "$label" 40; return 1; }
  fi
  _steady "$label"
  echo "$label: $kind started in workspace $(_get workspace), pane $pane"
}

say() {  # say <label> <prompt>: the model reads the prompt from a file, so the
  # message it gets is typed by the user, not a paste it may treat as data
  local file
  file=$ROOT/prompts/$1-$(date +%s%N).txt
  mkdir -p "$ROOT/prompts" && printf '%s\n' "$2" >"$file"
  _send "$1" "Read the file $file and do what it asks."
}

_send() {  # _send <label> <text>: type text as the user's prompt, wait for the turn
  local name out; name=$(_name "$1")
  out=$(herdr agent prompt "$name" "$2" --wait --timeout "$TIMEOUT_MS" 2>&1)
  if grep -q agent_prompt_stalled <<<"$out"; then
    # An autocomplete popup (Codex `$skill`) swallowed the submit; submit again.
    herdr agent send-keys "$name" enter >/dev/null
    out=$(herdr agent wait "$name" --timeout "$TIMEOUT_MS" 2>&1)
  fi
  while [ "$(jq -r '.result.agent.agent_status // empty' <<<"$out" 2>/dev/null)" = blocked ]; do
    echo "HUMAN STEP: $1 is blocked on an approval in pane $(_get "labels.$1.pane")" \
      "(workspace $(_get workspace)); answer it there." >&2
    out=$(herdr agent wait "$name" --until idle --until done --timeout "$TIMEOUT_MS" 2>&1)
  done
  jq -c '.result.agent.agent_status // .error // .' <<<"$out" 2>/dev/null || echo "$out"
  _rekey "$1"
}

settle() {  # settle <label>: idle, and no shell left running under the agent
  local name pid deadline=$((SECONDS + TIMEOUT_MS / 1000))
  name=$(_name "$1")
  pid=$(herdr pane process-info --pane "$(_get "labels.$1.pane")" \
    | jq -r .result.process_info.foreground_process_group_id)
  while [ "$SECONDS" -lt "$deadline" ]; do
    herdr agent wait "$name" --until idle --until done --timeout "$TIMEOUT_MS" >/dev/null 2>&1
    if [ "$(_shells "$pid")" -eq 0 ]; then
      sleep 5  # a finished background shell may re-invoke the agent
      [ "$(_shells "$pid")" -eq 0 ] && [ "$(_status "$name")" != working ] && return 0
    fi
    sleep 5
  done
  echo "$1: still busy after ${TIMEOUT_MS}ms" >&2
  return 1
}

helpers_closed() {  # helpers_closed <label> <n>: n helpers opened and every one closed,
  # read from the session's register; a status wait misses helpers that finish fast
  local log deadline=$((SECONDS + TIMEOUT_MS / 1000))
  log=$VAULT/.weave/buffer/$(_get "labels.$1.session").jsonl
  while [ "$SECONDS" -lt "$deadline" ]; do
    [ -f "$log" ] && jq -se --argjson n "$2" '
      [.[] | select(.type == "task_open" and .grain != "work") | .task_id] as $o
      | [.[] | select(.type == "task_close") | .task_id] as $c
      | ($o | length) >= $n and ($o - $c | length) == 0' "$log" >/dev/null && return 0
    sleep 10
  done
  echo "$1: $2 helpers not all closed after ${TIMEOUT_MS}ms" >&2
  return 1
}

wrap() {  # wrap <label>
  settle "$1" && _send "$1" "${WRAP[$(_get "labels.$1.harness")]}" && settle "$1"
}

stop() {  # stop <label>: the session exits, its pane stays open until finish
  settle "$1" || return 1
  # shellcheck disable=SC2086
  herdr agent send-keys "$(_name "$1")" ${EXIT[$(_get "labels.$1.harness")]} >/dev/null
  echo "$1: session ended; pane $(_get "labels.$1.pane") stays open"
}

screen() {  # screen <label> [lines]: the pane's text, also after the session ended
  herdr pane read "$(_get "labels.$1.pane")" --source recent-unwrapped --lines "${2:-60}"
}

note() {  # note <label> <key> <value>: record a fact a check needs
  _state "s['labels'].setdefault('$1', {})['$2'] = '$3'"
}

prompt() { cat "$HERE/prompts/$1.txt"; }

# ---------------------------------------------------------------------------
# Plumbing

_workspace() {  # _workspace <label>: open the herdr workspace that holds the run's sessions
  local out ws pane
  _pane_env
  out=$(herdr workspace create --cwd "$SANDBOX" --label "$1" --no-focus "${PANE_ENV[@]}") \
    || return 1
  ws=$(jq -r .result.workspace.workspace_id <<<"$out")
  pane=$(jq -r .result.root_pane.pane_id <<<"$out")
  _state "s.update(workspace='$ws', root_pane='$pane', last_pane='', labels={})"
  echo "$1: herdr workspace '$ws' (label $1) holds every session; root pane $pane"
}

_name() {  # the herdr agent name: unique per run, since herdr keeps names after exit;
  # a label that resumes another label's session keeps that session's name
  local kept; kept=$(_get "labels.$1.name")
  [ -n "$kept" ] && { echo "$kept"; return; }
  echo "t360-$(_get workspace | tr -d :)-$1" | tr '[:upper:]' '[:lower:]'
}

_status() { herdr agent get "$1" | jq -r '.result.agent.agent_status // empty'; }

_rekey() {  # record the harness session id once herdr reports it
  local key
  key=$(herdr agent get "$(_name "$1")" | jq -r '.result.agent.agent_session.value // empty')
  [ -n "$key" ] && [ "$key" != "$(_get "labels.$1.session")" ] || return 0
  note "$1" session "$key" && echo "$1: session $key"
}

_answer_trust() {  # answer a harness's one-time folder-trust dialog, then wait for ready
  local name text; name=$(_name "$1")
  text=$(screen "$1" 40)
  grep -qi trust <<<"$text" || return 1
  # Whether changed hooks may run is the user's decision, never the driver's.
  grep -qiE 'hooks? need' <<<"$text" && return 1
  # shellcheck disable=SC2046
  herdr agent send-keys "$name" $(_trust_keys <<<"$text") >/dev/null
  herdr agent wait "$name" --until idle --timeout 120000 >/dev/null
}

_trust_keys() {  # the keys that move a menu cursor (❯ or ›) onto its "Yes" option and confirm
  awk '/^ *[❯›]? *([0-9]+\. |(Yes|No)([ ,]|$))/ {
      n++; if ($0 ~ /[❯›]/) cur = n; if (!yes && $0 ~ /Yes/) yes = n }
    END {
      d = (yes && cur) ? yes - cur : 0
      for (; d > 0; d--) printf "down "
      for (; d < 0; d++) printf "up "
      print "enter"
    }'
}

_steady() {  # wait until the pane stops changing: herdr reports ready while a
  # harness still initialises, and a prompt pasted then is silently dropped
  local prev="" cur i
  for ((i = 0; i < 30; i++)); do
    cur=$(herdr pane read "$(_get "labels.$1.pane")" --source visible)
    [ "$cur" = "$prev" ] && return 0
    prev=$cur; sleep 3
  done
}

_shells() {  # count shell commands still running anywhere under process $1
  ps -eo pid=,ppid=,args= | awk -v root="$1" '
    { pid = $1; par[pid] = $2; sub(/^ *[0-9]+ +[0-9]+ +/, ""); cmd[pid] = $0 }
    END {
      n = 0
      for (p in par) {
        if (cmd[p] !~ /^(\/usr)?(\/bin\/)?(ba|z)?sh -l?c/ || cmd[p] ~ /mcp/) continue
        for (q = par[p]; q > 1; q = par[q]) if (q == root) { n++; break }
      }
      print n
    }'
}

_work_task() {  # the work task for ticket n (or an owner/repo#n ref), by tracker ref
  local ref=github:$REPO#$1
  [[ $1 == */*#* ]] && ref=github:$1
  oracle snapshot | jq -r --arg r "$ref" \
    '.tasks | to_entries[] | select(.value.grain=="work" and .value.asked==$r) | .key' | head -1
}

_dispatch_task() {  # _dispatch_task <ticket> <title>: the per-dispatch task a worker scenario opened
  oracle snapshot | jq -r --arg r "github:$REPO#$1" --arg t "$2" \
    '.tasks | to_entries[] | select(.value.grain=="per-dispatch" and .value.asked==$r
      and .value.title==$t) | .key' | head -1
}

_pane_env() {  # PANE_ENV: the throwaway vault, this checkout's code, and each harness
  # home that holds a login; without one that harness runs from the user's home
  PANE_ENV=(--env THINKWEAVE_VAULT="$VAULT" --env THINKWEAVE_PROJECT="$PROJECT"
    --env PYTHONPATH="$REPO_ROOT/src")
  local kind
  for kind in codex pi; do
    if [ -f "$HOMES/$kind/auth.json" ]; then
      PANE_ENV+=(--env "${HOME_VAR[$kind]}=$HOMES/$kind")
    else
      echo "task360: no login in $HOMES/$kind; $kind panes use your own home (RUNBOOK.md)" >&2
    fi
  done
}

_homes() {  # per-run Codex and pi homes, wired to this checkout and the throwaway vault
  local log=$HOMES/install.log kind
  mkdir -p "$HOMES/codex/skills" "$HOMES/pi" || return 1
  ln -s "$REPO_ROOT"/skills/thinkweave-* "$HOMES/codex/skills/"
  (
    cd "$SANDBOX" || exit 1
    for kind in codex pi; do
      export "${HOME_VAR[$kind]}=$HOMES/$kind"
      _weave install --harness "$kind" --vault "$VAULT" --yes \
        && _weave hooks install --harness "$kind" --scope user \
        && herdr integration install "$kind" || exit 1
    done
    pi install npm:pi-mcp-adapter
  ) >"$log" 2>&1 || { echo "task360: building the harness homes failed; see $log" >&2; return 1; }
}

_weave() {  # the weave CLI, always against the throwaway vault
  THINKWEAVE_VAULT=$VAULT THINKWEAVE_PROJECT=$PROJECT uv run --project "$REPO_ROOT" --no-sync weave "$@"
}

_get() {  # _get <dotted.path> from the run state ("" when absent)
  [ -f "$STATE" ] || return 0
  jq -r --arg p "$1" 'getpath($p | split(".")) // empty' "$STATE"
}

_state() {  # _state <python statements over s, the state dict>
  mkdir -p "$ROOT"
  python3 - "$STATE" "$1" <<'EOF'
import json, sys, pathlib
p = pathlib.Path(sys.argv[1])
s = json.loads(p.read_text()) if p.exists() else {"labels": {}}
exec(sys.argv[2])
p.write_text(json.dumps(s, indent=1))
EOF
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  cmd=${1:?usage: drive.sh setup|run|check|finish|<verb> ...}; shift; "$cmd" "$@"
fi
