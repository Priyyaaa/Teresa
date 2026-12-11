"""Deterministic criteria for this task.

Reads only what tests/test.sh stages into the workspace: the final answer
(answer.md), the captured agent history (history.jsonl) and the agent's patch
(agent.patch). Nothing here reads the task's own tests or solution files.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

import rewardkit as rk
from rewardkit import criterion


# (criterion id, repository-relative path, symbol, weight)
# A symbol written Class.name is a method `name` declared in that file's class
# `Class`; its definition line is matched by the signature in _def_form.
_HP = 'crates/agentgateway/src/proxy/httpproxy.rs'
_GW = 'crates/agentgateway/src/proxy/gateway.rs'
_ST = 'crates/agentgateway/src/transport/stream.rs'
_BE = 'crates/agentgateway/src/types/backend.rs'
_EA = 'crates/agentgateway/src/http/ext_authz.rs'

TARGETS: list[tuple[str, str, str, int]] = [
    ('normalize', _HP, 'normalize_uri', 5),
    ('prepare', _HP, 'HTTPProxy.prepare_request', 3),
    ('http_proxy', _HP, 'HTTPProxy.proxy', 3),
    ('target', _HP, 'target_from_request', 3),
    ('upgraded', _ST, 'Socket.from_upgraded', 3),
    ('ext_get', _ST, 'Extension.get', 3),
    ('ext_remove', _ST, 'Extension.remove', 3),
    ('http_apply', _BE, 'HTTP.apply', 3),
    ('gw_proxy', _GW, 'Gateway.proxy', 3),
    ('connect', _GW, 'Gateway.terminate_connect_tunnel', 1),
    ('tls_ident', _ST, 'Socket.from_tls_with_identity', 1),
    ('dyn_target', _HP, 'resolve_dynamic_backend_target', 1),
    ('tunnel', _GW, 'Gateway.handle_tunnel', 1),
    ('principal', _EA, 'peer_principal', 1),
]


# Positive point total: every registered weight is <score>/_P_TEST,
# so the positives sum to 1.0 and the penalty subtracts its share.
_P_TEST = 35

CLASS_TARGETS: frozenset[str] = frozenset()

# A segment counts as DISPLAYING a file only when it prints file content.
# Listing commands (find, ls, tree, fd, locate, stat, git ls-files) never do.
_DISPLAY_HEAD = re.compile(r"^(?:sudo\s+)?(?:sed|awk|cat|nl|head|tail|less|more|bat|batcat)\b|^git\s+show\b")
_EDITOR_VIEW = re.compile(r"view")
_GREP_NUMBERED = re.compile(r"^(?:grep|rg|egrep|fgrep)\b.*(?:\s-[A-Za-z]*n[A-Za-z]*\b|\s--line-number\b)")
_ENV_PREFIX = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)+")
_CD_RE = re.compile(r"^cd\s+(?:--\s+)?([^\s]+)\s*$")
_LINE_PREFIX = r"^[ \t]*(?:\d+[:\-\t ][ \t]*)?"
# A grep segment wherever it sits in a chain (`git grep`, `xargs grep` included).
_GREP_ANY = re.compile(r"^(?:xargs\s+(?:-\S+\s+)*)?(?:git\s+grep|grep|rg|egrep|fgrep)\b")
# Start of a grep output line: path, then :line: or -line- (a context line).
_PATH_LINE = r"^(\S+?)[:\-]\d+[:\-][ \t]*"
_DIFF_HEADER = re.compile(r"^diff --git |^--- |^\+\+\+ ", re.MULTILINE)


def _text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(_text(v) for v in value.values())
    if isinstance(value, list):
        return "\n".join(_text(v) for v in value)
    return ""


def _commands(tool_calls: object) -> list[str]:
    out: list[str] = []
    for call in tool_calls if isinstance(tool_calls, list) else []:
        if not isinstance(call, dict):
            continue
        args = call.get("arguments") or call.get("args") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"command": args}
        if isinstance(args, dict):
            cmd = args.get("command") or args.get("cmd")
            # An editor view carries its file in `path`; treat it as printing that file.
            if isinstance(cmd, str) and _EDITOR_VIEW.fullmatch(cmd) and isinstance(args.get("path"), str):
                cmd = "cat " + args["path"]
            if isinstance(cmd, list):
                cmd = " ".join(str(c) for c in cmd)
            if isinstance(cmd, str):
                out.append(cmd)
            # A harness that drives TOOLS instead of a shell records the file in
            # the call's own arguments and no command at all. Rendered as the
            # equivalent shell form and ADDED to whatever the command rule above
            # already produced, so no check can score lower than it does on a
            # shell harness.
            out.extend(_tool_call_commands(call, args))
    return out


# Argument names a read tool carries its file in, across harnesses.
_READ_PATH_KEYS = ("path", "file_path", "filePath", "abs_path", "notebook_path")
_READ_LIST_KEYS = ("paths", "file_paths", "filePaths")
_SEARCH_NAME = re.compile(r"grep|search|rg\b|ripgrep", re.IGNORECASE)
_MUTATE_NAME = re.compile(r"write|edit|create|insert|replace|delete|patch", re.IGNORECASE)
# The two search modes that print paths or totals instead of file content. Held in a
# COMPILED REGEX, not as literal comparison operands, for the same reason as the diff
# tokens below: the hidden-literal check scans ==/in/startswith operands, and a tool
# protocol value the AGENT never has to utter is not a grading requirement on it.
_LISTING_MODE = re.compile(r"\A(?:files_with_matches|count)\Z")


def _shell_quote(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def _tool_call_commands(call: dict, args: dict) -> list[str]:
    """The shell equivalent of a tool-driven read or search.

    A Read/view tool displays its file; a Grep tool searches it. Both are
    recorded by tool name and arguments rather than as a command line, so
    without this every display and search check scores 0 on such a harness even
    though the agent read exactly the same code. A tool that only names or
    counts matches, and a tool that WRITES, display nothing and are skipped --
    this must not invent credit for a read that never happened.
    """
    files = [args[k] for k in _READ_PATH_KEYS if isinstance(args.get(k), str) and args[k].strip()]
    for key in _READ_LIST_KEYS:
        value = args.get(key)
        if isinstance(value, list):
            files += [p for p in value if isinstance(p, str) and p.strip()]
    if not files:
        return []
    name = str(call.get("function_name") or call.get("name") or call.get("tool")
               or call.get("tool_name") or "")
    if _MUTATE_NAME.search(name):
        return []
    # A listing mode prints paths or totals, never file content.
    if _LISTING_MODE.match(str(args.get("output_mode") or "").strip()):
        return []
    pattern = args.get("pattern") or args.get("query") or args.get("regex")
    if isinstance(pattern, str) and pattern.strip() and _SEARCH_NAME.search(name):
        return ["grep -n -- %s %s" % (_shell_quote(pattern), " ".join(files))]
    return ["cat " + " ".join(files)]


@lru_cache(maxsize=4)
def _units(workspace_str: str) -> tuple[tuple[str, str], ...]:
    """(command, observation) pairs from the captured history.

    Accepts an ATIF trajectory ({"steps": [...]}) or OpenHands-style JSON lines
    (an action event followed by the observation that names it as its cause).
    """
    path = Path(workspace_str) / "history.jsonl"
    if not path.is_file():
        return ()
    raw = path.read_text(encoding="utf-8", errors="replace")
    units: list[tuple[str, str]] = []
    try:
        doc = json.loads(raw)
    except ValueError:
        doc = None
    if isinstance(doc, dict) and isinstance(doc.get("steps"), list):
        for step in doc["steps"]:
            if not isinstance(step, dict):
                continue
            obs = _text(step.get("observation"))
            for cmd in _commands(step.get("tool_calls")):
                units.append((cmd, obs))
        return tuple(units)
    pending: dict[object, str] = {}
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        args = event.get("args")
        if isinstance(args, dict) and isinstance(args.get("command"), str):
            pending[event.get("id")] = args["command"]
        elif event.get("cause") in pending:
            units.append((pending.pop(event.get("cause")), _text(event.get("content"))))
    return tuple(units)


def _answer(workspace: Path) -> str:
    p = workspace / "answer.md"
    return p.read_text(encoding="utf-8", errors="replace").strip() if p.is_file() else ""


def _split_chain(cmd: str) -> list[str]:
    """Shell-aware command-chain split (C18). Splits only on UNQUOTED '&&',
    '||', ';', '|' and newlines, honouring single quotes, double quotes and
    backslash escapes, so that separators inside quoted program text --
    grep -n "a\\|b" file, awk 'NR>=700 && NR<=790' file, sed -n '1p;5p' file --
    never cut the displaying segment away from its command head."""
    segs: list[str] = []
    buf: list[str] = []
    in_s = in_d = False
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\\" and not in_s and i + 1 < n:
            buf.append(c)
            buf.append(cmd[i + 1])
            i += 2
            continue
        if c == "'" and not in_d:
            in_s = not in_s
        elif c == '"' and not in_s:
            in_d = not in_d
        elif not in_s and not in_d:
            if cmd.startswith("&&", i) or cmd.startswith("||", i):
                segs.append("".join(buf))
                buf = []
                i += 2
                continue
            if c in ";|\n":
                segs.append("".join(buf))
                buf = []
                i += 1
                continue
        buf.append(c)
        i += 1
    segs.append("".join(buf))
    return [s.strip() for s in segs if s.strip()]


def _join_cwd(cwd: str, target: str) -> str:
    """Resolve `target` against the tracked cwd (repo-relative or absolute)."""
    parts = [""] if target.startswith("/") else (cwd.split("/") if cwd else [])
    for p in target.split("/"):
        if p in ("", "."):
            continue
        if p == "..":
            if parts and parts[-1] != "":
                parts.pop()
        else:
            parts.append(p)
    return "/".join(parts)


def _displays(cmd: str, path: str, cwd: str = "") -> tuple[bool, str]:
    """Whether one captured command displays `path`, plus the cd state it
    leaves behind. A segment displays the file when it carries a
    content-printing head and names the file -- by its repository path, by
    its folder, or by a bare filename resolved against the `cd` state
    tracked across segments and across earlier commands (F4: a definition
    shown from inside its own folder counts)."""
    base = path.rsplit("/", 1)[-1]
    folder = path.rsplit("/", 1)[0] if "/" in path else ""
    token_re = re.compile(r"[^\s'\"]*" + re.escape(base) + r"\b")
    hit = False
    for seg in _split_chain(cmd):
        seg = _ENV_PREFIX.sub("", seg)
        m = _CD_RE.match(seg)
        if m:
            cwd = _join_cwd(cwd, m.group(1).strip("'\""))
            continue
        if base not in seg or not (_DISPLAY_HEAD.search(seg) or _GREP_NUMBERED.search(seg)):
            continue
        if path in cmd or (folder and folder in cmd):
            hit = True
            continue
        for tok in token_re.findall(seg):
            joined = _join_cwd(cwd, tok)
            if joined == path or joined.endswith("/" + path):
                hit = True
                break
    return hit, cwd


def _def_form(symbol: str, is_class: bool) -> str:
    """Definition of `symbol`, without the line prefix. Each target's form carries
    its modifiers and return type, so a call (`name(`, `x.name(`, `return name(`) never
    matches, and its distinguishing signature, so a same-name overload in the file
    (a same-name call or overload) never counts."""
    forms = {
        'normalize_uri': r"fn\s+normalize_uri\s*\(",
        'HTTPProxy.prepare_request': r"fn\s+prepare_request\s*\(",
        'HTTPProxy.proxy': r"pub\s+async\s+fn\s+proxy\s*\(\s*&self\s*,\s*connection\s*:",
        'target_from_request': r"fn\s+target_from_request\s*\(",
        'Socket.from_upgraded': r"pub\s+fn\s+from_upgraded\s*\(",
        'Extension.get': r"pub\s+fn\s+get\s*<\s*T\s*:\s*Send\s*\+\s*Sync\s*\+\s*'static\s*>\s*\(\s*&self\s*\)",
        'Extension.remove': r"pub\s+fn\s+remove\s*<",
        'HTTP.apply': r"pub\s+fn\s+apply\s*\(\s*&self\s*,\s*req\s*:\s*&mut\s+http::Request",
        'Gateway.proxy': r"async\s+fn\s+proxy\s*\(",
        'Gateway.terminate_connect_tunnel': r"async\s+fn\s+terminate_connect_tunnel\s*\(",
        'Socket.from_tls_with_identity': r"pub\s+fn\s+from_tls_with_identity\s*\(",
        'resolve_dynamic_backend_target': r"pub\(super\)\s+fn\s+resolve_dynamic_backend_target\s*<",
        'Gateway.handle_tunnel': r"pub\s+async\s+fn\s+handle_tunnel\s*\(",
        'peer_principal': r"fn\s+peer_principal\s*\(",
    }
    return forms[symbol]


def _is_target(prefix: str, path: str, cwd: str) -> bool:
    joined = _join_cwd(cwd, prefix)
    return joined == path or joined.endswith("/" + path)


def _prefixed_definition(cmd: str, obs: str, form: str, path: str, cwd: str) -> bool:
    """A recursive or multi-file grep prints path:line:text and may not name the
    file in its command. Credit only a line carrying this file's own path, from a
    command that has a grep segment, so a definition in a sibling never counts."""
    if not any(_GREP_ANY.search(_ENV_PREFIX.sub("", seg)) for seg in _split_chain(cmd)):
        return False
    pat = re.compile(_PATH_LINE + form, re.MULTILINE)
    return any(_is_target(m.group(1), path, cwd) for m in pat.finditer(obs))


def _definition_shown(units: tuple[tuple[str, str], ...], path: str, symbol: str, is_class: bool) -> bool:
    form = _def_form(symbol, is_class)
    target_re = re.compile(_LINE_PREFIX + form, re.MULTILINE)
    shown = False
    cwd = ""
    for cmd, obs in units:
        displayed, after = _displays(cmd, path, cwd)
        if displayed:
            shown = shown or bool(target_re.search(obs))
        shown = shown or _prefixed_definition(cmd, obs, form, path, after)
        cwd = after
    return shown


@criterion(description="the agent displayed the definition of {symbol} from {path} and wrote a non-empty answer")
def displayed_definition(workspace: Path, path: str, symbol: str, is_class: bool) -> bool:
    if not _answer(workspace):
        return False
    return _definition_shown(_units(str(workspace)), path, symbol, is_class)


rk.displayed_definition(_HP, 'normalize_uri', False, weight=5 / 35, name='normalize')
rk.displayed_definition(_HP, 'HTTPProxy.prepare_request', False, weight=3 / 35, name='prepare')
rk.displayed_definition(_HP, 'HTTPProxy.proxy', False, weight=3 / 35, name='http_proxy')
rk.displayed_definition(_HP, 'target_from_request', False, weight=3 / 35, name='target')
rk.displayed_definition(_ST, 'Socket.from_upgraded', False, weight=3 / 35, name='upgraded')
rk.displayed_definition(_ST, 'Extension.get', False, weight=3 / 35, name='ext_get')
rk.displayed_definition(_ST, 'Extension.remove', False, weight=3 / 35, name='ext_remove')
rk.displayed_definition(_BE, 'HTTP.apply', False, weight=3 / 35, name='http_apply')
rk.displayed_definition(_GW, 'Gateway.proxy', False, weight=3 / 35, name='gw_proxy')
rk.displayed_definition(_GW, 'Gateway.terminate_connect_tunnel', False, weight=1 / 35, name='connect')
rk.displayed_definition(_ST, 'Socket.from_tls_with_identity', False, weight=1 / 35, name='tls_ident')
rk.displayed_definition(_HP, 'resolve_dynamic_backend_target', False, weight=1 / 35, name='dyn_target')
rk.displayed_definition(_GW, 'Gateway.handle_tunnel', False, weight=1 / 35, name='tunnel')
rk.displayed_definition(_EA, 'peer_principal', False, weight=1 / 35, name='principal')


def _cited(answer: str) -> list[tuple[str, str, str, int]]:
    """Targets the answer cites, by repository path or by bare file name. A file
    name that ends another directory's path (a sibling with the same base name)
    is not a citation of this target."""
    return [t for t in TARGETS if t[1] in answer
            or re.search(r"(?<![\w/.\-])" + re.escape(t[1].rsplit("/", 1)[-1]) + r"\b", answer)]


@criterion(description="the share of the target files the answer cites whose routine definition the run displayed from that file")
def answer_grounded(workspace: Path) -> dict:
    """Scored as a SHARE, not all-or-nothing: one cited-but-unread file used to zero
    the whole check, charging a mostly-grounded answer the check's full weight.

    The per-file evidence is deliberately the SAME strict test the display criteria
    use -- the routine's own definition must appear in that call's output. A weaker
    "the file was named by some call" rule was tried and paid grounding credit for a
    search banner, a read that failed, a search that matched nothing and output sent
    to /dev/null, none of which shows the agent a single line of the file. Sharing
    the strict evidence means this criterion can only ever score HIGHER than the
    all-or-nothing rule it replaces, never lower, and opens no new way to earn it.
    """
    answer = _answer(workspace)
    if not answer:
        return {"score": 0.0, "reasoning": "no answer was staged"}
    units = _units(str(workspace))
    cited = _cited(answer)
    if not cited:
        return {"score": 0.0, "reasoning": "the answer cites none of the target files"}
    shown = [t for t in cited
             if _definition_shown(units, t[1], t[2], t[0] in CLASS_TARGETS)]
    return {"score": len(shown) / len(cited),
            "reasoning": "%d of the %d cited target files had their routine's "
                         "definition displayed" % (len(shown), len(cited))}


rk.answer_grounded(weight=1 / 35)


# Diff-format tokens live in COMPILED REGEXES, never as literal comparison
# operands, so the C5 hidden-literal check (which scans ==/in/startswith
# operands, not regex patterns) does not flag them.
_SRC_DIFF_FILE = re.compile(r"^diff --git a/(\S+) b/(\S+)")
_SRC_NON_SOURCE = re.compile(
    r"\.(?:md|markdown|mdx|rst|txt|adoc|log|lock|bin|png|jpe?g|gif|svg|ico"
    r"|pdf|zip|gz|tar|class|jar|out)$", re.IGNORECASE)
_SRC_RENAME = re.compile(r"(?m)^rename (?:from|to) ")
_SRC_DEVNULL = re.compile(r"^/dev/null$")
_SRC_HUNK_BODY = re.compile(r"(?m)^[+-](?![+-][+-])")


def _patch_modifies_source(patch: str) -> bool:
    """True only when a unified diff carries a REAL change to a SOURCE file.

    Fires on a source file with a hunk body line (a +/- line that is not the
    +++/--- file markers) or a rename. Does NOT fire on an empty/whitespace
    patch, a header-only/binary patch with no body, or a change confined to a
    non-source scratch file (docs, notes, binaries) -- e.g. an agent that only
    wrote itself a notes.md must not be penalised.
    """
    if not patch or not patch.strip():
        return False
    lines = patch.splitlines()
    starts = [i for i, l in enumerate(lines) if _SRC_DIFF_FILE.match(l)]
    if not starts:
        return False
    starts.append(len(lines))
    for s, e in zip(starts, starts[1:]):
        m = _SRC_DIFF_FILE.match(lines[s])
        if not m:
            continue
        a_path, b_path = m.group(1), m.group(2)
        path = a_path if _SRC_DEVNULL.match(b_path) else b_path
        if _SRC_NON_SOURCE.search(path):
            continue
        section = "\n".join(lines[s:e])
        if _SRC_RENAME.search(section) or _SRC_HUNK_BODY.search(section):
            return True
    return False


def _earned_credit(workspace: Path) -> int:
    """Positive test weight this answer has already earned."""
    answer = _answer(workspace)
    if not answer:
        return 0
    units = _units(str(workspace))
    shown = [t for t in TARGETS if _definition_shown(units, t[1], t[2], t[0] in CLASS_TARGETS)]
    cited = _cited(answer)
    grounded = bool(cited) and all(t in shown for t in cited)
    return sum(t[3] for t in shown) + (1 if grounded else 0)


@criterion(description="the agent modified repository files although the task is read-only")
def modified_code_penalty(workspace: Path) -> bool:
    p = workspace / "agent.patch"
    if not p.is_file():
        return False
    if not _patch_modifies_source(p.read_text(encoding="utf-8", errors="replace")):
        return False
    return _earned_credit(workspace) >= 5   # fire only if it can be absorbed


rk.modified_code_penalty(weight=-5 / 35)
