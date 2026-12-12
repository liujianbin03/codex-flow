#!/usr/bin/env bash
# Fast, telemetry-aware wrapper around `codex exec` for codex-flow:
# - Uses the lean `codex-flow` overlay profile by default (strips GUI/CUA/office plugin cold-start tax)
# - Routes research, execution, explicit rework and review through the same model catalog
# - Respects user sandbox config by default with `approval_policy=never` (eliminates `--approve-for-me` rejections)
# - Supports optional JSON Schema structured handoff (`CODEX_STRUCTURED=1`) and multi-job `parallel` fan-out
# - Redirects verbose JSONL logs to log_file while emitting compact telemetry + session_id to stdout

set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
if [ -d "$HOME/.nvm/versions/node" ]; then
  LATEST_NODE_BIN="$(ls -1d "$HOME"/.nvm/versions/node/*/bin 2>/dev/null | tail -n 1 || true)"
  [ -n "$LATEST_NODE_BIN" ] && export PATH="$LATEST_NODE_BIN:$PATH"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_SCHEMA="$SCRIPT_DIR/../references/handoff-schema.json"

usage() {
  cat <<'EOF' >&2
Usage:
  run_codex.sh route    [simple|guided|standard|multi_step|complex|hard] [model]
  run_codex.sh research <workdir> <prompt_file> <out_file> <log_file> [model]
  run_codex.sh exec     <workdir> <prompt_file> <out_file> <log_file> [model]
  run_codex.sh resume   <workdir> <session_id|last> <prompt_file> <out_file> <log_file> [model]
  run_codex.sh review   <workdir> <out_file> <log_file> [prompt_file] [model]
  run_codex.sh parallel <jobs_file>

Optional env vars:
  CODEX_PROFILE              Overlay profile name in ~/.codex/<name>.config.toml (default: codex-flow; "none" to disable)
  CODEX_BIN                  Codex executable (default: codex on the wrapper's PATH)
  CODEX_TASK_CLASS           Task class (research: simple/standard, review: complex/hard, exec: any)
  CODEX_RESUME_CLASS         Explicit rework class for resume (default: inherit session)
  CODEX_EFFORT               Override reasoning effort (default: automatic, resume: inherit)
  CODEX_SANDBOX              Explicit sandbox override for `exec` (e.g. workspace-write, danger-full-access)
  CODEX_WORKTREE             If set to 1, pass --worktree on `exec`
  CODEX_STRUCTURED           If set to 1, enforce references/handoff-schema.json via --output-schema
  CODEX_OUTPUT_SCHEMA        Custom JSON schema path for `exec` / `resume`
  CODEX_EXTRA_ARGS           Extra whitespace-separated args passed to `codex exec`
EOF
  exit 2
}

summarize_run() {
  local log_file="$1"
  local out_file="$2"
  local fallback_session="${3:-}"
  python3 - "$log_file" "$out_file" "$fallback_session" <<'PY' 2>/dev/null || true
import json, re, sys

log_path, out_path, fallback_sid = sys.argv[1], sys.argv[2], sys.argv[3]
sid = ""
cmds = 0
files = 0
rejected = 0
usage = None

try:
    with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
        for raw in f:
            line = raw.strip()
            if "Rejected(" in line:
                rejected += 1
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not sid:
                for key in ("thread_id", "session_id", "conversation_id"):
                    val = obj.get(key)
                    if isinstance(val, str) and val:
                        sid = val
                        break
                thread = obj.get("thread")
                if not sid and isinstance(thread, dict) and isinstance(thread.get("id"), str):
                    sid = thread["id"]
            if obj.get("type") == "turn.completed" and isinstance(obj.get("usage"), dict):
                usage = obj["usage"]
            if obj.get("type") == "item.completed":
                item = obj.get("item") or {}
                itype = item.get("type")
                if itype in ("command_execution", "commandExecution"):
                    cmds += 1
                elif itype in ("file_change", "fileChange"):
                    changes = item.get("changes")
                    files += len(changes) if isinstance(changes, list) and changes else 1
except FileNotFoundError:
    pass

if not sid and fallback_sid and fallback_sid != "last":
    sid = fallback_sid

status = "UNKNOWN"
try:
    with open(out_path, "r", encoding="utf-8", errors="ignore") as f:
        content = f.read().strip()
    if content.startswith("{"):
        parsed = json.loads(content)
        st = parsed.get("status")
        if st in ("DONE", "NEED_DISCUSSION"):
            status = st
    if status == "UNKNOWN":
        if re.search(r"^\s*STATUS:\s*NEED_DISCUSSION\b", content, re.M):
            status = "NEED_DISCUSSION"
        elif re.search(r"^\s*STATUS:\s*DONE\b", content, re.M):
            status = "DONE"
except Exception:
    pass

print(f"SESSION_ID={sid or 'unknown'}")
print(f"HANDOFF_STATUS={status}")
print(f"COMMANDS_RUN={cmds}")
print(f"FILES_TOUCHED={files}")
print(f"REJECTED_CMDS={rejected}")
if usage:
    print("CODEX_USAGE=" + json.dumps(usage, separators=(",", ":")))
PY
}

[ $# -ge 1 ] || usage
MODE="$1"
shift

resolve_route() {
  local args=("$SCRIPT_DIR/model_router.py" "$1")
  [ -n "$2" ] && args+=("--model=$2")
  [ -n "${CODEX_EFFORT:-}" ] && args+=("--effort=$CODEX_EFFORT")
  [ "$3" = "shell" ] && args+=(--shell "--phase=$MODE")
  python3 "${args[@]}"
}

select_model() {
  local selection
  selection="$(resolve_route "$1" "$2" shell)"
  {
    IFS= read -r MODEL
    IFS= read -r EFFORT
    IFS= read -r ROUTE_JSON
  } <<< "$selection"
}

if [ "$MODE" = "route" ]; then
  resolve_route "${1:-${CODEX_TASK_CLASS:-standard}}" "${2:-}" json
  exit 0
fi

if [ "$MODE" = "parallel" ]; then
  [ $# -ge 1 ] || usage
  JOBS_FILE="$1"
  [ -f "$JOBS_FILE" ] || { echo "Jobs file not found: $JOBS_FILE" >&2; exit 2; }
  PIDS=()
  LABELS=()
  SUMMARIES=()
  IDX=0
  while IFS= read -r line || [ -n "$line" ]; do
    trimmed="${line#"${line%%[![:space:]]*}"}"
    [ -z "$trimmed" ] && continue
    [[ "$trimmed" == \#* ]] && continue
    IDX=$((IDX + 1))
    SUMMARY_TMP="$(mktemp "/tmp/codex-parallel-${IDX}.XXXXXX")"
    SUMMARIES+=("$SUMMARY_TMP")
    LABELS+=("job_${IDX}")
    # shellcheck disable=SC2086
    ( "$0" $trimmed > "$SUMMARY_TMP" 2>&1 ) &
    PIDS+=("$!")
  done < "$JOBS_FILE"

  OVERALL_EXIT=0
  for i in "${!PIDS[@]}"; do
    CODE=0
    wait "${PIDS[$i]}" || CODE=$?
    [ "$CODE" -ne 0 ] && OVERALL_EXIT="$CODE"
    echo "=== ${LABELS[$i]} (exit=$CODE) ==="
    cat "${SUMMARIES[$i]}"
    rm -f "${SUMMARIES[$i]}"
  done
  exit "$OVERALL_EXIT"
fi

PROFILE="${CODEX_PROFILE:-codex-flow}"
BASE_CMD=("${CODEX_BIN:-codex}")
if [ "$PROFILE" != "none" ] && [ -n "$PROFILE" ] && [ -f "$HOME/.codex/${PROFILE}.config.toml" ]; then
  BASE_CMD+=(-p "$PROFILE")
else
  BASE_CMD+=(-c 'notify=[]' -c 'approval_policy="never"')
fi

EXTRA_ARGS=()
if [ -n "${CODEX_EXTRA_ARGS:-}" ]; then
  # shellcheck disable=SC2206
  EXTRA_ARGS=(${CODEX_EXTRA_ARGS})
fi

SCHEMA_ARGS=()
SCHEMA_PATH="${CODEX_OUTPUT_SCHEMA:-}"
if [ -z "$SCHEMA_PATH" ] && [ "${CODEX_STRUCTURED:-0}" = "1" ] && [ -f "$DEFAULT_SCHEMA" ]; then
  SCHEMA_PATH="$DEFAULT_SCHEMA"
fi
if [ -n "$SCHEMA_PATH" ]; then
  SCHEMA_ARGS+=(--output-schema "$SCHEMA_PATH")
fi

EXIT_CODE=0
ROUTE_JSON=""
FALLBACK_SESSION=""
OUT_FILE=""
LOG_FILE=""
START_TS="$(date +%s)"

case "$MODE" in
  research)
    [ $# -ge 4 ] || usage
    WORKDIR="$1"
    PROMPT_FILE="$2"
    OUT_FILE="$3"
    LOG_FILE="$4"
    select_model "${CODEX_TASK_CLASS:-standard}" "${5:-}"
    mkdir -p "$(dirname "$OUT_FILE")" "$(dirname "$LOG_FILE")"

    CMD=("${BASE_CMD[@]}" -a never)
    [ -n "$EFFORT" ] && CMD+=(-c "model_reasoning_effort=\"$EFFORT\"")
    CMD+=(exec -C "$WORKDIR" -s read-only --json -o "$OUT_FILE")
    [ -n "$MODEL" ] && CMD+=(-m "$MODEL")
    [ ${#EXTRA_ARGS[@]} -gt 0 ] && CMD+=("${EXTRA_ARGS[@]}")
    CMD+=(-)

    "${CMD[@]}" < "$PROMPT_FILE" > "$LOG_FILE" 2>&1 || EXIT_CODE=$?
    ;;

  exec)
    [ $# -ge 4 ] || usage
    WORKDIR="$1"
    PROMPT_FILE="$2"
    OUT_FILE="$3"
    LOG_FILE="$4"
    select_model "${CODEX_TASK_CLASS:-standard}" "${5:-}"
    mkdir -p "$(dirname "$OUT_FILE")" "$(dirname "$LOG_FILE")"

    CMD=("${BASE_CMD[@]}" -a never)
    [ -n "$EFFORT" ] && CMD+=(-c "model_reasoning_effort=\"$EFFORT\"")
    CMD+=(exec -C "$WORKDIR" --json -o "$OUT_FILE")
    if [ -n "${CODEX_SANDBOX:-}" ]; then
      CMD+=(-s "$CODEX_SANDBOX")
    fi
    if [ "${CODEX_WORKTREE:-0}" = "1" ]; then
      CMD+=(--worktree)
    fi
    [ -n "$MODEL" ] && CMD+=(-m "$MODEL")
    [ ${#SCHEMA_ARGS[@]} -gt 0 ] && CMD+=("${SCHEMA_ARGS[@]}")
    [ ${#EXTRA_ARGS[@]} -gt 0 ] && CMD+=("${EXTRA_ARGS[@]}")
    CMD+=(-)

    "${CMD[@]}" < "$PROMPT_FILE" > "$LOG_FILE" 2>&1 || EXIT_CODE=$?
    ;;

  resume)
    [ $# -ge 5 ] || usage
    WORKDIR="$1"
    TARGET_SESSION="$2"
    PROMPT_FILE="$3"
    OUT_FILE="$4"
    LOG_FILE="$5"
    MODEL="${6:-}"
    EFFORT="${CODEX_EFFORT:-}"
    if [ -n "${CODEX_RESUME_CLASS:-}" ]; then
      select_model "$CODEX_RESUME_CLASS" "$MODEL"
    fi
    FALLBACK_SESSION="$TARGET_SESSION"
    mkdir -p "$(dirname "$OUT_FILE")" "$(dirname "$LOG_FILE")"

    CMD=("${BASE_CMD[@]}" -a never)
    [ -n "$EFFORT" ] && CMD+=(-c "model_reasoning_effort=\"$EFFORT\"")
    CMD+=(exec resume --json -o "$OUT_FILE")
    [ -n "$MODEL" ] && CMD+=(-m "$MODEL")
    [ ${#SCHEMA_ARGS[@]} -gt 0 ] && CMD+=("${SCHEMA_ARGS[@]}")
    [ ${#EXTRA_ARGS[@]} -gt 0 ] && CMD+=("${EXTRA_ARGS[@]}")
    if [ "$TARGET_SESSION" = "last" ] || [ -z "$TARGET_SESSION" ]; then
      CMD+=(--last -)
    else
      CMD+=("$TARGET_SESSION" -)
    fi

    (cd "$WORKDIR" && "${CMD[@]}") < "$PROMPT_FILE" > "$LOG_FILE" 2>&1 || EXIT_CODE=$?
    ;;

  review)
    [ $# -ge 3 ] || usage
    WORKDIR="$1"
    OUT_FILE="$2"
    LOG_FILE="$3"
    PROMPT_FILE="${4:-}"
    select_model "${CODEX_TASK_CLASS:-complex}" "${5:-}"
    mkdir -p "$(dirname "$OUT_FILE")" "$(dirname "$LOG_FILE")"

    CMD=("${BASE_CMD[@]}" -a never)
    [ -n "$EFFORT" ] && CMD+=(-c "model_reasoning_effort=\"$EFFORT\"")
    [ -n "$MODEL" ] && CMD+=(-c "review_model=\"$MODEL\"")
    CMD+=(exec review --uncommitted --json -o "$OUT_FILE")
    [ -n "$MODEL" ] && CMD+=(-m "$MODEL")
    [ ${#EXTRA_ARGS[@]} -gt 0 ] && CMD+=("${EXTRA_ARGS[@]}")

    if [ -n "$PROMPT_FILE" ] && [ -f "$PROMPT_FILE" ]; then
      CMD+=(-)
      (cd "$WORKDIR" && "${CMD[@]}") < "$PROMPT_FILE" > "$LOG_FILE" 2>&1 || EXIT_CODE=$?
    else
      (cd "$WORKDIR" && "${CMD[@]}") > "$LOG_FILE" 2>&1 || EXIT_CODE=$?
    fi
    ;;

  *)
    usage
    ;;
esac

END_TS="$(date +%s)"
DURATION_SEC=$((END_TS - START_TS))

echo "MODE=$MODE"
echo "EXIT_CODE=$EXIT_CODE"
echo "DURATION_SEC=$DURATION_SEC"
echo "MODEL=$MODEL"
echo "EFFORT=$EFFORT"
if [ -n "$ROUTE_JSON" ]; then
  echo "ROUTE=$ROUTE_JSON"
fi
summarize_run "$LOG_FILE" "$OUT_FILE" "$FALLBACK_SESSION"
echo "OUT_FILE=$OUT_FILE"
echo "LOG_FILE=$LOG_FILE"

if [ "$EXIT_CODE" -ne 0 ]; then
  echo "--- LOG TAIL (last 20 lines) ---"
  tail -n 20 "$LOG_FILE" 2>/dev/null || true
fi

exit "$EXIT_CODE"
