"""RTKBase-lite: runs RTKLIB str2str (UM980 -> local NTRIP caster + Onocoy)
and serves a small web UI with stream status, satellites, map and settings."""

import glob
import json
import os
import re
import socket
import subprocess
import threading
import time
from collections import deque
from functools import wraps
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_from_directory

from rtcm import RtcmMonitor

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
CONFIG_FILE = DATA_DIR / "config.json"
STR2STR = os.environ.get("STR2STR", "/usr/local/bin/str2str")
WEB_PORT = int(os.environ.get("WEB_PORT", "80"))
WEB_USER = os.environ.get("WEB_USER", "admin")
WEB_PASSWORD = os.environ.get("WEB_PASSWORD", "")
MONITOR_PORT = int(os.environ.get("MONITOR_PORT", "5015"))
# Only for testing: replace the serial input path entirely.
INPUT_OVERRIDE = os.environ.get("INPUT_OVERRIDE", "")

DEFAULT_CONFIG = {
    "device": "gnss",
    "baud": 460800,
    "lat": 0.0,
    "lon": 0.0,
    "height": 0.0,
    "antenna": "",
    "station_id": "",
    "msgs": "1005(10),1006(10),1008(10),1019,1020,1033(10),1042,1045,1046,"
            "1077,1087,1097,1107,1127,1230",
    "local_enabled": True,
    "local_user": "gps",
    "local_pwd": "",
    "local_port": 2101,
    "local_mount": "BASE",
    "onocoy_enabled": False,
    "onocoy_host": "servers.onocoy.com",
    "onocoy_port": 2101,
    "onocoy_mount": "",
    "onocoy_pwd": "",
}
SECRET_KEYS = ("local_pwd", "onocoy_pwd")

app = Flask(__name__, static_folder="static")
monitor = RtcmMonitor()


# ----------------------------------------------------------------------------
# Config
def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text()))
        except (OSError, json.JSONDecodeError):
            pass
    # Seed secrets from the environment on first start.
    for key, env in (("onocoy_pwd", "ONOCOY_PWD"), ("local_pwd", "LOCAL_PWD")):
        if not cfg.get(key) and os.environ.get(env):
            cfg[key] = os.environ[env]
    return cfg


def save_config(cfg):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_FILE)


def validate(new, old):
    cfg = dict(old)
    errors = []

    def num(key, typ, lo, hi):
        try:
            val = typ(new[key])
            if not lo <= val <= hi:
                raise ValueError
            cfg[key] = val
        except (KeyError, TypeError, ValueError):
            errors.append(key)

    num("baud", int, 1200, 3000000)
    num("lat", float, -90, 90)
    num("lon", float, -180, 180)
    num("height", float, -1000, 10000)
    num("local_port", int, 1, 65535)
    num("onocoy_port", int, 1, 65535)
    sid = str(new.get("station_id", "")).strip()
    if sid and not (sid.isdigit() and 1 <= int(sid) <= 4095):
        errors.append("station_id")
    cfg["station_id"] = sid
    for key in ("device", "antenna", "msgs", "local_user", "local_mount",
                "onocoy_host", "onocoy_mount"):
        val = str(new.get(key, "")).strip()
        if re.search(r"[\s@#/]", val) and key not in ("antenna",):
            errors.append(key)
        cfg[key] = val
    if not re.fullmatch(r"[0-9(),]+", cfg["msgs"]):
        errors.append("msgs")
    for key in ("local_enabled", "onocoy_enabled"):
        cfg[key] = bool(new.get(key))
    for key in SECRET_KEYS:
        val = new.get(key)
        if val is None or val == "":   # empty = keep current
            continue
        if val == "__clear__":
            cfg[key] = ""
        elif re.search(r"[@:/\s#]", val):
            errors.append(key)
        else:
            cfg[key] = val
    return cfg, sorted(set(errors))


def public_config(cfg):
    out = {k: v for k, v in cfg.items() if k not in SECRET_KEYS}
    for key in SECRET_KEYS:
        out[key + "_set"] = bool(cfg.get(key))
    return out


# ----------------------------------------------------------------------------
# str2str supervisor
class Str2Str:
    STATUS_RE = re.compile(
        r"^(\S+ \S+) \[([^\]]*)\]\s+(\d+) B\s+(\d+) bps\s*(.*)$")
    STATE = {"E": "error", "-": "closed", "W": "waiting", "C": "connected"}

    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.streams = []
        self.log = deque(maxlen=300)
        self.status = {}
        self.started = None
        self.restarts = 0
        self.restart_event = threading.Event()
        self.device_error = ""

    def resolve_device(self, cfg):
        """Return the serial port name for str2str (relative to /dev), or None.

        Unraid's Device field ignores the template's target path, so the
        receiver often appears under its host path instead of /dev/gnss.
        If the configured device is missing but exactly one serial device
        exists, use that one."""
        dev = cfg["device"]
        if os.path.exists(f"/dev/{dev}"):
            self.device_error = ""
            return dev
        candidates = sorted({os.path.realpath(p) for p in
                             glob.glob("/dev/serial/by-id/*") +
                             glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*")})
        if len(candidates) == 1:
            port = os.path.relpath(candidates[0], "/dev")
            self.device_error = ""
            self.add_log(f"/dev/{dev} niet gevonden, gebruik {candidates[0]}")
            return port
        if candidates:
            self.device_error = (f"/dev/{dev} niet gevonden; meerdere seriële apparaten "
                                 f"({', '.join(candidates)}). Koppel de ontvanger als "
                                 f"host-pad:/dev/{dev}.")
        else:
            self.device_error = (f"Geen ontvanger gevonden op /dev/{dev}. Op Unraid: vul bij "
                                 f"het Device-veld /dev/serial/by-id/<naam>:/dev/{dev} in.")
        return None

    def build(self, cfg, port):
        inp = INPUT_OVERRIDE or f"serial://{port}:{cfg['baud']}:8:n:1:off#rtcm3"
        # In this str2str (rtklibexplorer demo5) -msg applies to the -out
        # options that FOLLOW it, so it must come before them.
        args = [STR2STR, "-in", inp, "-msg", cfg["msgs"],
                "-p", str(cfg["lat"]), str(cfg["lon"]), str(cfg["height"])]
        if cfg["antenna"]:
            args += ["-a", cfg["antenna"]]
        # Without -sta, str2str passes the receiver's own 1005/1006 position
        # and station id through (same as RTKBase). With -sta, the position
        # from -p and the antenna info above are broadcast instead.
        if str(cfg.get("station_id", "")).strip():
            args += ["-sta", str(cfg["station_id"])]
        streams = [{"key": "input", "name": "Ontvanger (UM980)"},
                   {"key": "monitor", "name": "Monitor"}]
        args += ["-out", f"tcpsvr://:{MONITOR_PORT}#rtcm3"]
        if cfg["local_enabled"]:
            args += ["-out", f"ntripc://{cfg['local_user']}:{cfg['local_pwd']}"
                             f"@:{cfg['local_port']}/{cfg['local_mount']}#rtcm3"]
            streams.append({"key": "local", "name": "Lokale caster",
                            "detail": f"poort {cfg['local_port']} / {cfg['local_mount']}"})
        if cfg["onocoy_enabled"] and cfg["onocoy_pwd"] and cfg["onocoy_mount"]:
            args += ["-out", f"ntrips://:{cfg['onocoy_pwd']}@{cfg['onocoy_host']}"
                             f":{cfg['onocoy_port']}/{cfg['onocoy_mount']}#rtcm3"]
            streams.append({"key": "onocoy", "name": "Onocoy",
                            "detail": f"{cfg['onocoy_host']} / {cfg['onocoy_mount']}"})
        return args, streams

    @staticmethod
    def redact(args, cfg):
        text = " ".join(args)
        for key in SECRET_KEYS:
            if cfg.get(key):
                text = text.replace(cfg[key], "****")
        return text

    def run_forever(self):
        while True:
            cfg = load_config()
            port = cfg["device"] if INPUT_OVERRIDE else self.resolve_device(cfg)
            if port is None:
                with self.lock:
                    self.streams = []
                    self.status = {}
                if not self.log or self.device_error not in self.log[-1]:
                    self.add_log(self.device_error)
                self.restart_event.wait(10)
                self.restart_event.clear()
                continue
            args, streams = self.build(cfg, port)
            with self.lock:
                self.streams = streams
                self.status = {}
                self.started = time.time()
            self.add_log("start: " + self.redact(args, cfg))
            monitor.reset()
            try:
                self.proc = subprocess.Popen(
                    args, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    text=True, bufsize=1)
            except OSError as exc:
                self.add_log(f"kan str2str niet starten: {exc}")
                time.sleep(10)
                continue
            reader = threading.Thread(target=self.read_stderr, args=(self.proc, cfg), daemon=True)
            reader.start()
            while self.proc.poll() is None:
                if self.restart_event.wait(1):
                    self.restart_event.clear()
                    self.add_log("herstart op verzoek")
                    self.proc.terminate()
                    try:
                        self.proc.wait(10)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                    break
            else:
                self.add_log(f"str2str gestopt (code {self.proc.returncode}), herstart over 5 s")
                self.restarts += 1
                time.sleep(5)

    def read_stderr(self, proc, cfg):
        for line in proc.stderr:
            line = line.rstrip()
            for key in SECRET_KEYS:
                if cfg.get(key):
                    line = line.replace(cfg[key], "****")
            m = self.STATUS_RE.match(line)
            if m:
                self.parse_status(m)
            elif line:
                self.add_log(line)
                if "stream server start error" in line:
                    self.add_log("een stream kon niet worden geopend: controleer de ontvanger "
                                 "(apparaat, baudrate) en of poort 2101/5015 vrij is")

    def parse_status(self, m):
        states, nbytes, bps, rest = m.group(2), int(m.group(3)), int(m.group(4)), m.group(5)
        msgs = dict((int(i), t.strip()) for i, t in
                    re.findall(r"\((\d+)\)\s*(.*?)(?=\(\d+\)|$)", rest))
        with self.lock:
            self.status = {
                "time": time.time(),
                "bytes": nbytes,
                "bps": bps,
                "states": [self.STATE.get(c, "closed") for c in states],
                "msgs": msgs,
            }

    def add_log(self, text):
        line = time.strftime("%Y-%m-%d %H:%M:%S ") + text
        self.log.append(line)
        print(line, flush=True)  # also visible in `docker logs`

    def snapshot(self):
        with self.lock:
            st = dict(self.status)
            streams = []
            for i, s in enumerate(self.streams):
                if s["key"] == "monitor":
                    continue
                state = st.get("states", [])[i] if i < len(st.get("states", [])) else "closed"
                msg = st.get("msgs", {}).get(i, "")
                item = dict(s, state=state, message=msg)
                if s["key"] == "local":
                    if state == "connected":
                        mm = re.match(r"(\d+) clients", msg)
                        item["clients"] = int(mm.group(1)) if mm else 1
                    else:
                        item["clients"] = 0
                streams.append(item)
            running = self.proc is not None and self.proc.poll() is None
            return {
                "running": running,
                "uptime": round(time.time() - self.started) if self.started and running else 0,
                "restarts": self.restarts,
                "input_bytes": st.get("bytes", 0),
                "input_bps": st.get("bps", 0),
                "status_age": round(time.time() - st["time"], 1) if st.get("time") else None,
                "streams": streams,
                "device_error": self.device_error,
            }


str2str = Str2Str()


def monitor_loop():
    while True:
        try:
            with socket.create_connection(("127.0.0.1", MONITOR_PORT), timeout=5) as s:
                s.settimeout(30)
                while True:
                    data = s.recv(4096)
                    if not data:
                        break
                    monitor.feed(data)
        except OSError:
            pass
        time.sleep(2)


# ----------------------------------------------------------------------------
# Web
def auth_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if WEB_PASSWORD:
            a = request.authorization
            if not a or a.username != WEB_USER or a.password != WEB_PASSWORD:
                return Response("Inloggen vereist", 401,
                                {"WWW-Authenticate": 'Basic realm="RTKBase"'})
        return func(*args, **kwargs)
    return wrapper


@app.get("/")
@auth_required
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/status")
@auth_required
def api_status():
    cfg = load_config()
    return jsonify({
        "server": str2str.snapshot(),
        "rtcm": monitor.status(),
        "position": {"lat": cfg["lat"], "lon": cfg["lon"], "height": cfg["height"]},
        "onocoy_missing_pwd": cfg["onocoy_enabled"] and not (cfg["onocoy_pwd"] and cfg["onocoy_mount"]),
    })


@app.get("/api/config")
@auth_required
def api_config():
    return jsonify(public_config(load_config()))


@app.post("/api/config")
@auth_required
def api_config_save():
    new = request.get_json(silent=True) or {}
    cfg, errors = validate(new, load_config())
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400
    save_config(cfg)
    str2str.restart_event.set()
    return jsonify({"ok": True})


@app.post("/api/restart")
@auth_required
def api_restart():
    str2str.restart_event.set()
    return jsonify({"ok": True})


@app.get("/api/log")
@auth_required
def api_log():
    return jsonify(list(str2str.log))


def main():
    if not CONFIG_FILE.exists():
        save_config(load_config())
    threading.Thread(target=str2str.run_forever, daemon=True).start()
    threading.Thread(target=monitor_loop, daemon=True).start()
    from waitress import serve  # noqa: PLC0415
    serve(app, host="0.0.0.0", port=WEB_PORT, threads=4)


if __name__ == "__main__":
    main()
