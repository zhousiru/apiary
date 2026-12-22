"""The swarm supervisor: apiary's host for agy's wake engine (wake.py).

One process per swarm. Posts are evaluated when they are appended
(store.Swarm.append -> wake.evaluate): a parked member a post concerns is set
working and rung (`rings` on its row). The supervisor delivers rings the way
agy's registry does, and runs each worker's turns as headless harness
invocations (claude -p / codex exec / agy --input-format stream-json):

- a ring starts a turn whose message is agy's pointer, `[swarm] new board
  message #N` (one line per ring); the member reads the board itself;
- the first turn's message is the row's `first_message` (agy's workerBriefing,
  with the copy / fork sentences), a model switch's is the row's `notice`;
- at every turn start the head hook runs: agy's `[quota]` low-quota warning
  (first turn, and after a model change) and the Nudge line (`[board] the
  latest message is #H (you have read up to #R). ...` / `[board] nothing has
  been posted yet. ...`), appended to the turn's message;
- inside the turn the harness hooks (hooks.py) nudge at each step, end the
  turn after swarm_wait, and park the member when the turn ends (ParkOnStop,
  delivering a ring at once when posts already call on it);
- when the turn's process exits the supervisor applies the same rules again
  (they are idempotent; harnesses without hooks rely on them): ParkOnStop for
  a turn that ended, CheckStop without blocking for a failed one; a turn that
  failed on quota pauses its member until the quota resets or its model
  changes (wake.quota_hold): rings are kept, and the member is resumed then;
- while turns run, the quota numbers they report are followed: once the plan
  the coordinator runs on is down to its reserve, raised by what it burns in two
  minutes (quota.burn_margin), its workers' turns end after their current step
  (the step hook) and none starts until the reset; under half the reserve a
  turn is interrupted at once; a long conversation whose prompt cache would not
  outlive that pause is compacted first, while the cache still serves it and
  the plan is above its reserve (compacts); a pause longer than a 5-hour window
  is told to the coordinator, for the user to choose (tell_long);
- a member told to change its model ends its turn after its step, has a long
  conversation compacted on the old one, and goes on on the new one (switch.py);
- a nudge (a post naming a working member) never interrupts a turn; it rings
  a member whose turn is not running (agy's idle probe);
- Codex coordinators get their rings queued into their own session (`codex
  queue`), with ParkOnStop applied when one of their turns ends; while their
  own model is out of quota the rings wait for its reset;
- timers for members that asked for one (the monitor's cron, apiary only);
- the web board (agy's swarm_board sidecar) on a local port.

Quota numbers the harnesses report (Claude rate_limit_event, Codex rollout
rate_limits; agy's `agy usage` after a failed turn) are recorded after every
turn (quota.py).
"""

from __future__ import annotations

import fcntl
import os
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from . import adapters, board, grants, models, quota, switch, texts, view, wake
from .clock import parse_board_time
from .hooks import WAIT_CONSUMED
from .store import Swarm, live_workers, now, state_root, swarm_path

SCRIPTS = Path(__file__).resolve().parents[1]
SKILL_DIR = SCRIPTS.parent
BIN = SCRIPTS / "swarm"
HOOK = SCRIPTS / "hook"
WEB_DIR = SKILL_DIR / "web"
MAX_RUNNING = int(os.environ.get("APIARY_MAX_RUNNING", "16"))
QUOTA_WATCH_S = float(os.environ.get("APIARY_QUOTA_WATCH", "5"))
COMPACT_TIMEOUT_S = 600.0
IDLE_EXIT_S = float(os.environ.get("APIARY_IDLE_EXIT", "120"))


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def _read(path: Path) -> str:
    try:
        return path.read_text()
    except FileNotFoundError:
        return ""


def system_prompt(sw: Swarm, name: str, m: dict) -> str:
    """The worker prompt section: apiary's shell-tool
    preface, agy's default worker prompt, agy's per-member channels paragraph;
    the monitor's instructions for the monitor."""
    text = _read(SKILL_DIR / "references" / "worker.md")
    text = text.replace("{{channels}}", texts.worker_channels_paragraph(m.get("channels")))
    if board.role_of(name, m) == "monitor":
        text += "\n\n" + _read(SKILL_DIR / "references" / "monitor.md")
    return (text.replace("{{name}}", name).replace("{{bin}}", str(BIN))
            .replace("{{swarm}}", sw.id).replace("{{swarm_dir}}", str(sw.dir)))


def hook_prefix() -> str:
    """The shell command the harness hooks run ("" with APIARY_NO_HOOKS)."""
    if os.environ.get("APIARY_NO_HOOKS"):
        return ""
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(HOOK))}"


def record_quota(harness: str, res: dict) -> dict | None:
    """Keep the numbers a turn reported; returns them."""
    rec = None
    if res.get("rate_limit"):
        rec = quota.from_claude(res["rate_limit"], res.get("rate_limit_t") or 0)
    if res.get("rate_limits"):
        rec = quota.from_codex(res["rate_limits"], res.get("rate_limits_t") or 0)
    if res.get("agy_usage"):
        rec = dict(res["agy_usage"])
        if res.get("quota") and rec.get("credits"):
            # agy's useG1Credits was on, yet the turn failed on quota ("Individual quota
            # reached"): credits do not pay for this account; say so until the windows reset
            rec["credits"] = False
            resets = [float(w.get("resets_at") or 0) for w in rec.get("windows") or [] if w["remaining"] <= 0]
            rec["credits_failed_until"] = max(resets or [0.0]) or time.time() + 5 * 3600
    quota.record(harness, rec)
    return rec


class Supervisor:
    def __init__(self, sw: Swarm):
        self.sw = sw
        self.procs: dict[str, dict] = {}
        self.web: subprocess.Popen | None = None
        self.web_started = 0.0
        self.web_lan = False
        self.idle_since = 0.0
        self.stop = False
        self.last_coord_queue = 0.0
        self.coord_turn: str | None = None
        self.quota_watched = 0.0
        self.burn: dict[str, list[tuple[float, float, float]]] = {}  # model -> (t, 5-hour left, reset)
        self.agy_usage: threading.Thread | None = None

    # ------------------------------------------------------------- lifecycle
    def run(self) -> int:
        lock = os.open(self.sw.dir / ".supervisor.lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another supervisor holds the lock; exiting")
            return 0
        os.ftruncate(lock, 0)
        os.write(lock, str(os.getpid()).encode())
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stop", True))
        signal.signal(signal.SIGINT, lambda *_: setattr(self, "stop", True))
        log(f"supervisor {os.getpid()} up for swarm {self.sw.id}")
        self.adopt()
        self.start_web()
        try:
            while not self.stop:
                try:
                    if self.tick():
                        break
                except Exception:  # noqa: BLE001 — keep the swarm alive
                    log("tick failed:\n" + traceback.format_exc())
                time.sleep(0.5)
        finally:
            if self.web and self.web.poll() is None:
                self.web.terminate()
            with self.sw.edit() as d:
                d["board_url"] = ""
            log("supervisor exiting")
        return 0

    def adopt(self) -> None:
        """After a restart: keep tracking live worker processes; a turn that ended
        while no supervisor ran is settled from its log, like any other (its
        conversation, its quota), and without a result it was interrupted."""
        for n, m in self.sw.load()["members"].items():
            pid = int(m.get("pid") or 0)  # (a rung member is working with no pid: that is not a turn)
            if n == "coordinator" or board.is_killed(m) or not pid:
                continue
            p = {"pid": pid, "popen": None, "log": Path(m["turn_log"]) if m.get("turn_log") else None,
                 "kind": m.get("turn_kind", "resume"), "started": now()}
            if view.pid_alive(pid):
                self.procs[n] = p
                log(f"adopted running turn of {n} (pid {pid})")
            else:
                self.turn_ended(n, p, -1, unseen=True)

    # ------------------------------------------------------------- web board
    def start_web(self) -> None:
        node = shutil.which("node")
        if os.environ.get("APIARY_NO_WEB") or not node or not (WEB_DIR / "main.mjs").exists():
            return
        d = self.sw.load()
        # apiary: `swarm board --lan true` puts the board on the network (the
        # coordinator asks for it; no environment variable, no port forward)
        self.web_lan = bool(d.get("board_lan"))
        host = "0.0.0.0" if self.web_lan else os.environ.get("APIARY_BOARD_HOST", "127.0.0.1")
        port = int(d.get("board_port") or 0)
        if not port or not _port_free(host, port):
            port = int(os.environ.get("APIARY_BOARD_PORT") or 0) or _free_port(host)
        token = d.get("board_token") or secrets.token_urlsafe(12)
        env = {**os.environ,
               "ANTIGRAVITY_SIDECAR_APP_DATA_DIR": str(state_root()),
               "ANTIGRAVITY_CONVERSATION_ID": self.sw.id,
               "ANTIGRAVITY_SIDECAR_WEB_PORT": str(port),
               "APIARY_BOARD_HOST": host, "APIARY_BOARD_TOKEN": token,
               "SWARM_OVERVIEW": "true", "SWARM_GRAPH_TAB": "true", "SWARM_RAW_TAB": "true"}
        out = open(self.sw.logs / "board.log", "ab")
        self.web = subprocess.Popen([node, str(WEB_DIR / "main.mjs")], cwd=str(WEB_DIR), env=env,
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                    start_new_session=True)
        self.web_started = now()
        public = os.environ.get("APIARY_BOARD_PUBLIC_HOST") or (lan_ip() if self.web_lan else "") or \
            ("localhost" if host in ("127.0.0.1", "0.0.0.0", "::") else host)
        url = f"http://{public}:{port}/?conversationId={self.sw.id}&t={token}"
        with self.sw.edit() as dd:
            dd["board_port"], dd["board_token"], dd["board_url"] = port, token, url
            dd["board_lan_applied"] = self.web_lan
        log(f"web board on {url}")

    # ------------------------------------------------------------- main loop
    def tick(self) -> bool:
        if self.web and self.web.poll() is not None and now() - self.web_started > 5:
            log("web board exited; restarting")
            self.start_web()
        elif self.web and self.web.poll() is None and bool(self.sw.load().get("board_lan")) != self.web_lan:
            log("board network access changed; restarting the web board")
            self.web.terminate()
            try:
                self.web.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.web.kill()
            self.start_web()
        self.reap()
        data = self.sw.load()
        self.enforce_kills(data)
        self.watch_quota(data)
        self.schedule(data)
        self.notify_coordinator(data)
        if not live_workers(data) and not self.procs:
            self.idle_since = self.idle_since or now()
            return now() - self.idle_since > IDLE_EXIT_S
        self.idle_since = 0.0
        return False

    def enforce_kills(self, data: dict) -> None:
        for n in list(self.procs):
            if board.is_killed(data["members"].get(n, {})):
                pid = self.procs[n]["pid"]
                try:
                    os.killpg(pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass

    def reap(self) -> None:
        for n, p in list(self.procs.items()):
            rc = None
            if p["popen"] is not None:
                rc = p["popen"].poll()
                if rc is None:
                    self.limit_compaction(n, p)
                    continue
            elif view.pid_alive(p["pid"]):
                self.limit_compaction(n, p)
                continue
            else:
                rc = -1
            del self.procs[n]
            try:
                self.turn_ended(n, p, rc)
            except Exception:  # noqa: BLE001
                log(f"turn_ended({n}) failed:\n" + traceback.format_exc())

    # ------------------------------------------------------------- the reserve
    def watch_quota(self, data: dict) -> None:
        """Follow the quota of running turns, and have the step hook end them
        once their plan is down to its reserve."""
        if now() - self.quota_watched < QUOTA_WATCH_S:
            return
        self.quota_watched = now()
        shared = {}
        for n, p in self.procs.items():
            m = data["members"].get(n) or {}
            harness = models.harness_of(m)
            lines = quota.reserve_lines(data, harness)
            if not lines or board.is_killed(m):
                continue
            shared[n] = lines
            ad = adapters.ADAPTERS.get(harness)
            rec = ad.live_quota(p["log"], m.get("conversation_id") or "") if ad and p.get("log") else None
            if rec and rec["t"] > p.get("quota_t", 0):
                p["quota_t"] = rec["t"]
                quota.record(harness, rec)
            if harness == "agy" and not (self.agy_usage and self.agy_usage.is_alive()):
                # its turns report nothing: `agy usage`, at most every AGY_REFRESH_S, takes seconds
                self.agy_usage = threading.Thread(target=quota._refresh_agy, daemon=True)
                self.agy_usage.start()
        for model in {data["members"][n].get("model") or "" for n in shared}:
            self.track_burn(model)
        for n, lines in shared.items():
            m, p = data["members"][n], self.procs[n]
            model = m.get("model") or ""
            if quota.reserve_pause(model, [x / 2 for x in lines], now()):
                self.interrupt(n, m, p, lines)
                continue
            if p["kind"] == "compact" or m.get("quota_stop"):
                continue
            pause = self.reserve_pause(model, lines)
            if pause:
                with self.sw.edit() as d:
                    d["members"][n]["quota_stop"] = pause
                    self.tell_long(d, pause)
                log(f"{n}: {pause['left']:.0%} of the quota is left; its turn ends after this step")

    def track_burn(self, model: str) -> None:
        left = quota.short_left(model, now())
        if left:
            quota.track_burn(self.burn.setdefault(model, []), left)

    def reserve_pause(self, model: str, lines: list[float] | None) -> dict | None:
        """The reserve's pause of a worker on `model`, raised by the plan's burn."""
        burn = self.burn.get(model) or []
        margin = quota.burn_margin(burn) if burn and now() - burn[-1][0] < quota.BURN_SPAN_S else 0.0  # else idle
        pause = quota.reserve_pause(model, quota.raised(lines, margin), now())
        if pause:
            pause["floor"] = lines
        return pause

    def interrupt(self, n: str, m: dict, p: dict, lines: list[float]) -> None:
        """Under half the reserve: a reply in flight would eat into the coordinator's
        part, so the turn (or compaction) stops now instead of after its step."""
        if p.get("interrupted"):
            if now() - p["interrupted"] > 20:
                sig = signal.SIGTERM
            else:
                return
        else:
            sig = signal.SIGINT
            p["interrupted"] = now()
            if p["kind"] != "compact":
                stop = m.get("quota_stop") or self.reserve_pause(m.get("model") or "", lines)
                if stop:
                    stop["done"] = True
                    with self.sw.edit() as d:
                        d["members"][n]["quota_stop"] = stop
                        self.tell_long(d, stop)
            log(f"{n}: under half the quota reserve; stopping its "
                + ("compaction" if p["kind"] == "compact" else "turn") + " now")
        try:
            os.killpg(p["pid"], sig)
        except (ProcessLookupError, PermissionError):
            pass

    # ------------------------------------------------------------- compaction
    @staticmethod
    def compacts(m: dict, pause: dict) -> bool:
        """Whether to compact a member's conversation before this pause: it is long,
        and its prompt cache is still there but will not be at the resume."""
        ad = adapters.ADAPTERS.get(models.harness_of(m))
        if ad is None or not ad.compacted_mark or not m.get("started") or not m.get("turn_log") or \
                m.get("turn_kind") == "compact" or m.get("revive"):  # revive: another model has no cache of it
            return False
        ended = float(m.get("turn_ended") or 0)
        if not now() - ended < ad.cache_s <= pause["until"] + quota.RESET_GRACE_S - ended:
            return False
        if not quota.can_compact(pause.get("model") or m.get("model") or "", pause.get("floor"), now()):
            return False  # what is left is the coordinator's
        return ad.context_tokens(Path(m["turn_log"]), m.get("conversation_id") or "") >= switch.COMPACT_MIN_TOKENS

    def start_compaction(self, n: str) -> None:
        sw = self.sw
        with sw.locked():
            data = sw.load()
            m = data["members"][n]
            if m.get("quota_pause"):
                m["quota_pause"].pop("compact", None)  # tried once: a failure leaves a plain pause
            if m.get("switch"):
                m["switch"]["tried"] = True
            ad = adapters.ADAPTERS[models.harness_of(m)]
            stem = f"{n}.{int(m.get('turns') or 0)}.compact"
            try:
                p = self.spawn(n, m, data, ad, "compact", m.get("conversation_id") or "", "/compact", stem)
            except OSError as e:
                sw.save(data)
                log(f"{n}: could not compact: {e}")
                return
            m.update({"pid": p.pid, "turn_kind": "compact", "compact_step": False,
                      "turn_log": str(sw.logs / f"{stem}.log"), "turn_started": now()})
            sw.save(data)
        log(f"{n}: compacting before the {'model switch' if m.get('switch') else 'pause'}, pid {p.pid}")

    def switch_model(self, n: str) -> bool:
        """Take a member that is not mid-turn a step on in its switch; whether that runs a process."""
        with self.sw.edit() as d:
            m = d["members"][n]
            if not m.get("switch"):
                return False
            compact = switch.compacts(m, quota.reserve_lines(d, models.harness_of(m)))
            if not compact:
                log(f"{n}: {m.get('model')} -> {m['switch']['model']}")
                switch.apply(self.sw, n, m)
        if compact:
            self.start_compaction(n)
        return compact

    @staticmethod
    def limit_compaction(n: str, p: dict) -> None:
        """A compaction that hangs must not hold its member past the reset."""
        if p["kind"] == "compact" and now() - p["started"] > COMPACT_TIMEOUT_S:
            log(f"{n}: the compaction takes too long; stopping it")
            try:
                os.killpg(p["pid"], signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass

    @staticmethod
    def tell_long(d: dict, pause: dict) -> None:
        """A pause past a 5-hour window holds workers for days: the coordinator hears
        of it once per plan and reset, with what the user can choose."""
        harness = pause["model"].partition(":")[0]
        told = d.setdefault("long_told", {})
        if pause["until"] - now() < quota.LONG_PAUSE_S or abs(float(told.get(harness) or 0) - pause["until"]) < 3600:
            return
        told[harness] = pause["until"]
        d["members"]["coordinator"].setdefault("notices", []).append(texts.quota_long(
            harness, quota.format_time(pause["until"]), pause.get("left") if pause.get("lines") else None,
            quota.other_plans(harness)))

    # ------------------------------------------------------------- waking
    def schedule(self, data: dict) -> None:
        running = len(self.procs)
        for n, m in data["members"].items():
            if n == "coordinator" or board.is_killed(m) or m.get("attached"):
                continue
            if n in self.procs:
                if m.get("nudges") and self.procs[n]["kind"] != "compact":
                    # agy's idle probe: a member mid-turn is never interrupted
                    with self.sw.edit() as d:
                        d["members"][n]["nudges"] = []
                continue
            if running >= MAX_RUNNING:
                return
            if m.get("switch"):
                running += self.switch_model(n)
                continue
            if float(m.get("backoff_until") or 0) > now():
                continue
            if wake.quota_hold(m, models.join(*models.run_model(m)), now()):
                if m["quota_pause"].get("compact"):
                    self.start_compaction(n)
                    running += 1
                continue
            reason = self.due(m)
            if reason:
                harness, bare = models.run_model(m)
                pause = self.reserve_pause(models.join(harness, bare), quota.reserve_lines(data, harness))
                if pause:
                    pause["compact"] = self.compacts(m, pause)
                    with self.sw.edit() as d:
                        d["members"][n]["quota_pause"] = pause
                        self.tell_long(d, pause)
                    log(f"{n}: {pause['left']:.0%} of the quota is left; it is paused until "
                        f"{quota.format_time(pause['until'])}")
                    continue
                self.start_turn(n, reason)
                running += 1

    @staticmethod
    def due(m: dict) -> str:
        """Why a member that is not mid-turn runs a turn now ("" = it does not)."""
        if not m.get("turns"):
            return "start"
        if m.get("revive"):
            return "revive"
        if m.get("quota_pause"):  # it ran out (schedule holds the member until then)
            return "quota"
        if m.get("rings") or m.get("nudges"):
            return "ring"
        t = m.get("tick")
        if t and now() >= float(t.get("next") or 0):
            return "tick"
        return ""

    def turn_message(self, n: str, m: dict, reason: str, rings: list[int]) -> str:
        if reason == "start":
            text = m.get("first_message") or texts.first_message(n, int(m.get("brief_seq") or 0),
                                                                 m.get("brief") or "")
            h = m.get("handoff")
            if h:
                if m.get("fork_name"):  # the forked conversation stayed on the old harness
                    text = text.partition("\n\n")[2]
                text = texts.handoff(h["from"], h["transcript"], _read(Path(h["summary"])) if h["summary"] else "", text)
            return text
        if reason == "revive":
            return m.get("notice") or texts.model_switch_notice("coordinator", m.get("model") or "")
        if reason == "tick":
            return (m.get("tick") or {}).get("prompt") or "[monitor] tick"
        lines = [texts.quota_resumed(m.get("model") or "")] if reason == "quota" else []
        return "\n".join(lines + [texts.ring(s) for s in sorted(set(rings))])

    def start_turn(self, n: str, reason: str) -> None:
        sw = self.sw
        with sw.locked():
            data = sw.load()
            m = data["members"][n]
            msgs = sw.messages()
            head = sw.head()
            reg = board.registry(msgs)
            ad = adapters.ADAPTERS.get(models.harness_of(m))
            if ad is None:
                board.mark_killed(m)
                m["last_error"] = f"harness {m.get('harness')} unavailable"
                sw.save(data)
                return
            harness = models.run_model(m)[0]
            if reason in ("tick", "quota") and m.get("tick"):  # the resume stands in for missed ticks
                m["tick"]["next"] = now() + float(m["tick"].get("every", 180))
            pause = m.pop("quota_pause", None)
            if pause:
                log(f"{n} resumes after its quota pause")
            fresh = not m.get("started")
            kind = ("fork" if m.get("fork_src") else "start") if fresh else "resume"
            rings, nudges = wake.take_rings(m)
            text = self.turn_message(n, m, "start" if fresh else reason, rings + nudges)
            if m.get("desired_model"):  # agy's ModelApplied at the turn's start
                m["applied_model"] = m["model"] = m["desired_model"]
            # the head hook at the turn's start
            lines = []
            if m.get("quota_checked_model") != m.get("model"):
                m["quota_checked_model"] = m.get("model")
                w = quota.low_warning(sw, m.get("model") or "")
                if w:
                    lines.append(w)
            if m.get("compacted"):
                lines.append(texts.compacted(int(m.get("brief_seq") or 0)))
            hit = wake.nudge(n, m, msgs, head, reg)
            if head == 0:
                lines.append(texts.HEAD_NOTHING)
            elif hit:
                lines.append(texts.head_line(head, int(m.get("last_read_seq") or 0)))
            prompt = text + ("\n\n" + "\n".join(lines) if lines else "")
            turn = int(m.get("turns") or 0) + 1
            conv = m.get("conversation_id") or ""
            if kind != "resume" and harness == "codex":
                conv = ""
            try:
                p = self.spawn(n, m, data, ad, kind, conv, prompt, f"{n}.{turn}")
            except OSError as e:
                m["last_error"] = f"could not start {harness}: {e}"
                m["backoff_until"] = now() + 60
                if pause:
                    m["quota_pause"] = pause
                for s in rings:  # not delivered: keep them
                    wake.record_ring(m, wake.Ring(n, conv, s, False))
                sw.save(data)
                log(f"{n}: {m['last_error']}")
                return
            m.update({"wake_mode": wake.WORKING, "pid": p.pid, "turns": turn,
                      "turn_log": str(sw.logs / f"{n}.{turn}.log"),
                      "turn_kind": kind, "turn_started": now(), "revive": False, "notice": "",
                      "wait_ended": 0, "compacted": False})
            sw.save(data)
        log(f"{n}: turn {turn} ({kind}, {reason}) pid {p.pid}")

    def spawn(self, n: str, m: dict, data: dict, ad: adapters.Adapter, kind: str, conv: str, prompt: str,
              stem: str) -> subprocess.Popen:
        """Run the member's harness on a prompt, logged to logs/<stem>.log. kind:
        start / resume / fork, or compact (a resume that compacts the conversation)."""
        sw = self.sw
        logp, inp = sw.logs / f"{stem}.log", sw.logs / f"{stem}.in"
        inp.write_text(ad.stdin_text(prompt))
        workdir = m.get("workdir") or data["cwd"]
        writable = [str(sw.dir)]
        if m.get("workspace_mode") == "share":
            from .workspace import git_common_dir
            gd = git_common_dir(workdir)
            if gd:
                writable.append(gd)
        perms = m.get("permissions") or "auto"
        if perms == "bypass" and not grants.granted(sw.id, n):
            # members.json is writable from a worker's sandbox; the ledger is not (grants.py)
            log(f"{n}: permissions bypass is not in the grants ledger; running it sandboxed (auto)")
            perms = "auto"
        build = ad.compact_argv if kind == "compact" else ad.argv
        argv = build(kind="resume" if kind == "compact" else kind, conv=conv, fork_src=m.get("fork_src", ""),
                     model=models.run_model(m)[1], system=system_prompt(sw, n, m), writable=writable,
                     permissions=perms, hook=hook_prefix(), cwd=workdir,
                     member=n, swarm_dir=str(sw.dir), mcp=m.get("mcp", "browser"),
                     effort=m.get("effort", ""))
        env = adapters.worker_env(os.environ, {
            "SWARM_ID": sw.id, "SWARM_MEMBER": n, "SWARM_BIN": str(BIN),
            "SWARM_DIR": str(sw.dir), "APIARY_HOME": str(state_root())})
        with open(inp) as fin, open(logp, "wb") as fout:
            p = subprocess.Popen(argv, cwd=workdir, stdin=fin, stdout=fout,
                                 stderr=subprocess.STDOUT, env=env, start_new_session=True)
        self.procs[n] = {"pid": p.pid, "popen": p, "log": logp, "kind": kind, "started": now()}
        return p

    def turn_ended(self, n: str, p: dict, rc: int, unseen: bool = False) -> None:
        """Settle a turn from its log. unseen: it ended while no supervisor ran."""
        sw = self.sw
        m0 = sw.load()["members"].get(n, {})
        harness = models.harness_of(m0)
        ad = adapters.ADAPTERS.get(harness)
        res = ad.parse(p["log"]) if ad and p.get("log") else {"session_id": "", "error": "", "quota": False}
        rec = record_quota(harness, res)
        with sw.locked():
            d = sw.load()
            m = d["members"][n]
            m["pid"] = 0
            m["turn_ended"] = now()
            m["cost"] = float(m.get("cost") or 0) + float(res.get("cost") or 0)
            if res.get("tokens"):  # agy reports tokens, not a cost
                m["tokens"] = int(m.get("tokens") or 0) + int(res["tokens"])
            if res.get("session_id"):
                if harness in ("codex", "agy") or not m.get("conversation_id"):  # known only from the run
                    m["conversation_id"] = res["session_id"]
                m["started"] = True
            if board.is_killed(m):
                sw.save(d)
                log(f"{n}: turn ended after kill (rc {rc})")
                return
            if p.get("kind") == "compact":  # the pause goes on either way
                m["compacted"] = bool(p.get("log")) and ad.compacted_mark in _read(p["log"])
                sw.save(d)
                log(f"{n}: " + ("compacted" if m["compacted"] else
                                f"compaction failed (rc {rc}): {str(res.get('error'))[:160]}"))
                return
            ended_by_hook = m.get("wait_ended") == WAIT_CONSUMED or bool(m.get("switch"))
            interrupted = unseen and not res.get("result")
            failed = not ended_by_hook and (bool(res.get("error")) or interrupted or
                                            (rc not in (0, None, -1) and not res.get("result")))
            msgs = sw.messages()
            head = sw.head()
            reg = board.registry(msgs)
            m["nudges"] = []  # mid-turn nudges: ParkOnStop / the hooks covered them
            how = "ended"
            stop = m.pop("quota_stop", None) or {}
            if m.get("switch"):
                how = "ended for a model switch"  # no park: it resumes on the new model
            elif stop.pop("done", False) and not res.get("quota"):
                stop["compact"] = self.compacts(m, stop)
                m["quota_pause"], m["failures"], m["last_error"] = stop, 0, ""
                wake.check_stop(n, m, msgs, head, reg, can_block=False)
                how = f"ended to keep the quota reserve; paused until {quota.format_time(stop['until'])}"
            elif failed:
                m["last_error"] = (res.get("error") or ("turn interrupted by a supervisor restart" if interrupted
                                                        else f"exit code {rc}"))[:500]
                if res.get("quota"):
                    q = m["quota_pause"] = quota.pause(m.get("model") or "", rec, m["last_error"], now())
                    self.tell_long(d, q)
                    log(f"{n} ran out of quota; it is paused until {quota.format_time(q['until'])}"
                        + (" (no reset time given: a probe)" if q.get("probe") else ""))
                else:
                    m["failures"] = int(m.get("failures") or 0) + 1
                if not m.get("started") and m.get("fork_src") and int(m.get("failures") or 0) >= 2:
                    m["fork_src"] = ""  # give up forking; start fresh next time
                wake.check_stop(n, m, msgs, head, reg, can_block=False)
                how = "failed"
            else:
                m["failures"] = 0
                m["last_error"] = ""
                if res.get("denied"):  # agy ends a headless turn on an action it may not ask about
                    m["last_error"] = (f"agy denied {', '.join(res['denied'])}: the action needed approval, "
                                       "which a headless worker cannot get")
                pos = wake.park_on_stop(n, m, msgs, head, reg)
                if pos and not m.get("rings"):
                    wake.record_ring(m, wake.Ring(n, m.get("conversation_id") or "", pos, False))
            m["wait_ended"] = 0
            sw.save(d)
        err = f" error={res.get('error', '')[:160]!r}" if res.get("error") and how == "failed" else ""
        if res.get("denied"):  # agy headless: an action that needed approval was denied
            err += f" denied={','.join(res['denied'])}"
        log(f"{n}: turn {how} rc={rc}{err}")

    # ------------------------------------------------------------- coordinator
    def notify_coordinator(self, data: dict) -> None:
        """A Codex coordinator: ParkOnStop when one of its turns ends (Codex runs
        no swarm hook in the user's session), and its rings queued into its
        session (`codex queue`) with agy's pointer text, once it is idle."""
        c = data["members"].get("coordinator") or {}
        if models.harness_of(c) != "codex" or not c.get("conversation_id"):
            return
        conv = c["conversation_id"]
        sw = self.sw
        done = adapters.codex_last_completed_turn(conv)
        if done and done != self.coord_turn:
            self.coord_turn = done
            with sw.locked():
                d = sw.load()
                cc = d["members"]["coordinator"]
                msgs = sw.messages()
                pos = wake.park_on_stop("coordinator", cc, msgs, sw.head(), board.registry(msgs))
                if pos and not cc.get("rings"):
                    wake.record_ring(cc, wake.Ring("coordinator", conv, pos, False))
                sw.save(d)
                c = cc
        if not (c.get("rings") or c.get("nudges") or c.get("notices")):
            return
        last_ring = max((c.get("rings") or []) + (c.get("nudges") or []), default=0)
        post = next((x for x in sw.messages() if x["seq"] == last_ring), None)
        if post and now() - parse_board_time(post.get("time")) < 2 or now() - self.last_coord_queue < 5:
            return  # let a burst land; do not flood
        from .tools import coordinator_out_until, coordinator_quota_line
        if adapters.codex_idle(conv) is False:
            if c.get("nudges") and not c.get("rings"):
                with sw.edit() as d:  # a nudge never interrupts a turn
                    d["members"]["coordinator"]["nudges"] = []
            return  # mid-turn: a ring waits for the turn to end
        if coordinator_out_until(c) > now():
            self.last_coord_queue = now()  # look again in a few seconds
            return  # the turn would fail on quota and the rings with it: they wait for the reset
        with sw.locked():
            d = sw.load()
            cc = d["members"]["coordinator"]
            msgs = sw.messages()
            head = sw.head()
            rings, nudges = wake.take_rings(cc)
            notices = cc.pop("notices", [])
            lines = [texts.ring(s) for s in sorted(set(rings + nudges))] + notices
            q = coordinator_quota_line(sw, cc)
            if q:
                lines.append(q)
            if wake.nudge("coordinator", cc, msgs, head, board.registry(msgs)):
                lines.append(texts.head_line(head, int(cc.get("last_read_seq") or 0)))
            sw.save(d)
        ok, out = adapters.codex_queue(conv, "\n".join(lines))
        if not ok:  # not delivered: ring again next time
            with sw.edit() as d:
                for s in rings:
                    wake.record_ring(d["members"]["coordinator"], wake.Ring("coordinator", conv, s, False))
                if notices:
                    d["members"]["coordinator"].setdefault("notices", [])[:0] = notices
        self.last_coord_queue = now()
        log(f"coordinator: queued wake ({'ok' if ok else 'failed: ' + out})")


def lan_ip() -> str:
    """The address other devices on the network reach this machine at ("" when
    unknown): a private LAN address first (192.168/16, then 10/8, then
    172.16/12, where Docker bridges also live), else the default route's.
    The default route alone can be a VPN or proxy tunnel (198.18.0.0/15)."""
    import ipaddress
    cands: list[str] = []
    try:
        cands += subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=2).stdout.split()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # a UDP connect sends nothing
            cands.append(s.getsockname()[0])
    except OSError:
        pass
    nets = [ipaddress.ip_network(n) for n in ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12")]

    def rank(ip: str) -> int:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return 99
        if a.version != 4 or a.is_loopback or a.is_link_local:
            return 99
        for i, net in enumerate(nets):
            if a in net:
                return i
        return 50 if a in ipaddress.ip_network("198.18.0.0/15") else 10
    best = sorted(cands, key=rank)
    return best[0] if best and rank(best[0]) < 99 else ""


def _port_free(host: str, port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _free_port(host: str) -> int:
    with socket.socket() as s:
        s.bind((host, 0))
        return s.getsockname()[1]


def run(sid: str) -> int:
    path = swarm_path(sid)
    if not (path / "members.json").exists():
        print(f"no swarm {sid}", file=sys.stderr)
        return 2
    return Supervisor(Swarm(path)).run()
