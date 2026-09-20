"""Resident `claude` processes, one per lane, so a project turn stays warm.

The direct lane spawns a fresh `claude -p` per message and carries context in
a text log (see direct_session_watcher.py). A lane instead talks to a real
session -- which would mean replaying its whole transcript on every message,
measured at 8-12s of startup for the larger ones. So the process is kept
alive between messages instead: `claude -p --input-format stream-json` reads
one JSON user message per line and answers each on stdout, holding the
conversation in memory. The same three turns that cost 8-12s cold cost about
1-2s warm, because nothing is re-read at all.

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

import errno
import fcntl
import json
import os
import queue
import signal
import subprocess
import threading
import time

import lanes

# How long a resident may sit unused before it is shut down. Long enough to
# cover a back-and-forth with pauses for reading, short enough that three
# idle lanes are not permanently holding a gigabyte.
IDLE_SECONDS = 30 * 60

# One lane turn's wall clock. Generous: a lane turn is project work (greps,
# file reads, a test run), not a chat reply.
TURN_TIMEOUT = 900

# Compact before the window forces it. A compaction takes three to five
# minutes -- far past any WhatsApp turn's patience -- so the point of naming
# a number well under the limit is that it happens on a turn we choose,
# rather than in the middle of one the user is waiting on.
AUTOCOMPACT_TOKENS = "120000"

# A resident cannot change its flags between turns, so the sudo block is
# fixed for the lane's whole life. The direct lane's "reply GO" escalation is
# therefore direct-only; a lane that genuinely needs a privileged command is
# better served by the terminal, which is one `lane <prefix>` away.
SUDO_DISALLOWED_TOOLS = "Bash(sudo *) Bash(su *) Bash(pkexec *) Bash(doas *)"


class LaneHeld(Exception):
    """The lane's lock is held elsewhere -- i.e. the user is in tmux."""


def _user_message(text):
    return json.dumps({
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    })


class Resident:
    """One lane's live `claude` process, plus the pidfile that outs it."""

    def __init__(self, lane, system_prompt, log):
        self.lane = lane
        self.system_prompt = system_prompt
        self.log = log
        self.proc = None
        self.last_used = 0.0
        self.events = queue.Queue()
        self.stderr_tail = []

    @property
    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _pump(self, stream, sink, tag):
        """Move a pipe into a queue, line by line, until it ends.

        The reads have to happen off the main loop because they must not be
        skipped: a select() on the file descriptor cannot see bytes Python has
        already pulled into the stream's own buffer, so a turn whose two
        events arrived in one read would sit waiting for data that was in
        hand. A thread reading blindly has no such blind spot, and gives the
        turn timeout something it can actually interrupt.
        """
        try:
            for line in stream:
                sink.put((tag, line))
        except (OSError, ValueError):
            pass
        finally:
            sink.put((tag, None))

    def start(self):
        args = [
            "claude", "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--permission-mode", "bypassPermissions",
            "--autocompact", AUTOCOMPACT_TOKENS,
            "--disallowedTools", SUDO_DISALLOWED_TOOLS,
            "--append-system-prompt", self.system_prompt,
        ] + self.lane.claude_args()
        self.proc = subprocess.Popen(
            args, cwd=self.lane.dir, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
        )
        self.last_used = time.time()
        self.events = queue.Queue()
        self.stderr_tail = []
        for stream, tag in ((self.proc.stdout, "out"), (self.proc.stderr, "err")):
            threading.Thread(target=self._pump, args=(stream, self.events, tag),
                             daemon=True).start()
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
        try:
            lanes.pid_path(self.lane.prefix).unlink()
        except OSError:
            pass
        if proc is None or proc.poll() is not None:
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
        self.log(f"[{self.lane.prefix}] resident stopped{' -- ' + why if why else ''}")

    def ask(self, text, on_progress):
        """Send one message, return the final reply text.

        The caller must already hold the lane lock: this appends to the
        transcript, which is the thing the lock protects.
        """
        if not self.alive:
            self.start()
        self.proc.stdin.write(_user_message(text) + "\n")
        self.proc.stdin.flush()
        self.last_used = time.time()

        deadline = time.time() + TURN_TIMEOUT
        last_text = None
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                # No way to cancel one turn without ending the process, so the
                # resident goes and the next message resumes from the
                # transcript -- which already holds everything it did get done.
                self.stop(f"turn exceeded {TURN_TIMEOUT}s")
                if last_text:
                    return (f"{last_text}\n\n(turn exceeded {TURN_TIMEOUT}s and was "
                            f"stopped there -- above is the last partial output)")
                return (f"(turn exceeded {TURN_TIMEOUT}s and was stopped before "
                        f"producing any reply text)")
            try:
                tag, line = self.events.get(timeout=min(remaining, 30))
            except queue.Empty:
                continue

            if tag == "err":
                # Kept rather than printed: it is only worth anything if the
                # process then dies, and it is what the log gets when it does.
                if line is not None:
                    self.stderr_tail.append(line)
                    del self.stderr_tail[:-20]
                continue

            if line is None:
                rc = self.proc.poll() if self.proc else None
                stderr = "".join(self.stderr_tail).strip()
                self.stop(f"exited rc={rc}")
                self.log(f"[{self.lane.prefix}] resident died rc={rc}: {stderr[:500]}")
                if last_text:
                    return last_text
                return f"(lane {self.lane.prefix} exited: {stderr[:200] or 'no output'})"

            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = event.get("type")
            if etype == "assistant":
                for item in event.get("message", {}).get("content", []):
                    if item.get("type") == "tool_use":
                        on_progress(item)
                    elif item.get("type") == "text" and item.get("text", "").strip():
                        last_text = item["text"].strip()
            elif etype == "result":
                self.last_used = time.time()
                cost = event.get("total_cost_usd")
                if cost is not None:
                    self.log(f"[{self.lane.prefix}] turn cost: ${cost:.4f}")
                return (event.get("result") or "").strip() or last_text or "(no response)"


class LaneRunner:
    """The watcher's handle on every lane: one resident each, started lazily."""

    def __init__(self, system_prompt_for, log):
        self.system_prompt_for = system_prompt_for
        self.log = log
        self.residents = {}

    def _resident(self, lane):
        res = self.residents.get(lane.prefix)
        if res is None:
            res = Resident(lane, self.system_prompt_for(lane), self.log)
            self.residents[lane.prefix] = res
        return res

    def ask(self, lane, text, on_progress):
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
            return self._resident(lane).ask(text, on_progress)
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
