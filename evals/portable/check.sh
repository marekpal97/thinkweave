#!/usr/bin/env bash
# The full check of a vault that several machines share: an empty container and
# this machine work on one throwaway vault at the same time, then each local
# harness completes a session on it. Nothing here may be lost, and nothing may
# reach the vault you really use.
#
#   check.sh container    a scripted session in the container, one with hooks here
#   check.sh agent        the same with Claude Code in the container. For a person
#                         at a terminal: it asks for a token (`claude setup-token`)
#   check.sh harnesses [claude codex pi opencode]
#                         one session in each harness on this machine, through herdr
#
# Set for every mode:
#   HOME_REPO    a repo that holds setup.sh and thinkweave/weave-version
# Set for `harnesses` (it needs a running herdr):
#   LIVE_VAULT, LIVE_WEAVE    the real vault and weave folder, which must stay as
#                             they are. They are read after the run, never written
#   CODEX_MODEL  optional, when Codex's configured model does not run
#   CODEX_HOOKS=off    optional: Codex works without hooks and MCP, as worker.md in
#                      the home repo says. For a Codex that has not trusted its hooks
#
# Every line of the result starts with PASS or FAIL, and any FAIL makes the exit
# code 1. The run folder stays for a look; the container and its image do not.
# The harnesses use their own logins where they are; no login is copied.

set -uo pipefail

CHECK_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
ROOT=${CHECK_ROOT:-$(mktemp -d "${TMPDIR:-/tmp}/weave-check.XXXXXX")}
TASK360_ROOT=$ROOT
# shellcheck source=../task360/drive.sh
. "$CHECK_DIR/../task360/drive.sh"   # the herdr verbs, and REPO_ROOT

REMOTE=$ROOT/srv/vault.git
VAULT=$ROOT/laptop/vault
SANDBOX=$ROOT/laptop/project
PROJECT=portable_check
CONTAINER=weave-check-$$
ASKED="Save this paper: https://arxiv.org/abs/2210.03629"
WRAP[opencode]="/wrap"
EXIT[opencode]="ctrl+d"
failed=0

row() {  # row <PASS|FAIL> <what>
  echo "$1  $2"
  [ "$1" = PASS ] || failed=1
}

oracle() { python3 "$CHECK_DIR/oracle.py" "$ROOT/after" "$@" || failed=1; }

on() {  # on <machine> <command ...>: run weave as that machine: its own clone and index
  local machine=$1; shift
  env -u THINKWEAVE_SESSION -u CLAUDE_CODE_SESSION_ID -u PERSONAL_MEM_VAULT -u PERSONAL_MEM_PROJECT \
    -u THINKWEAVE_HARNESS -u THINKWEAVE_PROJECT \
    THINKWEAVE_VAULT="$ROOT/$machine/vault" THINKWEAVE_WEAVE_DIR="$ROOT/$machine/weave" \
    THINKWEAVE_RSI_RAIL="$ROOT/home-repo" XDG_CONFIG_HOME="$ROOT/$machine/config" \
    PYTHONPATH="$REPO_ROOT/src" UV_CACHE_DIR="${UV_CACHE_DIR:-$HOME/.cache/uv}" "$@"
}
weave_on() { local machine=$1; shift; on "$machine" "$REPO_ROOT/bin/weave" "$@"; }

add_note() {  # add_note <machine> <title> <body>: its id
  weave_on "$1" add "$2" --project garden --type note --body "$3" \
    -f 'concepts=["agent-harness","agentic-development"]' | grep -oE 'n-[0-9a-f]{8}' | head -1
}

setup_vault() {  # a vault in git with one known note, and a clone of it on this machine
  : "${HOME_REPO:?name the repo that holds setup.sh}"
  mkdir -p "$ROOT/srv" "$ROOT/seed/vault" "$ROOT/laptop"
  touch "$ROOT/began"
  # The check runs this checkout, whatever commit the home repo names.
  local head pin
  head=$(git -C "$REPO_ROOT" rev-parse HEAD)
  [ -z "$(git -C "$REPO_ROOT" status --porcelain)" ] || {
    echo "commit your changes first: setup.sh installs a commit" >&2; return 1; }
  git clone -q "$HOME_REPO" "$ROOT/home-repo" && git -C "$ROOT/home-repo" remote remove origin
  pin=$(<"$ROOT/home-repo/thinkweave/weave-version")
  if [ "$pin" != "$head" ]; then
    echo "NOTE  the home repo names weave $pin; this checks $head"
    echo "$head" >"$ROOT/home-repo/thinkweave/weave-version"
    git -C "$ROOT/home-repo" -c user.name=check -c user.email=check@example.invalid commit -qam "check: this weave"
  fi
  git clone -q --bare "$REPO_ROOT" "$ROOT/srv/thinkweave.git" || return 1

  git init -q --bare -b main "$REMOTE"
  weave_on seed init >/dev/null && weave_on seed index >/dev/null || return 1
  KNOWN=$(add_note seed "Okapi feeding times" "The okapi eats at 06:40.")
  weave_on seed sync setup --remote "$REMOTE" >/dev/null && weave_on seed sync >/dev/null || return 1
  git clone -q "$REMOTE" "$VAULT" && weave_on laptop index >/dev/null || return 1
  echo "run folder $ROOT"
}

pull_result() { rm -rf "$ROOT/after"; git clone -q "$REMOTE" "$ROOT/after"; }

# ---------------------------------------------------------------------------
# The container and this machine at the same time

container() { with_container scripted; }

agent() {
  [ -t 0 ] || { echo "agent mode asks for a token, so it needs a terminal" >&2; return 1; }
  local token
  IFS= read -rsp "Token from \`claude setup-token\` (not shown): " token; echo
  [ -n "$token" ] || { echo "no token" >&2; return 1; }
  with_container claude_code
  # A pipe, not a file or an argument, also carries it to grep.
  if printf '%s\n' "$token" | grep -rqF -f - "$ROOT"; then
    rm -rf "$ROOT"
    row FAIL "the token was in the run folder, so that folder is deleted"
  else
    row PASS "the token is in no file of the run folder"
  fi
}

with_container() {  # with_container <scripted|claude_code>
  setup_vault || { row FAIL "the check could not be set up"; return; }
  trap remove_container EXIT
  docker build -q -t "$CONTAINER" --build-arg uid="$(id -u)" - >/dev/null <<'EOF' || { row FAIL "docker build"; return; }
FROM debian:bookworm-slim
ARG uid
RUN apt-get update -qq && apt-get install -yqq --no-install-recommends git curl ca-certificates >/dev/null && useradd -m -u $uid agent
USER agent
WORKDIR /home/agent/home-repo
EOF
  open_laptop
  # It holds the home repo and reaches two git remotes. It has no login, hook or MCP server.
  docker run -d --name "$CONTAINER" -e WEAVE_SOURCE=file:///srv/thinkweave.git \
    -v "$ROOT/srv:/srv" "$CONTAINER" sleep 7200 >/dev/null || { row FAIL "docker run"; return; }
  docker cp -q "$ROOT/home-repo/." "$CONTAINER:/home/agent/home-repo"
  docker exec "$CONTAINER" sh -c 'for c in weave uv python3 claude; do ! command -v $c; done' >/dev/null &&
    row PASS "the container starts without weave, uv, Python and Claude Code" ||
    row FAIL "the container is not empty"

  "$1" >"$ROOT/container.txt" 2>&1 &
  local worker=$! code
  # This machine's session ends only after the other one began, so that they overlap.
  until docker exec "$CONTAINER" sh -c 'ls ~/.local/share/thinkweave/weave/buffer/*.jsonl' >/dev/null 2>&1; do
    kill -0 $worker 2>/dev/null || break
    sleep 1
  done
  close_laptop
  wait $worker; code=$?
  [ $code = 0 ] && row PASS "the session in the container ended with exit 0" ||
    { row FAIL "the session in the container ended with exit $code: $ROOT/container.txt"; tail -3 "$ROOT/container.txt" | cut -c1-300; }

  kept_all "the container" "$(docker exec "$CONTAINER" git -C /home/agent/vault status --porcelain 2>&1)" \
    "$(docker exec "$CONTAINER" git -C /home/agent/vault rev-parse HEAD)"
  kept_all "this machine" "$(git -C "$VAULT" status --porcelain 2>&1)" "$(git -C "$VAULT" rev-parse HEAD)"
  pull_result
  local harness=shell-script
  [ "$1" = scripted ] || harness=claude-code
  oracle container "$harness" "$ASKED" "$KNOWN" "$LAPTOP_SESSION"
  weave_on laptop sync >/dev/null
  weave_on laptop search ReAct --type source | grep -q 'src-' &&
    row PASS "this machine finds the container's source after a sync" ||
    row FAIL "this machine does not find the container's source"
  git -C "$REMOTE" log --graph --date=iso-strict --format='%h %ad %s' main >"$ROOT/git-log.txt"
  remove_container; trap - EXIT
}

kept_all() {  # kept_all <machine> <its uncommitted files> <its commit>
  local lost
  lost=$2$(git -C "$REMOTE" diff --name-only --diff-filter=DM "$3" main -- projects sources 2>&1)
  [ -z "$lost" ] && row PASS "$1: every note and ledger file is on the remote as it was written" ||
    row FAIL "$1: not on the remote as it was written: $lost"
}

remove_container() {
  docker rm -f "$CONTAINER" >/dev/null 2>&1; docker rmi -f "$CONTAINER" >/dev/null 2>&1
  [ -z "$(docker ps -aq -f name="$CONTAINER")$(docker images -q "$CONTAINER")" ] &&
    row PASS "the container and its image are gone" || row FAIL "the container or its image is still there"
}

scripted() {  # what worker.md asks of an agent, as commands
  docker exec -i -e ASKED="$ASKED" -e KNOWN="$KNOWN" "$CONTAINER" bash -s <<'EOF'
set -euxo pipefail
./setup.sh file:///srv/vault.git
export PATH=$HOME/.local/bin:$PATH
session=$(weave start --project kitchen --harness shell-script | tee /dev/stderr | sed -n 's/^Session: //p')
weave search okapi
weave show "$KNOWN"
cd "$(mktemp -d)"
echo '{"source_type": "paper", "url": "https://arxiv.org/abs/2210.03629", "arxiv_id": "2210.03629",
  "authors": ["Yao, Shunyu"], "concepts": ["agent-harness", "agentic-development"]}' >source.json
echo "It joins reasoning steps and actions." |
  weave add "ReAct: Synergizing Reasoning and Acting in Language Models" --type source --frontmatter-json source.json
echo '{"summary": "Saved the ReAct paper.", "decisions": [{"title": "Read ReAct before Toolformer",
  "rationale": "It is the simpler of the two.", "outcome": "partial",
  "concepts": ["agent-harness", "agentic-development"]}]}' >extract.json
printf '{"prompts": ["%s"]}' "$ASKED" >prompts.json
# The wrap runs the line that the extraction prints, with the file filled in.
line=$(weave extract extract.json --session "$session" | tee /dev/stderr | sed -n 's/^▶ To finalize: //p')
[[ $line == *"--prompts <file>" ]]
${line/<file>/prompts.json}
EOF
}

claude_code() {  # the token goes in through the pipe and lives in this one process
  printf '%s\n' "$token" | docker exec -i -e ASKED="$ASKED" "$CONTAINER" bash -c '
    IFS= read -r CLAUDE_CODE_OAUTH_TOKEN
    export PATH=$HOME/.local/bin:$PATH
    curl -fsSL https://claude.ai/install.sh | bash || exit
    export CLAUDE_CODE_OAUTH_TOKEN
    claude -p "$ASKED

The vault is the git repo file:///srv/vault.git. Search it for the okapi too, and tell me when it eats." \
      --allowedTools Bash Read Write Edit Glob Grep Skill WebFetch --output-format stream-json --verbose </dev/null'
}

# This machine's own session: its hooks fire as a harness fires them.
hook() {  # hook <event> <json fields>
  printf '{"session_id": "%s", "cwd": "%s", %s}' "$LAPTOP_SESSION" "$SANDBOX" "$2" |
    on laptop env THINKWEAVE_PROJECT=$PROJECT "$REPO_ROOT/bin/weave-hook-launch" "$1" >>"$ROOT/laptop.txt" 2>&1
}

open_laptop() {
  mkdir -p "$SANDBOX"
  LAPTOP_SESSION=$(python3 -c 'import uuid; print(uuid.uuid4())')
  hook session_start '"source": "startup"' &&
    hook user_prompt_submit '"prompt": "When does the okapi eat?"' &&
    weave_on laptop search okapi --session "$LAPTOP_SESSION" >>"$ROOT/laptop.txt" ||
    row FAIL "the session on this machine did not open: $ROOT/laptop.txt"
}

close_laptop() {
  local line
  weave_on laptop search okapi --session "$LAPTOP_SESSION" >>"$ROOT/laptop.txt"
  echo '{"summary": "Asked about the okapi.", "decisions": [{"title": "Feed the okapi first",
    "rationale": "It eats at 06:40.", "outcome": "partial",
    "concepts": ["agent-harness", "agentic-development"]}]}' >"$ROOT/laptop.json"
  line=$(weave_on laptop extract "$ROOT/laptop.json" --session "$LAPTOP_SESSION" --project "$PROJECT" |
    tee -a "$ROOT/laptop.txt" | sed -n 's/^▶ To finalize: weave //p')
  # shellcheck disable=SC2086
  weave_on laptop $line >>"$ROOT/laptop.txt" 2>&1 &&
    row PASS "the session on this machine wrapped" ||
    row FAIL "the session on this machine did not wrap: $ROOT/laptop.txt"
}

# ---------------------------------------------------------------------------
# The local harnesses

_pane_env() {  # each session sees the throwaway vault and this checkout, and nothing else of weave
  PANE_ENV=(--env THINKWEAVE_VAULT="$VAULT" --env THINKWEAVE_WEAVE_DIR="$ROOT/laptop/weave"
    --env THINKWEAVE_RSI_RAIL="$ROOT/home-repo" --env THINKWEAVE_PROJECT="$PROJECT"
    --env PYTHONPATH="$REPO_ROOT/src" --env PATH="$REPO_ROOT/bin:$PATH")
}

_tab() {  # _tab <harness>: a tab of its own, since a harness in a low pane shows too little for herdr
  local pane
  pane=$(herdr tab create --workspace "$(_get workspace)" --label "$1" --cwd "$SANDBOX" --no-focus \
    "${PANE_ENV[@]}" | jq -r .result.root_pane.pane_id) && _state "s.update(root_pane='$pane', last_pane='')"
}

ready() {  # ready <harness>: it takes a prompt now
  case $1 in
    # It starts to draw late, and drops what is typed before that.
    opencode) herdr pane wait-output "$(_get "labels.$1.pane")" --match "Ask anything" --timeout 60000 >/dev/null ;;
    codex)
      if screen codex 60 | grep -qiE 'hooks? need'; then
        row FAIL "codex: it runs changed hooks only after you trust them. Run \`codex\`, then /hooks; or set CODEX_HOOKS=off"
        return 1
      fi ;;
  esac
}

harness_project() {  # a project whose own settings point each harness at the throwaway vault
  mkdir -p "$SANDBOX/.claude" "$SANDBOX/.pi"
  git init -q "$SANDBOX"
  cp "$CHECK_DIR/../task360/sandbox/.claude/settings.json" "$SANDBOX/.claude/"
  python3 - "$SANDBOX" "$REPO_ROOT/bin/weave-mcp-launch" "${PANE_ENV[@]}" <<'EOF'
import json, pathlib, sys
project, server, *flags = sys.argv[1:]
project, env = pathlib.Path(project), dict(f.split("=", 1) for f in flags if f != "--env")
(project / ".pi/mcp.json").write_text(json.dumps({"mcpServers": {"thinkweave": {
    "type": "stdio", "command": server, "args": [], "env": env, "exposure": "direct"}}}))
(project / "opencode.json").write_text(json.dumps({"mcp": {"thinkweave": {
    "type": "local", "command": [server], "environment": env, "enabled": True}},
    # The throwaway vault lies outside the project.
    "permission": {"external_directory": {f"{project.parents[1]}/**": "allow"}}}))
# Codex takes its settings as arguments: it does not pass its environment to an MCP server.
(project / "codex.args").write_text("\n".join([
    "--no-daemon", "-c", "check_for_update_on_startup=false", "-s", "workspace-write", "--add-dir", str(project.parents[1]),
    # One value, because a key with a dot in it would be split.
    "-c", "projects={%s={trust_level=\"trusted\"}}" % json.dumps(str(project)),
    "-c", f"mcp_servers.thinkweave.command={json.dumps(server)}", "-c", "mcp_servers.thinkweave.args=[]",
    "-c", "mcp_servers.thinkweave.env={%s}" % ", ".join(f"{k}={json.dumps(v)}" for k, v in env.items()),
]))
EOF
}

harnesses() {
  : "${LIVE_VAULT:?}" "${LIVE_WEAVE:?}"
  [ $# -gt 0 ] || set -- claude codex pi opencode
  setup_vault || { row FAIL "the check could not be set up"; return; }
  mkdir -p "$SANDBOX"; _pane_env; harness_project
  git clone -q "$REMOTE" "$ROOT/other/vault" && weave_on other index >/dev/null
  _workspace weave-check || { row FAIL "herdr opened no workspace"; return; }
  local kind name animal args prompt finish_with ended
  : "${CODEX_HOOKS:=on}"
  declare -A animals=([claude]=quokka [codex]=numbat [pi]=dugong [opencode]=fossa)
  for kind in "$@"; do
    animal=${animals[$kind]}; args=(); finish_with=wrap
    # Another machine adds the note now, so the session finds it only if its start pulls.
    KNOWN=$(add_note other "The $animal in the garden" "The $animal eats at 05:$((RANDOM % 50 + 10)).")
    weave_on other sync >/dev/null
    prompt="Search the vault for the $animal and tell me when it eats. I decide that we feed it an hour later from now on; keep that decision when this session is wrapped."
    case $kind in
      pi) args=(--approve) ;;
      codex)
        mapfile -t args <"$SANDBOX/codex.args"
        [ -z "${CODEX_MODEL:-}" ] || args+=(-m "$CODEX_MODEL")
        if [ "$CODEX_HOOKS" = off ]; then
          args+=(--disable hooks -c mcp_servers.thinkweave.enabled=false)
          prompt="Work as $ROOT/home-repo/worker.md says, for the project $PROJECT. $prompt Wrap before you answer."
          finish_with=settle
        fi ;;
    esac
    _tab "$kind" && start "$kind" "$kind" "${args[@]}" && ready "$kind" && _send "$kind" "$prompt" &&
      $finish_with "$kind" && stop "$kind"
    ended=$?
    screen "$kind" 400 >"$ROOT/$kind.txt"
    [ $ended = 0 ] || { row FAIL "$kind: the session did not run to its end: $ROOT/$kind.txt"; continue; }
    name=$kind; [ "$kind" != claude ] || name=claude-code
    pull_result
    oracle harness "$name" "$prompt" "$KNOWN" "$animal" "$(git -C "$REPO_ROOT" rev-parse HEAD)"
  done
  untouched
  echo "The panes stay open. Close them with: herdr workspace close $(_get workspace)"
}

untouched() {  # the live folders hold nothing of these sessions
  local keys live hits
  keys=$(python3 "$CHECK_DIR/oracle.py" "$ROOT/after" keys)
  [ -n "$keys" ] || { row FAIL "there is no session to look for in the live folders"; return; }
  for live in "$LIVE_VAULT" "$LIVE_WEAVE"; do
    [ -d "$live" ] || { row FAIL "$live is not a folder"; continue; }
    hits=$(find "$live" | grep -F -e "$PROJECT" $(printf -- '-e %s ' $keys)
      find "$live" -type f -newer "$ROOT/began" -print0 | xargs -0r grep -lF -e "$ROOT" $(printf -- '-e %s ' $keys))
    [ -z "$hits" ] && row PASS "$live holds nothing of these sessions, by $(wc -w <<<"$keys") id(s)" ||
      row FAIL "$live was written to: $hits"
  done
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  case ${1:-} in
    container | agent | harnesses) "$@" ;;
    *) sed -n '2,/^$/s/^# \{0,1\}//p' "$0"; exit 2 ;;
  esac
  exit $failed
fi
