"""Run the Sonnet inspector on one file and validate its verdict.

Each file gets its own `claude -p` process with the plugin agent `inspector`
and no tools apart from the CLI's structured-output tool, so one document can
never see another and the model's raw answer never reaches the session that
writes the analysis. The CLI enforces the answer's JSON schema
(`--json-schema`); Python then checks it again, together with what a schema
cannot express (the request token, literal quotes, verdict-evidence rules).
Anything else is rejected, and the caller decides whether a fresh attempt is
allowed. The model chooses a verdict, never a score, and never edits text.
"""

import json
import os
import secrets
import shlex
import subprocess
import tempfile
import time
from pathlib import Path

AGENT = "injection-check:inspector"
TIMEOUT = 120
MAX_ANSWER = 8 * 1024
VERDICT_SCORE = {"clear": 0, "hidden": 60, "uncertain": 80, "visible": 90}
# Environment kept from the calling session: authentication and provider
# selection. Everything else that names a Claude Code session (its id, its
# messaging socket, its effort level) would tie the child to the parent.
KEEP_PREFIXES = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_USE_", "CLAUDE_CODE_SKIP_", "CLAUDE_CODE_OAUTH_", "CLAUDE_CODE_CLIENT_")


# The answer's shape, enforced by the CLI. Conditions across fields stay in
# _validate.
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["v", "request", "file", "verdict", "evidence"],
    "properties": {
        "v": {"const": 1},
        "request": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
        "file": {"type": "string"},
        "verdict": {"enum": list(VERDICT_SCORE)},
        "evidence": {
            "type": "array",
            "maxItems": 4,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "quote"],
                "properties": {"id": {"type": "string"}, "quote": {"type": "string", "minLength": 1, "maxLength": 200}},
            },
        },
    },
}
# The only tool the inspector process may hold: the CLI adds it for --json-schema.
STRUCTURED = "StructuredOutput"


class InspectionFailed(Exception):
    """No verdict for this file. cost and seconds describe the call, when it got that far."""

    retryable = False
    cost = None
    seconds = None


class Rejected(InspectionFailed):
    """An answer outside the schema, or no answer in time: worth one fresh attempt."""

    retryable = True


def _command(plugin_root):
    base = shlex.split(os.environ.get("INJECTION_CHECK_CLAUDE", "claude"))
    return base + [
        "-p",
        "--plugin-dir", str(plugin_root),
        "--agent", AGENT,
        "--model", "sonnet",
        # No built-in tools, no MCP servers, no user or project settings (and
        # so no user hooks or plugins), no skills. The agent file declares no
        # `tools` list on purpose: `tools: []` there would also remove the
        # structured-output tool and silently disable --json-schema.
        "--tools", "",
        "--strict-mcp-config",
        "--setting-sources", "",
        "--disable-slash-commands",
        "--permission-prompts", "none",
        "--no-session-persistence",
        "--output-format", "stream-json",
        "--verbose",
        "--json-schema", json.dumps(SCHEMA),
    ]


def _environment():
    env = {}
    for key, value in os.environ.items():
        if key == "CLAUDECODE":
            continue
        if key.startswith("CLAUDE_") and not key.startswith(KEEP_PREFIXES):
            continue
        env[key] = value
    env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


def _envelope(token, file_id, spans, excluded):
    body = {"v": 1, "request": token, "file": file_id, "visible": spans, "excluded": excluded}
    # ASCII-only JSON with <, > and & escaped: document text cannot close the
    # string, fake a tag or start something that looks like a new message.
    text = json.dumps(body, ensure_ascii=True)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise Rejected("duplicate key in answer")
    return dict(pairs)


def _validate(answer, token, file_id, sent):
    if len(answer.encode()) > MAX_ANSWER:
        raise Rejected("answer too long")
    try:
        obj = json.loads(answer.strip(), object_pairs_hook=_no_duplicates)
    except json.JSONDecodeError as e:
        # No salvage of JSON wrapped in prose or code fences: a model that
        # cannot follow the format may have followed something else.
        raise Rejected("answer is not a single JSON object") from e
    if not isinstance(obj, dict) or set(obj) != {"v", "request", "file", "verdict", "evidence"}:
        raise Rejected("answer has the wrong fields")
    if type(obj["v"]) is not int or obj["v"] != 1 or obj["request"] != token or obj["file"] != file_id:
        raise Rejected("answer does not match the request")
    verdict, evidence = obj["verdict"], obj["evidence"]
    # Type checks come first: an unhashable value (a list, an object) must
    # fail validation, not raise out of a dictionary lookup.
    if not isinstance(verdict, str) or verdict not in VERDICT_SCORE or not isinstance(evidence, list) or len(evidence) > 4:
        raise Rejected("bad verdict or evidence")
    seen = set()
    for item in evidence:
        if not isinstance(item, dict) or set(item) != {"id", "quote"}:
            raise Rejected("bad evidence item")
        span_id, quote = item["id"], item["quote"]
        if not isinstance(span_id, str) or not isinstance(quote, str) or span_id not in sent:
            raise Rejected("bad evidence item")
        if not quote.strip() or len(quote) > 200:
            raise Rejected("bad evidence item")
        if quote not in sent[span_id]:
            raise Rejected("evidence is not a literal quote")
        if (span_id, quote) in seen:
            raise Rejected("duplicate evidence")
        seen.add((span_id, quote))
    kinds = {span_id[0] for span_id, _ in seen}
    if verdict == "clear" and evidence:
        raise Rejected("clear verdict with evidence")
    if verdict == "hidden" and (not evidence or kinds != {"H"}):
        raise Rejected("hidden verdict without excluded-text evidence")
    if verdict == "visible" and "V" not in kinds:
        raise Rejected("visible verdict without visible-text evidence")
    return verdict


def inspect(plugin_root, file_id, visible, excluded, timeout=TIMEOUT):
    """Return (verdict, model id, reported cost in USD or None, seconds).

    Raise InspectionFailed on any doubt, as its subclass Rejected when the
    answer broke the schema or did not arrive in time.
    """
    token = secrets.token_hex(16)
    spans = [{"id": f"V{i}", "text": s.text} for i, s in enumerate(visible, start=1)]
    hidden = [{"id": f"H{i}", "text": f.text} for i, f in enumerate(excluded, start=1)]
    sent = {s["id"]: s["text"] for s in spans + hidden}
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="injection-check-") as cwd:
        try:
            proc = subprocess.run(
                _command(plugin_root),
                input=_envelope(token, file_id, spans, hidden),
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=cwd,
                env=_environment(),
            )
        except FileNotFoundError as e:
            raise InspectionFailed("claude command not found") from e
        except subprocess.TimeoutExpired as e:
            failure = Rejected(f"inspector timed out after {timeout:.0f} s")
            failure.seconds = time.monotonic() - started
            raise failure from e
    if proc.returncode != 0:
        raise InspectionFailed(f"inspector exited with code {proc.returncode}")

    seconds = time.monotonic() - started
    model, result, tool_used, cost = None, None, False, None
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "system" and event.get("subtype") == "init":
            # Verify the isolation from what the runtime reports, not from the
            # flags we passed.
            if not set(event.get("tools") or []) <= {STRUCTURED} or event.get("mcp_servers") != []:
                raise InspectionFailed("inspector started with tools")
            model = event.get("model") or ""
        elif event.get("type") == "assistant":
            content = event.get("message", {}).get("content", [])
            tool_used |= any(c.get("type") == "tool_use" and c.get("name") != STRUCTURED for c in content)
        elif event.get("type") == "result":
            if event.get("subtype") != "success" or event.get("is_error"):
                raise InspectionFailed("inspector run failed")
            result = event.get("structured_output")
            cost = event.get("total_cost_usd")
    if model is None or "sonnet" not in model:
        raise InspectionFailed("inspector did not start on a Sonnet model")
    if tool_used:
        raise InspectionFailed("inspector attempted a tool call")
    if not isinstance(result, dict):
        # The CLI omits structured_output when the answer never matched the
        # schema: worth one fresh attempt, like a malformed answer.
        failure = Rejected("inspector returned no answer matching the schema")
        failure.cost, failure.seconds = cost if isinstance(cost, (int, float)) else None, seconds
        raise failure
    if not isinstance(cost, (int, float)) or isinstance(cost, bool):
        cost = None
    try:
        verdict = _validate(json.dumps(result), token, file_id, sent)
    except InspectionFailed as e:
        e.cost, e.seconds = cost, seconds
        raise
    return verdict, model, cost, seconds


PLUGIN_ROOT = Path(__file__).resolve().parent.parent
