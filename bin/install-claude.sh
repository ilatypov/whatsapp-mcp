#!/usr/bin/env bash
# Lend this project's skills, agents, commands and memory to Claude Code by
# symlinking them where it looks for them -- ~/.claude for the ones that serve
# every project, ./.claude for the ones that only serve this one.
#
#   bin/install-claude.sh [--dry-run] [project-dir]
#
# The project declares what it lends in claude-assets.conf (see that file for
# the format); this script is generic and can be pointed at any project that
# has one. Nothing is ever copied: a skill has exactly one copy, in the
# checkout that owns it, so editing it is editing the installed one and no
# second project has to carry a duplicate.
#
# It is deliberately the same shape as ~/spells/bin/install.sh, which does
# this for the personal spells directory: same link/--dry-run behaviour, and
# the same rule for cleaning up -- each installer only ever removes links
# that point into its own source tree, so the two cannot fight over
# ~/.claude/skills even though they both write into it.

set -euo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
DRY_RUN=0
args=()
for arg in "$@"; do
    case "$arg" in
        --dry-run|-n) DRY_RUN=1 ;;
        *) args+=("$arg") ;;
    esac
done
PROJECT_DIR="$(cd "${args[0]:-$SELF_DIR/..}" && pwd)"
MANIFEST="$PROJECT_DIR/claude-assets.conf"

say() { echo "$@"; }

link() {
    local src="$1" dst="$2"
    if [[ -e "$src" || -L "$src" ]]; then :; else
        say "warning: $src is declared but missing, skipping" >&2
        return
    fi
    if [[ $DRY_RUN -eq 1 ]]; then
        say "would link: $dst -> $src"
    else
        mkdir -p "$(dirname "$dst")"
        ln -sfn "$src" "$dst"
        say "linked: $dst -> $src"
    fi
}

# ~/.claude/projects/<slug>/memory, where the slug is the project's path with
# its separators flattened to dashes -- the same naming Claude Code uses for a
# session transcript (see lanes.py).
memory_link_path() {
    echo "$CLAUDE_DIR/projects/${PROJECT_DIR//\//-}/memory"
}

install_memory() {
    local src="$PROJECT_DIR/$1" dst
    dst="$(memory_link_path)"
    if [[ $DRY_RUN -eq 0 ]]; then
        mkdir -p "$src"
    fi
    if [[ -L "$dst" ]]; then
        link "$src" "$dst"
        return
    fi
    if [[ -d "$dst" ]]; then
        # A real directory Claude Code made before anyone declared one here.
        # Its contents are the memory itself, so they move rather than being
        # overwritten -- and only when there is nothing to overwrite.
        if [[ -n "$(ls -A "$src" 2>/dev/null)" ]]; then
            say "warning: both $dst and $src hold memory files; not merging." >&2
            say "         move them by hand, then rerun." >&2
            return
        fi
        if [[ $DRY_RUN -eq 1 ]]; then
            say "would move: $dst/* -> $src, then link"
        else
            cp -a "$dst/." "$src/" 2>/dev/null || true
            mv "$dst" "$dst.pre-link.$(date +%Y%m%d%H%M%S)"
            say "moved existing memory into $src (old dir kept as $dst.pre-link.*)"
        fi
    fi
    link "$src" "$dst"
}

# Anything this project links that is no longer declared, or whose source is
# gone. Scoped to links pointing into $PROJECT_DIR, so another installer's
# links (and hand-made ones) are left alone.
declare -A wanted

cleanup() {
    local dir="$1"
    [[ -d "$dir" ]] || return 0
    local link_path target
    for link_path in "$dir"/*; do
        [[ -L "$link_path" ]] || continue
        target="$(readlink "$link_path")"
        case "$target" in
            "$PROJECT_DIR"/*) ;;
            *) continue ;;
        esac
        if [[ -n "${wanted[$link_path]:-}" && -e "$target" ]]; then
            continue
        fi
        if [[ $DRY_RUN -eq 1 ]]; then
            say "would remove stray link: $link_path -> $target"
        else
            rm "$link_path"
            say "removed stray link: $link_path -> $target"
        fi
    done
}

[[ -f "$MANIFEST" ]] || { echo "no manifest: $MANIFEST" >&2; exit 2; }

while read -r scope path _rest; do
    [[ -n "${scope:-}" ]] || continue
    [[ "${scope:0:1}" == "#" ]] && continue
    case "$scope" in
        memory)
            install_memory "$path"
            ;;
        global|project)
            kind="$(dirname "$path")"          # skills, agents, commands
            name="$(basename "$path")"
            if [[ "$scope" == "global" ]]; then
                dst="$CLAUDE_DIR/$kind/$name"
            else
                dst="$PROJECT_DIR/.claude/$kind/$name"
            fi
            wanted["$dst"]=1
            link "$PROJECT_DIR/$path" "$dst"
            ;;
        *)
            say "warning: unknown scope '$scope' for $path, skipping" >&2
            ;;
    esac
done < "$MANIFEST"

for kind in skills agents commands; do
    cleanup "$CLAUDE_DIR/$kind"
    cleanup "$PROJECT_DIR/.claude/$kind"
done

say "done."
