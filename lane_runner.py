"""Resident `claude` processes, one per lane, so a project turn stays warm.

The direct lane spawns a fresh `claude -p` per message and carries context in
a text log (see direct_session_watcher.py). A lane instead talks to a real
session -- which would mean replaying its whole transcript on every message,
measured at 8-12s of startup for the larger ones. So the process is kept
alive between messages instead: `claude -p --input-format stream-json` reads
one JSON user message per line and answers each on stdout, holding the
conversation in memory. The same three turns that cost 8-12s cold cost about
1-2s warm, because nothing is re-read at all.

Holding the pipe open buys one more thing: the turn can still be spoken to
while it runs. A message that lands mid-turn is written into the same stdin
rather than queued behind the reply, so "no, not that file" arrives in time
to matter -- see Resident._interject.

What stays honest about that trade: the transcript on disk is still the one
Claude Code writes, so the lane is the same conversation a terminal opens
with `claude --resume`. A resident is a cache of it, never a replacement.

The cost is that two writers must never touch one transcript. A resident
appends to it and never re-reads it; a `claude --resume` in tmux does both.
Run them together and the resident's next reply forks the transcript at its
own last node, quietly orphaning whatever was said in the terminal. So every
turn here is taken under a per-lane flock, and the handover script (bin/lane)
takes the same lock for as long as the terminal session is open. While it is
held, a lane message is answered "held in tmux" rather than forked behind the
user's back.

Residents are started on first use and reaped after IDLE_SECONDS, since each
one costs a few hundred MB of RSS to keep sitting there.
"""

import collections
import errno
import fcntl
import json
import os
import select
import signal
import subprocess
import time

import lanes
import usage_budget
from wa_watcher_common import (PipeReader, model_label, rate_limit_note,
                               rate_limit_summary, strip_rate_footer,
                               user_message_json, write_prompt_file)

# How long a resident may sit unused before it is shut down. Long enough to
# cover a back-and-forth with pauses for reading, short enough that three
# idle lanes are not permanently holding a gigabyte.
IDLE_SECONDS = 30 * 60

# How many residents may be warm at once. One, because this watcher runs under
# a systemd cgroup with a hard MemoryMax, and a resident (claude plus its MCP
# children) is a few hundred MB against a direct turn's own few hundred. Two
# warm lanes would reach the cap and hand the cgroup OOM killer the choice of
# which turn to destroy. Evicting the least recently used lane instead costs
# that lane a cold start -- seconds -- and costs it nothing else, since the
# transcript on disk is the conversation, not the process.
MAX_RESIDENTS = 1

# One lane turn's wall clock. Generous: a lane turn is project work (greps,
# file reads, a test run), not a chat reply.
TURN_TIMEOUT = 900

# How often a running turn looks for something more the user has said. Short,
# because the whole value of an interjection is arriving before the thing it
# was meant to stop -- and the check is one indexed sqlite query, not an API
# call. The turn loop also waits in steps of this, so it is what an idle
# resident costs in wakeups: one every two seconds while a turn is open, and
# none at all when no turn is.
INTERJECT_SECONDS = 2

# Compact before the window forces it. A compaction takes three to five
# minutes -- far past any WhatsApp turn's patience -- so the point of naming
# a number well under the limit is that it happens on a turn we choose,
# rather than in the middle of one the user is waiting on.
AUTOCOMPACT_TOKENS = "120000"

# Which model a lane resident runs. Unset, the CLI's default decides -- and a
# lane's transcript is shared with a terminal `claude --resume`, so pinning
# one here only changes who writes the next turn, not what is already in it.
LANES_MODEL = os.environ.get("WHATSAPP_LANES_MODEL", "").strip()
MODEL_ARGS = ["--model", LANES_MODEL] if LANES_MODEL else []

# A resident cannot change its flags between turns, so the sudo block is
# fixed for the lane's whole life. The direct lane's "reply GO" escalation is
# therefore direct-only; a lane that genuinely needs a privileged command is
# better served by the terminal, which is one `lane <prefix>` away.
SUDO_DISALLOWED_TOOLS = "Bash(sudo *) Bash(su *) Bash(pkexec *) Bash(doas *)"


class LaneHeld(Exception):
    """The lane's lock is held elsewhere -- i.e. the user is in tmux."""


class Resident:
    """One lane's live `claude` process, plus the pidfile that outs it."""

    def __init__(self, lane, system_prompt, log):
        self.lane = lane
        self.system_prompt = system_prompt
        self.log = log
        self.proc = None
        self.last_used = 0.0
        self.readers = []
        self.pending = collections.deque()
        self.stderr_tail = []

    @property
    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _next(self, timeout):
        """The next (tag, line) from the resident, or None if none arrived.

        (tag, None) says that stream ended. Lines already reassembled are
        handed out before anything waits, which is the point of owning the
        buffer: the wait only ever happens with no complete line in hand.
        """
        while not self.pending:
            open_readers = [r for r in self.readers if not r.eof]
            if not open_readers:
                return None
            ready, _, _ = select.select([r.fd for r in open_readers], [], [],
                                        timeout)
            if not ready:
                return None
            for reader in open_readers:
                if reader.fd not in ready:
                    continue
                self.pending.extend((reader.tag, ln) for ln in reader.read())
                if reader.eof:
                    if reader.tag == "out":
                        # Last words first: the caller reads the end of stdout
                        # as the death itself, and whatever stderr still has
                        # is the only explanation of it there will be.
                        self._drain_stderr()
                    self.pending.append((reader.tag, None))
        return self.pending.popleft()

    def _drain_stderr(self, grace=0.2):
        """Pick up what stderr has left once stdout has ended.

        Bounded by the grace period and only reached on the path where the
        resident is already dying, so it cannot delay a healthy turn.
        """
        for reader in self.readers:
            while reader.tag == "err" and not reader.eof:
                if not select.select([reader.fd], [], [], grace)[0]:
                    return
                self.pending.extend((reader.tag, ln) for ln in reader.read())

    def _write_system_prompt(self):
        """Drop the old file (a restart writes a fresh one) and return the
        path to the new one. Removed for good in stop()."""
        self._drop_system_prompt()
        self.sysprompt_path = write_prompt_file(self.system_prompt)
        return self.sysprompt_path

    def _drop_system_prompt(self):
        path, self.sysprompt_path = getattr(self, "sysprompt_path", None), None
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass

    def start(self):
        args = [
            "claude", "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--permission-mode", "bypassPermissions",
            "--autocompact", AUTOCOMPACT_TOKENS,
            "--disallowedTools", SUDO_DISALLOWED_TOOLS,
            # No MCP at all: not the local servers, not the account's
            # claude.ai connectors. Worth ~90 MB of this resident's RSS and
            # ~8k tokens of tool schemas on every turn -- and a lane turn is
            # usually cold-cache, so those tokens are paid at full price. The
            # lane prompt says where the local replacements are.
            "--strict-mcp-config",
            # Through a file, not argv: a resident lives for hours and its
            # whole command line is readable in `ps` for all of them.
            "--append-system-prompt-file", self._write_system_prompt(),
        ] + MODEL_ARGS + self.lane.claude_args()
        # Binary pipes, unbuffered: the reads are raw and the line splitting
        # is PipeReader's, so a text wrapper would only add a buffer nobody can
        # see into.
        self.proc = subprocess.Popen(
            args, cwd=self.lane.dir, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        )
        self.last_used = time.time()
        self.pending = collections.deque()
        self.stderr_tail = []
        self.readers = [PipeReader(self.proc.stdout, "out"),
                        PipeReader(self.proc.stderr, "err")]
        try:
            lanes.pid_path(self.lane.prefix).write_text(str(self.proc.pid))
        except OSError:
            pass
        self.log(f"[{self.lane.prefix}] resident started pid={self.proc.pid} "
                 f"({'resume' if self.lane.started else 'new session'} "
                 f"{self.lane.session})")

    def stop(self, why=""):
        """Shut the resident down cleanly: stream-json claude flushes and
        exits on a closed stdin, so that is tried before any signal."""
        proc, self.proc = self.proc, None
        readers, self.readers = self.readers, []
        self.pending = collections.deque()
        self._drop_system_prompt()
        try:
            lanes.pid_path(self.lane.prefix).unlink()
        except OSError:
            pass
        if proc is None:
            return
        if proc.poll() is not None:
            self._close_pipes(proc)
            return
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        self._close_pipes(proc)
        self.log(f"[{self.lane.prefix}] resident stopped{' -- ' + why if why else ''}")

    @staticmethod
    def _close_pipes(proc):
        """Hand the pipes back. The readers hold bare fd numbers, so this has
        to happen after they are dropped, or the next select() would be asking
        about a descriptor that has since been handed to something else."""
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass

    def _write(self, text):
        """Put one user message on the resident's stdin."""
        self.proc.stdin.write((user_message_json(text) + "\n").encode())
        self.proc.stdin.flush()

    def _interject(self, text):
        """Push another user message into the turn already running.

        The CLI reads stdin while it works, so this steers the turn rather
        than queueing behind it: measured, the new instruction takes hold at
        the next tool boundary -- it cannot cancel a tool already running,
        but it does decide what happens after it. Both messages are then
        answered by a single result event, which is why the loop below just
        keeps reading instead of expecting one result per message sent.
        """
        if not self.alive:
            return False
        try:
            self._write(text)
        except OSError as e:
            self.log(f"[{self.lane.prefix}] interjection not delivered: {e}")
            return False
        self.log(f"[{self.lane.prefix}] interjected mid-turn: {text[:120]}")
        return True

    def _drain_stale(self):
        """Whatever a previous turn left in the pipe, read before this one.

        An interjection written in the gap between the resident finishing a
        turn and this loop noticing cannot merge with that turn -- it starts
        a second one, whose result lands with nobody reading. Left there it
        would be picked up as the reply to the *next* message and every reply
        after that would be one behind. So it is collected here, before
        anything is sent, and handed back to be reported as the late answer
        it is rather than silently dropped or misattributed.
        """
        texts = []
        seen = False
        while True:
            # Nothing stale is the normal case, so the first look does not
            # wait at all. Once something *is* there, the rest of it is on
            # its way and worth a moment: the result line is the point, and
            # it may be a write behind the events in front of it.
            got = self._next(timeout=0.25 if seen else 0)
            if got is None:
                return texts
            seen = True
            tag, line = got
            if tag == "err":
                continue
            if line is None:
                self.stop("exited between turns")
                return texts
            try:
                event = json.loads(line.strip() or "{}")
            except json.JSONDecodeError:
                continue
            if event.get("type") == "result":
                text = (event.get("result") or "").strip()
                if text:
                    texts.append(text)

    def ask(self, text, on_progress, interjections=None):
        """Send one message, return the final reply text.

        `interjections` is an optional callable polled while the turn runs;
        anything it returns is pushed into the same turn (see _interject).

        The caller must already hold the lane lock: this appends to the
        transcript, which is the thing the lock protects.
        """
        stale = self._drain_stale() if self.alive else []
        if not self.alive:
            self.start()
        self._write(text)
        self.last_used = time.time()

        deadline = time.time() + TURN_TIMEOUT
        wait = INTERJECT_SECONDS if interjections else 30
        # Polled from the start, not after the first gap: two messages sent a
        # second apart should land in one turn rather than queue, which is
        # what the user meant by sending the second one.
        next_poll = time.time()
        last_text = None
        denied = []
        rate = {}
        # Which model the resident is running on. A lane is pinned by alias
        # if at all (LANES_MODEL), so the id in its own stream is the only
        # place that says which numbered version is answering.
        model = {}

        def finish(reply):
            if denied:
                shown = "; ".join(denied[:3])
                if len(denied) > 3:
                    shown += f"; and {len(denied) - 3} more"
                # The refusal comes back to the turn as a tool_result too, so
                # a reply that already accounts for it needs no second copy
                # from us -- this line is for the turn that quietly worked
                # around the block and never mentioned it.
                if "denied" not in reply.lower():
                    reply = f"{reply}\n\n(blocked mid-turn: {shown})"
            if stale:
                late = "\n\n".join(stale)
                reply = (f"(answered after the last reply had already gone out:"
                         f"\n\n{late}\n)\n\n{reply}")
            # A lane session sees its own past replies verbatim, footer and
            # all, so it learns to write one itself; drop that before adding
            # the live one, or every reply carries two.
            reply = strip_rate_footer(reply)
            note = rate_limit_note(rate.get("info"), always=True,
                                   model=model.get("id"))
            return f"{reply}\n\n{note}" if note else reply

        while True:
            if interjections is not None and time.time() >= next_poll:
                next_poll = time.time() + INTERJECT_SECONDS
                try:
                    extra = interjections()
                except Exception as e:  # a poll failure must not end the turn
                    self.log(f"[{self.lane.prefix}] interjection poll failed: {e}")
                    extra = []
                for more in extra:
                    self._interject(more)
                    deadline = max(deadline, time.time() + TURN_TIMEOUT)
            remaining = deadline - time.time()
            if remaining <= 0:
                # No way to cancel one turn without ending the process, so the
                # resident goes and the next message resumes from the
                # transcript -- which already holds everything it did get done.
                self.stop(f"turn exceeded {TURN_TIMEOUT}s")
                if last_text:
                    return finish(f"{last_text}\n\n(turn exceeded {TURN_TIMEOUT}s "
                                  f"and was stopped there -- above is the last "
                                  f"partial output)")
                return finish(f"(turn exceeded {TURN_TIMEOUT}s and was stopped "
                              f"before producing any reply text)")
            got = self._next(timeout=min(remaining, wait))
            if got is None:
                continue
            tag, line = got

            if tag == "err":
                # Kept rather than printed: it is only worth anything if the
                # process then dies, and it is what the log gets when it does.
                if line is not None:
                    self.stderr_tail.append(line)
                    del self.stderr_tail[:-20]
                continue

            if line is None:
                rc = self.proc.poll() if self.proc else None
                stderr = "\n".join(self.stderr_tail).strip()
                self.stop(f"exited rc={rc}")
                self.log(f"[{self.lane.prefix}] resident died rc={rc}: {stderr[:500]}")
                if last_text:
                    return finish(last_text)
                return finish(f"(lane {self.lane.prefix} exited: "
                              f"{stderr[:200] or 'no output'})")

            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = event.get("type")
            if etype == "system" and event.get("subtype") == "permission_denied":
                # A blocked tool call -- sudo, most likely, which is the one
                # thing a lane cannot escalate. Kept for the reply rather
                # than only logged: silently doing less than was asked is the
                # failure mode worth naming.
                note = ((event.get("message") or "").strip()
                        or f"{event.get('tool_name') or 'a tool'} was denied")
                if note not in denied:
                    denied.append(note)
                self.log(f"[{self.lane.prefix}] permission denied: {note}")
            elif etype == "system" and event.get("subtype") == "init":
                model["id"] = event.get("model") or model.get("id")
                if model.get("id"):
                    self.log(f"[{self.lane.prefix}] running on "
                             f"{model_label(model['id'])} ({model['id']})")
            elif etype == "assistant":
                model["id"] = event.get("message", {}).get("model") or model.get("id")
                for item in event.get("message", {}).get("content", []):
                    if item.get("type") == "tool_use":
                        on_progress(item)
                    elif item.get("type") == "text" and item.get("text", "").strip():
                        last_text = item["text"].strip()
            elif etype == "rate_limit_event":
                # Arrives just before the result: the account's usage, which
                # finish() turns into a footer once it is worth reading.
                rate["info"] = event.get("rate_limit_info")
                # Shared with the per-chat media budget, same as the direct
                # watcher does -- see usage_budget.note_windows.
                usage_budget.note_windows(rate["info"])
                summary = rate_limit_summary(rate["info"])
                if summary:
                    self.log(f"[{self.lane.prefix}] rate limits: {summary}")
            elif etype == "result":
                self.last_used = time.time()
                if (event.get("num_turns") == 0 and last_text is None
                        and not (event.get("result") or "").strip()):
                    # Not this message's turn. A session resumed after its
                    # resident was stopped with a background task running
                    # first answers that task's queued notification, as a
                    # turn that makes no call and ends empty; the reply to
                    # what was just sent is the result after it.
                    self.log(f"[{self.lane.prefix}] skipped an empty turn "
                             f"ahead of the reply (a queued notification)")
                    continue
                cost = event.get("total_cost_usd")
                if cost is not None:
                    self.log(f"[{self.lane.prefix}] turn cost: ${cost:.4f}")
                return finish((event.get("result") or "").strip()
                              or last_text or "(no response)")


class LaneRunner:
    """The watcher's handle on every lane: one resident each, started lazily."""

    def __init__(self, system_prompt_for, log):
        self.system_prompt_for = system_prompt_for
        self.log = log
        self.residents = {}

    def _resident(self, lane):
        res = self.residents.get(lane.prefix)
        # A dead resident restarts itself on its next turn, so "about to cost
        # a process" is `not alive`, not `not present` -- make room for that
        # case too, or an evicted lane coming back would leave two warm.
        if res is None or not res.alive:
            self._evict_for(lane.prefix)
        if res is None:
            res = Resident(lane, self.system_prompt_for(lane), self.log)
            self.residents[lane.prefix] = res
        return res

    def _evict_for(self, prefix):
        """Make room under MAX_RESIDENTS before starting another resident."""
        while True:
            warm = [
                (r.last_used, p)
                for p, r in self.residents.items()
                if p != prefix and r.alive
            ]
            if len(warm) < MAX_RESIDENTS:
                return
            _, oldest = min(warm)
            self.residents[oldest].stop(f"evicted for {prefix}")

    def ask(self, lane, text, on_progress, interjections=None):
        """One lane turn, under the lane's lock.

        Raises LaneHeld when the lock is taken, which means a terminal has
        the session open and answering here would fork its transcript.
        """
        fd = os.open(str(lanes.lock_path(lane.prefix)), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                if e.errno in (errno.EACCES, errno.EAGAIN):
                    # Someone else holds it -- and if that someone killed our
                    # resident on the way in, forget it so the next turn after
                    # the handover starts a fresh one against the transcript
                    # the terminal has been extending.
                    res = self.residents.get(lane.prefix)
                    if res is not None and not res.alive:
                        res.stop()
                    raise LaneHeld(lane.prefix)
                raise
            return self._resident(lane).ask(text, on_progress, interjections)
        finally:
            os.close(fd)

    def reap_idle(self, now=None):
        """Shut down residents nobody has spoken to in a while."""
        now = now or time.time()
        for prefix, res in list(self.residents.items()):
            if not res.alive:
                continue
            if now - res.last_used >= IDLE_SECONDS:
                res.stop(f"idle {IDLE_SECONDS // 60}m")

    def stop_all(self):
        for res in list(self.residents.values()):
            res.stop("watcher shutting down")


def _running(pid):
    """False once the process is gone -- including once it is only a zombie.

    kill(pid, 0) still succeeds on a zombie, and the resident usually is one
    for a moment: its parent is the watcher, which only reaps it on its next
    poll. Without this the handover would wait out the whole timeout every
    time, for a process that already ended.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def kill_resident(prefix, timeout=15):
    """End another process's resident for this lane, from its pidfile.

    Used by the handover script, which is not the watcher and so cannot close
    the resident's stdin -- it does not own the pipe. SIGTERM does the same
    job from outside: a stream-json claude flushes and exits on it.
    """
    path = lanes.pid_path(prefix)
    try:
        pid = int(path.read_text().strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        path.unlink(missing_ok=True)
        return None
    except PermissionError:
        return pid
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _running(pid):
            break
        time.sleep(0.2)
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    path.unlink(missing_ok=True)
    return pid
