#!/usr/bin/env bash
set -euo pipefail

: "${JUDGE_MODEL:?[FATAL] JUDGE_MODEL is required to grade this task}"
: "${JUDGE_API_KEY:?[FATAL] JUDGE_API_KEY is required to grade this task}"
: "${JUDGE_BASE_URL:?[FATAL] JUDGE_BASE_URL is required to grade this task}"

mkdir -p /app /logs/verifier
cp /logs/agent/trajectory.json /app/history.jsonl 2>/dev/null || : > /app/history.jsonl
cp /logs/artifacts/agent.patch /app/agent.patch 2>/dev/null || : > /app/agent.patch

# Answer: the LAST agent step carries the final answer in TWO places -- the
# step's own `message` and the finish tool call's message (`final_thought`, else
# `message`). Stage BOTH, newline-joined (dict.fromkeys drops an exact repeat);
# fall back to /logs/agent/answer.md only when both are empty.
python3 - <<'PY'
import json, pathlib


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(p.get("text", "") for p in value if isinstance(p, dict))
    return ""


def _last_step_message(doc):
    """The last agent step's own message on the trajectory."""
    steps = doc.get("steps") if isinstance(doc, dict) else None
    for step in reversed(steps or []):
        if isinstance(step, dict) and step.get("source") == "agent":
            return _text(step.get("message"))
    return ""


def _finish_message(doc):
    """The finish tool call's message: final_thought, else message."""
    steps = doc.get("steps") if isinstance(doc, dict) else None
    for step in reversed(steps or []):
        if not isinstance(step, dict) or step.get("source") != "agent":
            continue
        for call in step.get("tool_calls") or []:
            args = call.get("arguments") if isinstance(call, dict) else None
            if isinstance(args, dict):
                text = args.get("final_thought") or args.get("message")
                if isinstance(text, str) and text.strip():
                    return text
        return ""
    return ""


def _session_message(root="/logs/agent/sessions"):
    """The last agent message recorded in the OpenHands session events.

    Reached only when the trajectory yields nothing -- it is missing, or it is
    valid JSON that is not an object (a list, a string), in which case every
    `.get` path above returns empty. Without this the grader would stage an
    EMPTY answer and score a real run as if it had said nothing, which looks
    like a genuinely low score rather than a grader failure.
    """
    base = pathlib.Path(root)
    if not base.is_dir():
        return ""
    found = ""
    # Event files are named by a monotonic id (0.json, 1.json, ...): shorter
    # stems sort first so the LAST agent event wins.
    for path in sorted(base.glob("*/events/*.json"), key=lambda q: (len(q.stem), q.stem)):
        try:
            event = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(event, dict) or event.get("source") != "agent":
            continue
        args = event.get("args") if isinstance(event.get("args"), dict) else {}
        for key in ("final_thought", "message", "content"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                found = value
                break
    return found


doc = {}
try:
    doc = json.loads(pathlib.Path("/app/history.jsonl").read_text(encoding="utf-8"))
except (OSError, ValueError):
    pass

# G17: stage BOTH fields of the last step, joined; never select one of them.
answer = "\n".join(dict.fromkeys(p for p in (_last_step_message(doc), _finish_message(doc)) if p.strip()))
if not answer.strip():
    answer = _session_message()
if not answer.strip():
    p = pathlib.Path("/logs/agent/answer.md")
    answer = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
pathlib.Path("/app/answer.md").write_text(answer, encoding="utf-8")
PY

export OPENAI_API_KEY="${JUDGE_API_KEY}" OPENAI_BASE_URL="${JUDGE_BASE_URL}" OPENAI_API_BASE="${JUDGE_BASE_URL}"
export ANTHROPIC_API_KEY="${JUDGE_API_KEY}" ANTHROPIC_BASE_URL="${JUDGE_BASE_URL}"

# Harbor's own location is written FIRST and always: it is where the verifier looks,
# and a run that wrote the reward anywhere else looks to Harbor like a run that never
# scored. The exit code is carried out by hand rather than by `exec`, so the copy
# below still happens while a grader failure still fails the verifier.
# Clear the previous run's score BEFORE grading. RewardKit writes its score file
# only on success, so without this an errored grading leaves whatever file was
# already there and it is read as THIS run's score -- a judge outage would publish
# a stale number instead of failing. (The flag name is deliberately not written in
# this comment: the reward path is read from the first flag occurrence in the file,
# and a comment mentioning it first would be parsed as the path.)
rm -f /logs/verifier/reward.json /logs/verifier/reward-details.json 2>/dev/null || true

# The output path is spelled out in full rather than held in a variable: where the
# score is written is the one fact a reader must be able to establish from this
# file alone, without executing it.
set +e
rewardkit /tests --workspace /app --output /logs/verifier/reward.json --judge "${JUDGE_MODEL}" --max-concurrent-llm 6
rk_rc=$?
set -e

# A caller that drives this script outside a Harbor verifier -- re-scoring a stored
# trajectory, or reviewing the task -- names the path it will read through
# HG_REWARD_OUT. Satisfied by copying what was already written, so Harbor's path is
# never traded away for it and a failure here cannot change the score.
if [ "${rk_rc}" -eq 0 ] && [ -n "${HG_REWARD_OUT:-}" ] \
   && [ "${HG_REWARD_OUT}" != "/logs/verifier/reward.json" ] \
   && [ -f /logs/verifier/reward.json ]; then
    mkdir -p "$(dirname "${HG_REWARD_OUT}")" 2>/dev/null || true
    cp /logs/verifier/reward.json "${HG_REWARD_OUT}" 2>/dev/null || true
fi

exit "${rk_rc}"
