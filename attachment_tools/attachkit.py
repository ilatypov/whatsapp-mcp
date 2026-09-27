"""Shared plumbing for the watcher attachment makers.

These scripts exist so a watcher's bot can *produce* a file to attach without
being handed a general-purpose shell. A watcher that runs its bot under an
allowlist (wa_watcher_common.AUTHORING_TOOLS) names these scripts by path; it
does not allow `python`, `sh`, `pip` or anything else with a free-form
argument, because an interpreter with arbitrary arguments is arbitrary code
execution wearing a different hat.

Two rules keep that narrowing real, and both live here rather than in each
script:

  * the output path is never model-controlled -- the caller passes a bare
    name, and we place it inside ATTACH_DIR ourselves;
  * every input path must already sit inside a directory the bot is
    supposed to be reading from, so a spec file cannot smuggle in
    /etc/shadow or a private key by naming it.
"""

import ast
import json
import os
import re
import sys

# Resolved from this file's real location rather than hardcoded, so the
# scripts keep working through the ~/.venvs/pdf/bin symlinks they are invoked
# by while the repo they belong to can live anywhere. Not configurable by
# environment variable on purpose: these two roots are the whole sandbox, and
# a caller that could move them could read and write anywhere.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
ATTACH_DIR = os.path.join(REPO_ROOT, "attachments")
# Where the bridge saves media downloaded out of a chat. Allowed as an input
# root so a generated PDF can embed a photo someone actually posted.
MEDIA_ROOT = os.path.join(REPO_ROOT, "whatsapp-bridge", "store")
INPUT_ROOTS = (ATTACH_DIR, MEDIA_ROOT)

SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def die(msg):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(2)


def script_help(path):
    """The help text written at the top of one of these scripts.

    Not `__doc__`: the two-line shell polyglot each of them starts with is
    itself a string literal, so Python takes *that* as the module docstring
    and the real help is the statement after it. Parsed rather than sliced,
    so it keeps working if a script ever loses the polyglot.
    """
    with open(path, encoding="utf-8") as f:
        body = ast.parse(f.read()).body
    leading = []
    for node in body:
        if (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            leading.append(node.value.value)
        else:
            break
    return (leading[-1] if leading else "").strip()


def help_wanted():
    """Print the calling script's own help when asked for it, and exit.

    One convention across every tool here, so a caller that has forgotten a
    spec key reads the answer off the script instead of guessing -- and so
    the skill files can be generated from this same text rather than keeping
    a second copy of it that drifts out of date.
    """
    if not any(a in ("-h", "--help", "help") for a in sys.argv[1:]):
        return
    path = sys._getframe(1).f_globals.get("__file__") or sys.argv[0]
    print(script_help(os.path.realpath(path)) or "no help written for this one")
    sys.exit(0)


def output_path(name, ext):
    """Turn a caller-supplied name into a path inside ATTACH_DIR.

    Any directory part is discarded rather than rejected: the point is that
    there is no argument these scripts accept that writes outside
    ATTACH_DIR, not that the caller gets told off for trying.
    """
    base = SAFE_NAME_RE.sub("-", os.path.basename(name)).strip("-.")
    if not base:
        base = "attachment"
    if not base.lower().endswith(f".{ext}"):
        base = f"{base}.{ext}"
    os.makedirs(ATTACH_DIR, exist_ok=True)
    return os.path.join(ATTACH_DIR, base)


def input_path(path, what="input file"):
    """Resolve a caller-supplied input path, refusing anything outside the
    directories the bot is meant to be reading from."""
    real = os.path.realpath(os.path.expanduser(path))
    if not any(real == r or real.startswith(r + os.sep) for r in INPUT_ROOTS):
        die(f"{what} must be under {ATTACH_DIR} or {MEDIA_ROOT}: {path}")
    if not os.path.isfile(real):
        die(f"no such {what}: {path}")
    return real


def load_spec(path):
    with open(input_path(path, "spec file"), encoding="utf-8") as f:
        text = f.read()
    try:
        spec = json.loads(text)
    except json.JSONDecodeError as e:
        die(f"spec is not valid JSON ({e}); write it with the Write tool as JSON")
    if not isinstance(spec, dict):
        die("spec must be a JSON object")
    return spec


def report(path):
    """Print the finished file's path, which is what the caller puts on its
    ATTACH: line."""
    size = os.path.getsize(path)
    print(path)
    print(f"({size} bytes)", file=sys.stderr)
