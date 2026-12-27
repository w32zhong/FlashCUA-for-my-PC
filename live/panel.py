#!/usr/bin/env python3
import json
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, Signal, QObject
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(HERE), str(ROOT / "ril")]

import cli  # noqa: E402
import voice  # noqa: E402
import wire  # noqa: E402
from desk import Desk, Hands  # noqa: E402
from frame_codec import delta_frame  # noqa: E402
from ril import Reader, problem  # noqa: E402

ENDINGS = ("done", "fail", "answer")
LOCK_SOCK = "\0flashcua-linux-panel-v1"
SERVER_HOST = "tk@yetiarch"
SERVER_CONTAINER = "flashcua-qwen4"
SERVER_START = "~/flashcua-server/start.sh"


def read_endpoint():
    run_dir = Path(os.getenv("LIVE_RUN", HERE / ".run"))
    ep = run_dir / "endpoint"
    key = run_dir / "key"
    relay = ep.read_text().strip() if ep.exists() else "192.168.232.115:9000"
    secret = os.environ.get("LIVE_KEY") or (key.read_text().strip() if key.exists() else "")
    return relay, secret


def livenet_lib():
    return os.environ.get("LIVENET_LIB") or str(
        Path(os.getenv("CARGO_TARGET_DIR", ROOT / ".target")) / "release/liblivenet.so"
    )


def livenet_bin():
    return str(Path(os.getenv("CARGO_TARGET_DIR", ROOT / ".target")) / "release/livenet")


def active_window_id():
    try:
        out = subprocess.check_output(["xdotool", "getactivewindow"], text=True, stderr=subprocess.DEVNULL).strip()
        return int(out) if out.isdigit() else None
    except Exception:
        return None


def activate_window(wid):
    if not wid:
        return
    try:
        subprocess.Popen(["xdotool", "windowactivate", str(wid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def short_action(text):
    body = text.partition("«")[2].rstrip("»").strip()
    if not body:
        return "thinking…"
    if len(body) > 54:
        return body[:51] + "…"
    return body


class AgentBridge(QObject):
    status_changed = Signal(str, str)
    action_update = Signal(str, str)
    task_finished = Signal(str, str, str)
    server_state = Signal(str, str)
    voice_status = Signal(str, str)
    voice_level = Signal(float, bool)
    voice_sentence = Signal(str, float, bool)


class LiveController:
    def __init__(self, bridge, size=(1280, 736)):
        self.bridge = bridge
        self.size = size
        self.relay, self.key = read_endpoint()
        if self.key:
            os.environ["LIVE_KEY"] = self.key
        self.net = wire.Net(livenet_lib())
        self.desk = Desk(None, self.size)
        self.hands = Hands(self.desk, cmd="ctrl", typing_ms=1.0)
        self.lock = threading.Lock()
        self.link = None
        self.link_closed = threading.Event()
        self.units = None
        self.rtt = None
        self.effort = "low"
        self.run = None  # the newest task; what belongs to one task is kept there
        self.kick = threading.Event()
        self.resync = False
        self.acted = 0
        self.order = 1
        self.acts = {}
        self.frame_n = 0
        self.prev_frame = None
        self.base_frame = wire.NONE
        self.t0 = time.perf_counter()
        self.wall0 = time.time()
        self.ev_lock = threading.Lock()
        self.self_escape_until = 0.0
        self.esc_thread = threading.Thread(target=self._watch_escape, daemon=True)
        self.esc_thread.start()

    @property
    def working(self):
        return self.run is not None and self.run.result is None

    def ms(self, t=None):
        return ((time.perf_counter() if t is None else t) - self.t0) * 1e3

    def _log(self, kind, **kw):
        with self.ev_lock:
            if self.run and self.run.log:
                self.run.log.write(json.dumps({"t": round(self.ms(), 2), "kind": kind, **kw}, default=str) + "\n")

    def _watch_escape(self):
        from Xlib import XK, display as xd
        disp = xd.Display(self.desk.name)
        esc_code = disp.keysym_to_keycode(XK.XK_Escape)
        byte_idx, bit_mask = esc_code // 8, 1 << (esc_code % 8)
        was_down = False
        while True:
            time.sleep(0.03)
            if not self.working:
                was_down = False
                continue
            try:
                km = disp.query_keymap()
                down = bool(km[byte_idx] & bit_mask)
            except Exception:
                continue
            if down and not was_down and time.perf_counter() > self.self_escape_until:
                self.stop_task("Stopped (Esc)")
            was_down = down

    def probe_server(self):
        def run():
            relay, key = read_endpoint()
            env = {**os.environ, "LIVE_KEY": key}
            try:
                res = subprocess.run(
                    [livenet_bin(), "probe", relay],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                line = (res.stdout or "").strip()
                if res.returncode == 0 and line:
                    parts = line.split()
                    if len(parts) == 2:
                        ms = float(parts[1])
                        self.server_ready_check(ms)
                        return
            except Exception:
                pass
            self.bridge.server_state.emit("offline", "GPU server offline")

        threading.Thread(target=run, daemon=True).start()

    def server_ready_check(self, probe_ms):
        try:
            out = subprocess.check_output(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", SERVER_HOST, "test -f ~/flashcua-server/run/ready && echo READY || echo LOADING"],
                text=True,
                timeout=5,
            ).strip()
            if out == "READY":
                self.bridge.server_state.emit("ready", f"Ready · {probe_ms:.1f} ms")
            else:
                self.bridge.server_state.emit("loading", "Loading Qwen4 on yetiarch…")
        except Exception:
            self.bridge.server_state.emit("ready", f"Ready · {probe_ms:.1f} ms")

    def start_gpu_server(self):
        self.bridge.server_state.emit("loading", "Starting Qwen4 on yetiarch (~2 min)…")

        def run():
            try:
                subprocess.run(
                    ["ssh", "-o", "BatchMode=yes", SERVER_HOST, SERVER_START],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=True,
                )
            except Exception as exc:
                self.bridge.server_state.emit("offline", f"Failed to start GPU: {getattr(exc, 'stderr', None) or exc}".strip())
                return
            for _ in range(150):
                time.sleep(2)
                try:
                    st = subprocess.check_output(
                        [
                            "ssh",
                            "-o",
                            "BatchMode=yes",
                            SERVER_HOST,
                            f"if [ -f ~/flashcua-server/run/ready ]; then echo READY; else docker inspect -f '{{{{.State.Status}}}}' {SERVER_CONTAINER} 2>/dev/null || echo dead; fi",
                        ],
                        text=True,
                        timeout=6,
                    ).strip()
                    if st == "READY":
                        self.probe_server()
                        return
                    if st != "running":
                        self.bridge.server_state.emit("offline", f"Server stopped ({st})")
                        return
                except Exception:
                    continue
            self.bridge.server_state.emit("offline", "Timed out waiting for Qwen4")

        threading.Thread(target=run, daemon=True).start()

    def stop_gpu_server(self):
        self.reset_session()
        self.bridge.server_state.emit("loading", "Stopping GPU server…")

        def run():
            try:
                subprocess.run(
                    ["ssh", "-o", "BatchMode=yes", SERVER_HOST, f"docker rm -f {SERVER_CONTAINER} >/dev/null 2>&1 || true; rm -f ~/flashcua-server/run/ready"],
                    timeout=20,
                )
            finally:
                self.bridge.server_state.emit("offline", "GPU stopped (VRAM free)")

        threading.Thread(target=run, daemon=True).start()

    def reset_session(self):
        self.stop_task("Session cleared")
        self.link_closed.set()
        if self.run is None or self.run.over.is_set():  # (else the task closes it once it no longer uses it)
            self._close_link()

    def _close_link(self):
        with self.lock:
            link = self.link
            self.link = None
            self.units = None
            self.prev_frame = None
            self.base_frame = wire.NONE
            self.frame_n = 0
            self.acted = 0
            self.order = 1
            self.acts = {}
            self.link_closed.set()
        if link is not None:
            try:
                link.send(wire.CTRL, wire.ctrl(stop=True))
            except Exception:
                pass
            try:
                link.close()
            except Exception:
                pass

    def _ensure_connected(self):
        if self.link is not None and not self.link_closed.is_set():
            return
        self._close_link()
        self.relay, self.key = read_endpoint()
        if self.key:
            os.environ["LIVE_KEY"] = self.key
        self.bridge.status_changed.emit("connecting", "Connecting to yetiarch…")
        link = self.net.connect(self.relay)
        self.t0 = time.perf_counter()
        self.wall0 = time.time()
        self.link = link
        self.link_closed.clear()
        self.units = None
        self.rtt = link.rtt()
        self.frame_n = 0
        self.prev_frame = None
        self.base_frame = wire.NONE
        self.acted = 0
        self.order = 1
        self.acts = {}
        threading.Thread(target=self._receive_loop, args=(link,), daemon=True).start()
        opts = {
            "machine": "an Arch Linux computer",
            "effort": self.effort,
            "prime": False,
        }
        link.send(wire.CTRL, wire.ctrl(options=opts))
        link.send(wire.CTRL, wire.ctrl(after_action=True))

        def pings():
            for _ in range(8):
                if self.link_closed.is_set() or self.link is not link:
                    return
                try:
                    link.send(wire.CTRL, wire.ctrl(ping=self.ms()))
                except Exception:
                    return
                time.sleep(0.03)

        threading.Thread(target=pings, daemon=True).start()
        deadline = time.perf_counter() + 15.0
        while self.units is None and time.perf_counter() < deadline and not self.link_closed.is_set():
            time.sleep(0.01)
        if self.units is None:
            self.link_closed.set()
            raise ConnectionError("the server is still loading or did not answer")

    def _receive_loop(self, link):
        while not self.link_closed.is_set() and self.link is link:
            try:
                msg = link.recv(100)
            except ConnectionError:
                break
            if msg is None:
                continue
            kind, data = msg
            t = self.ms()
            if kind == wire.TOKENS:
                for n, frame, fin, text in wire.parse_tokens(data):
                    self._on_act(n, frame, fin, text, t)
                continue
            try:
                d = json.loads(data)
            except ValueError:
                continue
            if "pong" in d:
                rtt = t - d["pong"]
                if self.rtt is None or rtt < self.rtt:
                    self.rtt = rtt
                    try:
                        link.send(
                            wire.CTRL,
                            wire.ctrl(
                                clock=time.time() * 1e3 - self.ms(),
                                offset=d["at"] - (t + d["pong"]) / 2,
                                rtt=rtt,
                            ),
                        )
                    except Exception:
                        pass
            elif "units" in d:
                self.units = d["units"]
                self.hands.units = tuple(float(x) for x in d["units"])
                self._log("units", units=d["units"])
            elif "turn" in d:
                tu = d["turn"]
                self._log("turn", **tu)
                run, end = self.run, cli.ending(tu.get("text", ""))
                run.heard += len(tu.get("heard") or ())
                if end:  # (after the steps before it; not if a sentence came that it had not heard: that one is answered next)
                    self.hands.run(("event", "noop", [], []), lambda _, run=run, end=end: run.heard >= len(run.say) and self._finish_task(*end))
                lat = ""
                if tu.get("end") and tu.get("got"):
                    lat = f"{tu['end'] - tu['got']:.0f} ms"
                self.bridge.action_update.emit(short_action(tu.get("text", "")), lat)
            elif "resync" in d:
                self.resync = True
                self._log("resync", **d)
            elif "error" in d:
                self._finish_task("error", str(d["error"]))
                break
        if self.link is link:
            self.link_closed.set()
            self.kick.set()

    def _on_act(self, n, frame, fin, text, t):
        run = self.run
        if run.result is not None or self.link_closed.is_set() or n < self.order:
            return
        a = self.acts.get(n)
        if a is None:
            a = self.acts[n] = {
                "reader": Reader(),
                "used": 0,
                "final": False,
                "bad": False,
                "frame": frame,
                "first": t,
                "text": "",
                "steps": [],
            }
        if len(text) > a["used"]:
            new = a["reader"].feed(text[a["used"] :])
            a["used"] = len(text)
            a["text"] = text
            self.bridge.action_update.emit(short_action(text), "")
            for s in new:
                if a["bad"] or run.result is not None:
                    continue
                err = problem(s)
                if err:
                    a["bad"] = True
                    run.stats["errors"] += 1
                    if self.link:
                        self.link.send(wire.CTRL, wire.ctrl(error=err, act=n))
                    self._log("error", act=n, error=err, step=s)
                    continue
                if s[0] == "event" and s[1] in ("key", "keydown") and any(k.lower() in ("escape", "esc") for k in s[2]):
                    self.self_escape_until = time.perf_counter() + 0.35
                rec = {"step": list(s), "got": round(t, 2)}
                a["steps"].append(rec)
                run.stats["steps"] += 1
                self.hands.run(s, lambda done, error=None, n=n, rec=rec: self._did(n, rec, done, error))
        if fin and not a["final"]:
            a["final"] = True
            a["last"] = t
            self._log("act", act=n, frame=frame, text=text, first=round(a["first"], 2), last=round(t, 2))
        while (x := self.acts.get(self.order)) is not None and x["final"]:
            k = self.order
            self.order += 1
            self.hands.run(("event", "noop", [], []), lambda done, k=k: self._carried(k, done))

    def _did(self, n, rec, done, error=None):
        rec["done"] = round(self.ms(done), 2)
        if error:
            rec["error"] = error
            self.run.stats["errors"] += 1
            if self.link:
                try:
                    self.link.send(wire.CTRL, wire.ctrl(error=error, act=n))
                except Exception:
                    pass
        if self.link:
            try:
                self.link.send(wire.CTRL, wire.ctrl(did=n, got=rec["got"], done=rec["done"]))
            except Exception:
                pass
        self._log("step", act=n, **rec)

    def _carried(self, k, done):
        self.acted = k
        self.acts.pop(k, None)
        self._log("carried", act=k, done=round(self.ms(done), 2))
        self.kick.set()

    def start_task(self, task, effort):
        task = task.strip()
        if self.working:
            self.send_say(task)
        elif task:
            before = self.run
            self.run = SimpleNamespace(
                say=[task], heard=0, result=None, over=threading.Event(), log=None,
                stats={"frames": 0, "changed": 0, "bytes": 0, "skipped": 0, "steps": 0, "errors": 0},
            )
            threading.Thread(target=self._run_task, args=(self.run, before, effort), daemon=True).start()

    def stop_task(self, reason="Stopped"):
        self._finish_task("stopped", reason)

    def send_say(self, text):
        text = text.strip()
        if not text or not self.working:
            return False
        self.run.say.append(text)  # (sent by the task, in order, once it is connected)
        self.kick.set()
        return True

    def _finish_task(self, status, text, run=None):
        """The first to say how a task ended decides it. Unless the model ended it, its session ends with it and nothing more of it is carried out."""
        run = run or self.run
        with self.lock:
            if run is None or run.result is not None:
                return
            run.result = (status, text)
        if status not in ENDINGS:
            self.link_closed.set()
            self.hands.drop()
            try:
                self.link.send(wire.CTRL, wire.ctrl(stop=True))
            except Exception:
                pass
        self.kick.set()

    def _save_frame(self, out_dir, n, pixels):
        from PIL import Image
        Image.fromarray(pixels).save(out_dir / "frames" / f"{n:06d}.jpg", quality=82)

    def _run_task(self, run, before, effort):
        time.sleep(0.12)  # (the window the user was in gets its focus back first)
        if before:
            before.over.wait()  # (they share the connection; its replay may still be being written)
        try:
            if run.result is None:
                self._play(run, effort)
            self._finish_task("disconnected", "Lost connection to server", run)
        except ConnectionError as exc:
            self._finish_task("disconnected", str(exc), run)
        except Exception as exc:
            traceback.print_exc()
            self._finish_task("error", repr(exc), run)
        if self.link_closed.is_set():
            self._close_link()
        run.over.set()
        replay = ""
        try:
            if run.log:
                replay = self._save_replay(run)
        except Exception:
            traceback.print_exc()
        if run is self.run:  # (else a newer one has taken its place in the window)
            self.bridge.task_finished.emit(*run.result, replay)

    def _play(self, run, effort):
        """Pictures and sentences up, until the task has ended."""
        if effort != self.effort:
            self.effort = effort
            self._close_link()
        self._ensure_connected()
        self.bridge.status_changed.emit("working", "Working…")
        run.t0, run.started, run.stats["units"] = time.perf_counter(), time.strftime("%Y-%m-%d %H:%M:%S"), self.units
        run.dir = ROOT / "site/cli" / f"{time.strftime('%Y%m%d-%H%M%S')}-{cli.slug(run.say[0])}"
        while run.dir.exists():
            run.dir = run.dir.with_name(run.dir.name + "-2")
        (run.dir / "frames").mkdir(parents=True)
        run.saver, run.log = ThreadPoolExecutor(2), open(run.dir / "events.jsonl", "w")
        self._log("start", task=run.say[0], display=self.desk.name, screen=[self.desk.W, self.desk.H], size=list(self.size), wall=time.time())

        W, H = self.size
        link, sent, nxt = self.link, 0, run.t0
        while run.result is None and not self.link_closed.is_set():
            if not self.kick.wait(max(0.0, nxt - time.perf_counter())):
                nxt += 0.1
            self.kick.clear()
            if time.perf_counter() > run.t0 + 300.0:
                self._finish_task("timeout", "Timed out after 5 min", run)
            if run.result is not None or self.link_closed.is_set():
                break
            if link.waiting():
                run.stats["skipped"] += 1
                continue
            cur, taken = self.desk.look()
            tc = self.ms(taken)
            if self.prev_frame is None or self.resync:
                payload, base, share, self.resync = wire.whole(cur.tobytes()), wire.NONE, 1.0, False
            else:
                _, payload, share = delta_frame(cur, self.prev_frame, "x", "y")
                base = self.base_frame
                if share == 0:
                    payload = b""
            p = self.desk.pointer()
            x, y = (
                (wire.OFF, wire.OFF)
                if p is None
                else (int(p[0] / max(1, self.desk.W - 1) * 999), int(p[1] / max(1, self.desk.H - 1) * 999))
            )
            n = self.frame_n
            link.send(wire.FRAME, wire.frame(n, tc, base, W, H, self.acted, payload, x, y))
            run.stats["frames"] += 1
            run.stats["bytes"] += len(payload)
            self._log("frame", n=n, taken=round(tc, 2), bytes=len(payload), changed=round(share, 4), whole=base == wire.NONE, acted=self.acted, pointer=[x, y])
            if share > 0:
                run.stats["changed"] += 1
                run.saver.submit(self._save_frame, run.dir, n, cur)
            self.prev_frame, self.base_frame, self.frame_n = cur, n, n + 1
            while sent < len(run.say):
                link.send(wire.SAY, wire.say(self.ms(), run.say[sent]))
                self._log("say", text=run.say[sent])
                sent += 1

    def _save_replay(self, run):
        """-> the page of the finished task. The next task may already be running: nothing of `self` that changes is used."""
        status, text = run.result
        time.sleep(0.15)
        try:
            self.desk.grab().save(run.dir / "final.png")
            self.desk.local.mss.close()  # (this thread's own connection to X, which has room for 256)
        except Exception:
            pass
        run.saver.shutdown(wait=True)
        with self.ev_lock:
            run.log.close()
            run.log = None
        summary = {
            "task": run.say[0],
            "status": status,
            "text": text,
            "seconds": round(time.perf_counter() - run.t0, 2),
            "started": run.started,
            "rtt": self.rtt,
            "screen": [self.desk.W, self.desk.H],
            "size": list(self.size),
            **run.stats,
            "dir": str(run.dir),
        }
        (run.dir / "run.json").write_text(json.dumps(summary, indent=1))
        cli.report(run.dir, summary)
        return str(run.dir / "index.html")


class PromptInput(QLineEdit):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.history = []
        self.hist_idx = 0

    def push_history(self, text):
        if text and (not self.history or self.history[-1] != text):
            self.history.append(text)
        self.hist_idx = len(self.history)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Up and self.history:
            self.hist_idx = max(0, self.hist_idx - 1)
            self.setText(self.history[self.hist_idx])
            return
        if event.key() == Qt.Key_Down and self.history:
            self.hist_idx = min(len(self.history), self.hist_idx + 1)
            self.setText("" if self.hist_idx == len(self.history) else self.history[self.hist_idx])
            return
        super().keyPressEvent(event)


class StatusDot(QWidget):
    def __init__(self, color="#22c55e", parent=None):
        super().__init__(parent)
        self._color = QColor(color)
        self.setFixedSize(10, 10)

    def set_color(self, color):
        self._color = QColor(color)
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(self._color)
        p.drawEllipse(1, 1, 8, 8)


class FlashCUAPanel(QWidget):
    def __init__(self):
        super().__init__()
        self.bridge = AgentBridge()
        self.ctrl = LiveController(self.bridge)
        self.voice = voice.VoiceListener(
            on_status=lambda s, m: self.bridge.voice_status.emit(s, m),
            on_level=lambda lv, tk: self.bridge.voice_level.emit(lv, tk),
            on_sentence=lambda txt, ms, stop: self.bridge.voice_sentence.emit(txt, ms, stop),
        )
        self.drag_offset = None
        self.prev_wid = None
        self.own_wids = set()
        self.server_online = False
        self.effort = "low"
        self.last_replay = ""
        self._build_ui()
        self._build_tray()
        self._wire_signals()
        self.ctrl.probe_server()

        self.win_timer = QTimer(self)
        self.win_timer.timeout.connect(self._track_active_window)
        self.win_timer.start(400)

        self.health_timer = QTimer(self)
        self.health_timer.timeout.connect(self._periodic_probe)
        self.health_timer.start(15000)

    def _build_ui(self):
        self.setWindowTitle("FlashCUA")
        self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)

        icon_path = HERE / "flashcua.svg"
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 12)
        outer.setSpacing(6)

        self.pill = QFrame()
        self.pill.setObjectName("pill")
        shadow = QGraphicsDropShadowEffect(self.pill)
        shadow.setBlurRadius(22)
        shadow.setOffset(0, 6)
        shadow.setColor(QColor(0, 0, 0, 140))
        self.pill.setGraphicsEffect(shadow)

        row = QHBoxLayout(self.pill)
        row.setContentsMargins(12, 8, 10, 8)
        row.setSpacing(8)

        self.dot = StatusDot("#f59e0b")
        row.addWidget(self.dot)

        self.badge = QLabel("FlashCUA")
        self.badge.setObjectName("badge")
        self.badge.setCursor(Qt.OpenHandCursor)
        self.badge.setToolTip("Drag to move panel")
        row.addWidget(self.badge)

        self.input = PromptInput()
        self.input.setObjectName("prompt")
        self.input.setPlaceholderText("Tell FlashCUA what to do… (Enter to run)")
        self.input.setMinimumWidth(340)
        self.input.returnPressed.connect(self._on_submit)
        row.addWidget(self.input, 1)

        self.live_label = QLabel("")
        self.live_label.setObjectName("liveLabel")
        self.live_label.hide()
        row.addWidget(self.live_label, 1)

        self.mic_btn = QPushButton("Mic")
        self.mic_btn.setObjectName("micBtn")
        self.mic_btn.setCheckable(True)
        self.mic_btn.setChecked(False)
        self.mic_btn.setCursor(Qt.PointingHandCursor)
        self.mic_btn.setToolTip(f"Click to talk (中文 + English, {voice.default_mic_name()})\nRight-click to choose language")
        self.mic_btn.setContextMenuPolicy(Qt.CustomContextMenu)
        self.mic_btn.customContextMenuRequested.connect(self._show_mic_menu)
        self.mic_btn.clicked.connect(self._toggle_mic)
        row.addWidget(self.mic_btn)

        self.run_btn = QPushButton("Run")
        self.run_btn.setObjectName("runBtn")
        self.run_btn.setCursor(Qt.PointingHandCursor)
        self.run_btn.clicked.connect(self._on_run_or_stop)
        row.addWidget(self.run_btn)

        self.mode_btn = QPushButton("Think")
        self.mode_btn.setObjectName("subtleBtn")
        self.mode_btn.setCheckable(True)
        self.mode_btn.setChecked(True)
        self.mode_btn.setCursor(Qt.PointingHandCursor)
        self.mode_btn.setToolTip("Toggle Think (accurate) vs Fast (no reasoning)")
        self.mode_btn.clicked.connect(self._toggle_mode)
        row.addWidget(self.mode_btn)

        self.new_btn = QPushButton("New")
        self.new_btn.setObjectName("subtleBtn")
        self.new_btn.setCursor(Qt.PointingHandCursor)
        self.new_btn.setToolTip("Clear conversation memory for a fresh task")
        self.new_btn.clicked.connect(self._on_new_session)
        row.addWidget(self.new_btn)

        self.gpu_btn = QPushButton("GPU")
        self.gpu_btn.setObjectName("subtleBtn")
        self.gpu_btn.setCursor(Qt.PointingHandCursor)
        self.gpu_menu = QMenu(self)
        self.act_gpu_status = self.gpu_menu.addAction("Checking yetiarch…")
        self.act_gpu_status.setEnabled(False)
        self.gpu_menu.addSeparator()
        self.act_start_gpu = self.gpu_menu.addAction("Start GPU Server (yetiarch)")
        self.act_start_gpu.triggered.connect(self.ctrl.start_gpu_server)
        self.act_stop_gpu = self.gpu_menu.addAction("Stop GPU Server (free VRAM)")
        self.act_stop_gpu.triggered.connect(self.ctrl.stop_gpu_server)
        self.gpu_menu.addSeparator()
        self.act_replay = self.gpu_menu.addAction("Open Last Visual Replay")
        self.act_replay.triggered.connect(self._open_replay)
        self.act_replay.setEnabled(False)
        self.gpu_menu.addSeparator()
        self.lang_menu = self.gpu_menu.addMenu("Voice Language")
        self.lang_actions = {}
        for code, label in [(None, "Auto (中文 + English)"), ("zh", "中文 (Chinese)"), ("en", "English")]:
            act = self.lang_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(code is None)
            act.triggered.connect(lambda _checked=False, c=code: self._set_voice_lang(c))
            self.lang_actions[code] = act
        self.gpu_btn.setMenu(self.gpu_menu)
        row.addWidget(self.gpu_btn)

        self.hide_btn = QPushButton("–")
        self.hide_btn.setObjectName("iconBtn")
        self.hide_btn.setFixedWidth(26)
        self.hide_btn.setCursor(Qt.PointingHandCursor)
        self.hide_btn.setToolTip("Hide to system tray")
        self.hide_btn.clicked.connect(self.hide)
        row.addWidget(self.hide_btn)

        self.close_btn = QPushButton("×")
        self.close_btn.setObjectName("iconBtn")
        self.close_btn.setFixedWidth(26)
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.setToolTip("Quit FlashCUA")
        self.close_btn.clicked.connect(self._quit)
        row.addWidget(self.close_btn)

        outer.addWidget(self.pill)

        self.chip = QFrame()
        self.chip.setObjectName("chip")
        chip_row = QHBoxLayout(self.chip)
        chip_row.setContentsMargins(12, 6, 8, 6)
        chip_row.setSpacing(8)

        self.chip_text = QLabel("")
        self.chip_text.setObjectName("chipText")
        self.chip_text.setWordWrap(True)
        self.chip_text.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        chip_row.addWidget(self.chip_text, 1)

        self.replay_btn = QPushButton("Replay")
        self.replay_btn.setObjectName("subtleBtn")
        self.replay_btn.setCursor(Qt.PointingHandCursor)
        self.replay_btn.clicked.connect(self._open_replay)
        self.replay_btn.hide()
        chip_row.addWidget(self.replay_btn)

        self.chip_close = QPushButton("×")
        self.chip_close.setObjectName("iconBtn")
        self.chip_close.setFixedWidth(22)
        self.chip_close.clicked.connect(self._hide_chip)
        chip_row.addWidget(self.chip_close)

        self.chip.hide()
        outer.addWidget(self.chip)

        self.setStyleSheet("""
            #pill {
                background-color: rgba(17, 24, 39, 242);
                border: 1px solid rgba(148, 163, 184, 70);
                border-radius: 16px;
            }
            #chip {
                background-color: rgba(15, 23, 42, 236);
                border: 1px solid rgba(148, 163, 184, 55);
                border-radius: 12px;
            }
            #badge {
                color: #e2e8f0;
                font-family: "Noto Sans", "DejaVu Sans", sans-serif;
                font-style: normal;
                font-weight: bold;
                font-size: 13px;
                padding-right: 2px;
            }
            #prompt {
                background-color: rgba(30, 41, 59, 220);
                color: #f8fafc;
                border: 1px solid rgba(100, 116, 139, 90);
                border-radius: 10px;
                padding: 6px 10px;
                font-size: 13px;
            }
            #prompt:focus {
                border: 1px solid #38bdf8;
            }
            #liveLabel {
                color: #93c5fd;
                font-family: monospace;
                font-size: 12px;
                padding: 0 6px;
            }
            #chipText {
                color: #e2e8f0;
                font-size: 12px;
            }
            #runBtn {
                background-color: #2563eb;
                color: #ffffff;
                border: none;
                border-radius: 10px;
                padding: 6px 14px;
                font-family: "Noto Sans", "DejaVu Sans", sans-serif;
                font-style: normal;
                font-weight: bold;
                font-size: 13px;
            }
            #runBtn:hover { background-color: #3b82f6; }
            #runBtn[stopping="true"] {
                background-color: #dc2626;
            }
            #runBtn[stopping="true"]:hover { background-color: #ef4444; }
            #subtleBtn {
                background-color: rgba(51, 65, 85, 190);
                color: #e2e8f0;
                border: 1px solid rgba(148, 163, 184, 45);
                border-radius: 9px;
                padding: 5px 10px;
                font-size: 12px;
            }
            #subtleBtn:hover { background-color: rgba(71, 85, 105, 220); }
            #subtleBtn:checked {
                background-color: rgba(14, 116, 144, 210);
                border: 1px solid rgba(56, 189, 248, 120);
                color: #ffffff;
            }
            #micBtn {
                background-color: rgba(51, 65, 85, 190);
                color: #e2e8f0;
                border: 1px solid rgba(148, 163, 184, 45);
                border-radius: 10px;
                padding: 6px 11px;
                font-family: "Noto Sans", "DejaVu Sans", sans-serif;
                font-style: normal;
                font-weight: bold;
                font-size: 12px;
            }
            #micBtn:hover { background-color: rgba(71, 85, 105, 220); }
            #micBtn[vstate="loading"] {
                background-color: rgba(180, 83, 9, 220);
                border: 1px solid #f59e0b;
                color: #ffffff;
            }
            #micBtn[vstate="listening"] {
                background-color: rgba(21, 128, 61, 220);
                border: 1px solid #4ade80;
                color: #ffffff;
            }
            #micBtn[vstate="hearing"] {
                background-color: rgba(2, 132, 199, 240);
                border: 1px solid #38bdf8;
                color: #ffffff;
            }
            #micBtn[vstate="transcribing"] {
                background-color: rgba(109, 40, 217, 230);
                border: 1px solid #a78bfa;
                color: #ffffff;
            }
            #iconBtn {
                background: transparent;
                color: #94a3b8;
                border: none;
                border-radius: 8px;
                font-size: 15px;
                font-weight: 600;
                padding: 2px 0;
            }
            #iconBtn:hover {
                background-color: rgba(148, 163, 184, 40);
                color: #f8fafc;
            }
            QMenu {
                background-color: #0f172a;
                color: #e2e8f0;
                border: 1px solid #334155;
                border-radius: 8px;
                padding: 4px;
            }
            QMenu::item { padding: 6px 14px; border-radius: 5px; }
            QMenu::item:selected { background-color: #1d4ed8; }
            QMenu::item:disabled { color: #64748b; }
        """)

        self.adjustSize()
        self._place_top_center()

    def _build_tray(self):
        icon_path = HERE / "flashcua.svg"
        self.tray = QSystemTrayIcon(QIcon(str(icon_path)) if icon_path.exists() else QIcon(), self)
        self.tray.setToolTip("FlashCUA — Real-Time Desktop Agent")
        menu = QMenu()
        a_show = menu.addAction("Show / Focus FlashCUA")
        a_show.triggered.connect(self._bring_to_front)
        a_start = menu.addAction("Start GPU Server (yetiarch)")
        a_start.triggered.connect(self.ctrl.start_gpu_server)
        a_stop = menu.addAction("Stop GPU Server (free VRAM)")
        a_stop.triggered.connect(self.ctrl.stop_gpu_server)
        menu.addSeparator()
        a_quit = menu.addAction("Quit")
        a_quit.triggered.connect(self._quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _wire_signals(self):
        self.bridge.server_state.connect(self._on_server_state)
        self.bridge.status_changed.connect(self._on_status_changed)
        self.bridge.action_update.connect(self._on_action_update)
        self.bridge.task_finished.connect(self._on_task_finished)
        self.bridge.voice_status.connect(self._on_voice_status)
        self.bridge.voice_sentence.connect(self._on_voice_sentence)

    def _place_top_center(self):
        geo = QApplication.primaryScreen().availableGeometry()
        w = max(self.width(), 680)
        self.resize(w, self.sizeHint().height())
        self.move(geo.x() + (geo.width() - self.width()) // 2, geo.y() + 14)

    def _track_active_window(self):
        if self.isVisible():
            self.own_wids.add(int(self.winId()))
        if not self.ctrl.working:
            wid = active_window_id()
            if wid and wid not in self.own_wids:
                self.prev_wid = wid

    def _periodic_probe(self):
        if not self.ctrl.working:
            self.ctrl.probe_server()

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            if self.isVisible():
                self.hide()
            else:
                self._bring_to_front()

    def _bring_to_front(self):
        self.show()
        self.raise_()
        self.activateWindow()
        if not self.ctrl.working:
            self.input.setFocus()

    def _toggle_mode(self):
        if self.mode_btn.isChecked():
            self.effort = "low"
            self.mode_btn.setText("Think")
        else:
            self.effort = "off"
            self.mode_btn.setText("Fast")

    def _on_new_session(self):
        self.ctrl.reset_session()
        self._show_chip("Started fresh session.", show_replay=False)
        self.input.setFocus()

    def _on_server_state(self, state, msg):
        news = msg not in self.act_gpu_status.text()  # (asked every 15 s: said once)
        self.act_gpu_status.setText(f"yetiarch Qwen4: {msg}")
        if self.ctrl.working:
            return
        if state == "ready":
            self.server_online = True
            self.dot.set_color("#22c55e")
            self.badge.setText("FlashCUA")
            self.run_btn.setEnabled(True)
            if self.chip.isVisible() and ("Loading" in self.chip_text.text() or "offline" in self.chip_text.text().lower() or "Starting" in self.chip_text.text()):
                self._show_chip(f"Connected to yetiarch Qwen4 ({msg}). Ready!", show_replay=False)
        elif state == "loading":
            self.server_online = False
            self.dot.set_color("#f59e0b")
            self.run_btn.setEnabled(False)
            if news:
                self._show_chip(msg, show_replay=False)
        else:
            self.server_online = False
            self.dot.set_color("#ef4444")
            self.run_btn.setEnabled(False)
            if news:
                self._show_chip(f"{msg}. Click GPU ▾ → Start GPU Server.", show_replay=False)

    def _on_status_changed(self, state, msg):
        self._set_working_ui(True, msg)
        if state == "connecting":
            self.dot.set_color("#f59e0b")

    def _on_action_update(self, action_text, lat):
        if self.ctrl.working:
            suffix = f"  ·  {lat}" if lat else ""
            self.live_label.setText(f"{action_text}{suffix}")

    def _on_task_finished(self, status, text, replay):
        if replay:
            self.last_replay = replay
            self.act_replay.setEnabled(True)
        if self.ctrl.working:  # (the next one has begun)
            return
        self._set_working_ui(False)
        if status in ("done", "answer"):
            self.dot.set_color("#22c55e")
            label = text or "Done."
            self._show_chip(f"✓ {label}", show_replay=bool(replay))
        elif status == "stopped":
            self.dot.set_color("#22c55e" if self.server_online else "#f59e0b")
            self._show_chip(f"■ {text}", show_replay=bool(replay))
        else:
            self.dot.set_color("#ef4444")
            self._show_chip(f"! {status}: {text}", show_replay=bool(replay))

    def _set_working_ui(self, working, label="Working…"):
        geo = QApplication.primaryScreen().availableGeometry()
        if working:
            self.dot.set_color("#38bdf8")
            self.input.hide()
            self.mode_btn.hide()
            self.new_btn.hide()
            self.gpu_btn.hide()
            self.hide_btn.hide()
            self.close_btn.hide()
            self.chip.hide()
            self.live_label.setText(label)
            self.live_label.show()
            self.run_btn.setText("Stop (Esc)")
            self.run_btn.setProperty("stopping", "true")
            self.run_btn.style().unpolish(self.run_btn)
            self.run_btn.style().polish(self.run_btn)
            self.run_btn.setEnabled(True)
            self.adjustSize()
            self.resize(max(self.sizeHint().width(), 340), self.sizeHint().height())
            self.move(geo.x() + geo.width() - self.width() - 18, geo.y() + 14)
        else:
            self.live_label.hide()
            self.input.show()
            self.mode_btn.show()
            self.new_btn.show()
            self.gpu_btn.show()
            self.hide_btn.show()
            self.close_btn.show()
            self.run_btn.setText("Run")
            self.run_btn.setProperty("stopping", "false")
            self.run_btn.style().unpolish(self.run_btn)
            self.run_btn.style().polish(self.run_btn)
            self.run_btn.setEnabled(self.server_online)
            self.adjustSize()
            w = max(self.sizeHint().width(), 680)
            self.resize(w, self.sizeHint().height())
            self.move(geo.x() + (geo.width() - self.width()) // 2, geo.y() + 14)

    def _show_chip(self, text, show_replay=False):
        self.chip_text.setText(text)
        self.replay_btn.setVisible(show_replay)
        self.chip.show()
        self.adjustSize()

    def _hide_chip(self):
        self.chip.hide()
        self.adjustSize()

    def _on_run_or_stop(self):
        if self.ctrl.working:
            self.ctrl.stop_task("Stopped by user")
        else:
            self._on_submit()

    def _set_mic_style(self, state, label):
        self.mic_btn.setText(label)
        self.mic_btn.setProperty("vstate", state)
        self.mic_btn.style().unpolish(self.mic_btn)
        self.mic_btn.style().polish(self.mic_btn)

    def _set_voice_lang(self, code):
        self.voice.language = code
        for c, act in self.lang_actions.items():
            act.setChecked(c == code)
        name = {None: "Auto (中文 + English)", "zh": "中文", "en": "English"}[code]
        self._show_chip(f"Voice language: {name}", show_replay=False)

    def _show_mic_menu(self, pos):
        self.lang_menu.exec(self.mic_btn.mapToGlobal(pos))

    def _toggle_mic(self):
        if self.mic_btn.isChecked():
            self._set_mic_style("loading", "Mic…")
            self.voice.start()
        else:
            self.voice.stop()
            self._set_mic_style("off", "Mic")
            if self.chip.isVisible() and ("Listening" in self.chip_text.text() or "speech model" in self.chip_text.text()):
                self._hide_chip()

    def _on_voice_status(self, state, msg):
        if not self.voice.active and state != "error":
            self._set_mic_style("off", "Mic")
            return
        if state == "loading":
            self._set_mic_style("loading", "Mic…")
            if not self.ctrl.working:
                self._show_chip(msg, show_replay=False)
        elif state == "listening":
            self._set_mic_style("listening", "Mic ●")
            if not self.ctrl.working and self.chip.isVisible() and "speech model" in self.chip_text.text():
                self._show_chip(f"Voice ready (中文 / English) — {msg}. Just speak!", show_replay=False)
        elif state == "hearing":
            self._set_mic_style("hearing", "Hearing…")
        elif state == "transcribing":
            self._set_mic_style("transcribing", "Voice…")
        elif state == "error":
            self.mic_btn.setChecked(False)
            self._set_mic_style("off", "Mic")
            self._show_chip(msg, show_replay=False)

    def _on_voice_sentence(self, text, ms, is_stop):
        if is_stop:
            self.ctrl.stop_task("Stopped by voice")
            return
        if self.ctrl.working:
            if self.ctrl.send_say(text):
                self.live_label.setText(f"Heard: {text[:46]}")
            return
        if not self.server_online:
            self.input.setText(text)
            self._show_chip(f"Heard ({ms:.0f} ms): \"{text}\" — start GPU server first.", show_replay=False)
            return
        self._submit_task(text, f"Heard ({ms:.0f} ms): {text[:42]}")

    def _on_submit(self):
        if self.ctrl.working:
            return
        task = self.input.text().strip()
        if not task:
            return
        self.input.clear()
        self._submit_task(task, "Starting…")

    def _submit_task(self, task, status_label):
        self.input.push_history(task)
        self.input.clearFocus()
        self._set_working_ui(True, status_label)
        if self.prev_wid:
            activate_window(self.prev_wid)
        self.ctrl.start_task(task, self.effort)

    def _open_replay(self):
        if self.last_replay and Path(self.last_replay).exists():
            subprocess.Popen(["xdg-open", self.last_replay], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _quit(self):
        self.voice.stop()
        self.ctrl.reset_session()
        if self.ctrl.run:
            self.ctrl.run.over.wait(2)  # (held keys are let go and the session is closed)
        self.tray.hide()
        QApplication.quit()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event):
        if self.drag_offset is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self.drag_offset)

    def mouseReleaseEvent(self, _):
        self.drag_offset = None


def acquire_single_instance(on_raise):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(LOCK_SOCK)
        sock.listen(4)
    except OSError:
        try:
            sock.connect(LOCK_SOCK)
            sock.sendall(b"raise")
        except OSError:
            pass
        return None

    def serve():
        while True:
            try:
                conn, _ = sock.accept()
                conn.close()
                on_raise()
            except OSError:
                break

    threading.Thread(target=serve, daemon=True).start()
    return sock


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("FlashCUA")

    class Raiser(QObject):
        sig = Signal()

    raiser = Raiser()
    lock_sock = acquire_single_instance(raiser.sig.emit)
    if lock_sock is None:
        return 0

    panel = FlashCUAPanel()
    raiser.sig.connect(panel._bring_to_front)
    panel.show()
    panel.raise_()
    panel.activateWindow()
    panel.input.setFocus()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
