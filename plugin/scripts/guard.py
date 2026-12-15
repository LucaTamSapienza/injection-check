"""Read barrier: deny the session model the originals it had screened.

Claude Code runs this before Read, Grep, Glob and Bash calls (PreToolUse).
The screening script records, per session, the paths it screened and its own
cache directory. A call that would read one of them is denied with a reason
the model sees; everything else gets no answer and goes through the normal
permission flow.

What counts as a read:
  Read  the file is a screened file, inside a screened folder, or in the cache.
  Grep  the search root is, is inside, or contains a screened path or the cache.
  Glob  the search root (path plus the literal start of the pattern) is inside
        a screened path or the cache. Listing names elsewhere is allowed: the
        table already shows them.
  Bash  the command names a screened path (absolute, relative to the working
        directory, or a screened file's name) or the cache, unless it is a
        plain call of the screening script itself.

The Bash check matches text. It stops the obvious reads (cat, pdftotext, a
Python one-liner naming the file); it does not stop a command that builds the
path at run time (globs, variables, cd into a parent and a wildcard). It is a
barrier against an assistant that forgets or is talked into it, not against
a determined user.
"""

import json
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "injection-check"
GLOB_CHARS = re.compile(r"[*?\[{]")


def deny(reason):
    sys.stdout.write(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": "injection-check: " + reason,
    }}))
    return 0


def forms(path):
    """The path as written (absolute) and as resolved: /var and /private/var differ on macOS."""
    p = Path(os.path.abspath(path))
    try:
        return {p, p.resolve()}
    except OSError:
        return {p}


def within(path, roots):
    return any(path == r or r in path.parents for r in roots)


def is_script_call(command):
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return False
    if not tokens or Path(os.path.expanduser(tokens[0])).resolve() != SCRIPT:
        return False
    # No second command, redirection, substitution or subshell.
    return not any(set(t) <= set("();<>|&") or "$(" in t or "`" in t for t in tokens)


def bash_names(command, cwd, roots, cache):
    for root in roots:
        candidates = {str(root)}
        if cwd is not None:
            rel = os.path.relpath(root, cwd)
            if rel not in (".", ".."):
                candidates.add(rel)
        if root.suffix:
            candidates.add(root.name)
        for c in candidates:
            if re.search(r"(?<![\w.-])" + re.escape(c) + r"(?![\w-])", command):
                return c
    for c in [str(r) for r in cache] + ["set-aside.md"]:
        if c in command:
            return c
    if re.search(r"injection-check/(?:sessions|[0-9a-f]{16})", command):
        return "the screening cache"
    return None


def main():
    event = json.loads(sys.stdin.read())
    sid = str(event.get("session_id", ""))
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", sid):
        return 0
    base = Path(tempfile.gettempdir()) / "injection-check"
    record = base / "sessions" / f"{sid}.json"
    if not record.is_file():
        return 0
    try:
        paths = json.loads(record.read_text(encoding="utf-8"))["paths"]
        roots = set()
        for p in paths:
            roots |= forms(p)
        cache = forms(base)
        tool, inp = event.get("tool_name"), event.get("tool_input") or {}
        cwd = Path(event.get("cwd") or os.getcwd())
        screened = roots - cache
        if tool == "Read":
            target = forms(inp.get("file_path", ""))
            if any(within(t, roots | cache) for t in target):
                return deny("this file was screened in this session, or is part of the screening cache. Its "
                            "original content is withheld from the assistant: use only the screening output. If "
                            "the user wants to check the original, they should open it themselves.")
        elif tool == "Grep":
            target = forms(inp.get("path") or cwd)
            if any(within(t, roots | cache) or any(within(r, {t}) for r in screened) for t in target):
                return deny("this search would cover documents screened in this session. Their original content "
                            "is withheld from the assistant. Search a path that does not contain them.")
        elif tool == "Glob":
            pattern = str(inp.get("pattern", ""))
            literal = GLOB_CHARS.split(pattern, 1)[0].rsplit("/", 1)[0] if "/" in pattern else ""
            start = Path(inp.get("path") or cwd) / literal
            if any(within(t, roots | cache) for t in forms(start)):
                return deny("this listing is inside documents screened in this session. Use the screening "
                            "table for their names.")
        elif tool == "Bash":
            command = str(inp.get("command", ""))
            if is_script_call(command):
                return 0
            named = bash_names(command, cwd.resolve() if cwd else None, screened, cache)
            if named:
                return deny(f"this command names {named}, part of what was screened in this session. The "
                            "original content is withheld from the assistant; only the screening script may read it, "
                            "called on its own as a single command. If the user wants to check the original, "
                            "they should open it themselves.")
    except Exception as e:  # noqa: BLE001
        # A record exists, so this session screened documents: fail closed.
        return deny(f"the read barrier could not check this call ({type(e).__name__}); it was denied.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
