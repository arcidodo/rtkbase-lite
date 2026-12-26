"""Minimal RTCM3 stream decoder: frame parsing, message rates, MSM satellite
counts and station position (1005/1006). No external dependencies."""

import math
import threading
import time
from collections import defaultdict, deque

SYSTEMS = {
    107: "GPS",
    108: "GLONASS",
    109: "Galileo",
    110: "SBAS",
    111: "QZSS",
    112: "BeiDou",
    113: "NavIC",
}


def _crc24q(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= 0x1864CFB
    return crc & 0xFFFFFF


class BitReader:
    def __init__(self, data: bytes):
        self.v = int.from_bytes(data, "big")
        self.n = len(data) * 8
        self.pos = 0

    def u(self, bits: int) -> int:
        shift = self.n - self.pos - bits
        if shift < 0:
            raise ValueError("bitstream too short")
        self.pos += bits
        return (self.v >> shift) & ((1 << bits) - 1)

    def s(self, bits: int) -> int:
        val = self.u(bits)
        if val & (1 << (bits - 1)):
            val -= 1 << bits
        return val


def ecef_to_geodetic(x, y, z):
    a = 6378137.0
    f = 1 / 298.257223563
    e2 = f * (2 - f)
    lon = math.atan2(y, x)
    p = math.hypot(x, y)
    lat = math.atan2(z, p * (1 - e2))
    h = 0.0
    for _ in range(10):
        n = a / math.sqrt(1 - e2 * math.sin(lat) ** 2)
        h = p / math.cos(lat) - n
        lat = math.atan2(z, p * (1 - e2 * n / (n + h)))
    return math.degrees(lat), math.degrees(lon), h


class RtcmMonitor:
    """Feed raw bytes with feed(); read a snapshot with status()."""

    RATE_WINDOW = 10.0  # seconds

    def __init__(self):
        self.lock = threading.Lock()
        self.buf = bytearray()
        self.reset()

    def reset(self):
        with self.lock:
            self.buf.clear()
            self.counts = defaultdict(int)
            self.times = defaultdict(lambda: deque(maxlen=200))
            self.last_seen = {}
            self.msm = {}  # system -> {epoch, mask, prev, sigs}
            self.station = None
            self.crc_errors = 0
            self.bytes = 0
            self.last_frame = None

    # ------------------------------------------------------------------
    def feed(self, data: bytes):
        with self.lock:
            self.bytes += len(data)
            self.buf.extend(data)
            self._parse()

    def _parse(self):
        buf = self.buf
        while True:
            start = buf.find(b"\xd3")
            if start < 0:
                buf.clear()
                return
            if start:
                del buf[:start]
            if len(buf) < 3:
                return
            length = ((buf[1] & 0x03) << 8) | buf[2]
            total = 3 + length + 3
            if len(buf) < total:
                return
            frame = bytes(buf[:total])
            if _crc24q(frame[:-3]) != int.from_bytes(frame[-3:], "big"):
                self.crc_errors += 1
                del buf[:1]
                continue
            del buf[:total]
            if length >= 2:
                self._handle(frame[3:3 + length])

    def _handle(self, payload: bytes):
        now = time.time()
        msg = (payload[0] << 4) | (payload[1] >> 4)
        self.counts[msg] += 1
        self.times[msg].append(now)
        self.last_seen[msg] = now
        self.last_frame = now
        try:
            if msg in (1005, 1006):
                self._station(payload, msg)
            elif 1071 <= msg <= 1137 and 1 <= msg % 10 <= 7:
                self._msm(payload, msg)
        except ValueError:
            pass

    def _station(self, payload, msg):
        r = BitReader(payload)
        r.u(12)
        sta_id = r.u(12)
        r.u(6)          # ITRF year
        r.u(4)          # GPS/GLO/GAL/ref-station indicators
        x = r.s(38) * 1e-4
        r.u(2)
        y = r.s(38) * 1e-4
        r.u(2)
        z = r.s(38) * 1e-4
        ant_h = r.u(16) * 1e-4 if msg == 1006 else None
        lat, lon, h = ecef_to_geodetic(x, y, z)
        self.station = {
            "msg": msg, "id": sta_id, "lat": lat, "lon": lon, "h": h,
            "antenna_height": ant_h, "time": time.time(),
        }

    def _msm(self, payload, msg):
        system = SYSTEMS.get(msg // 10)
        if not system:
            return
        r = BitReader(payload)
        r.u(12)              # message number
        r.u(12)              # station id
        epoch = r.u(30)
        r.u(1)               # multiple message bit
        r.u(3 + 7 + 2 + 2 + 1 + 3)
        satmask = r.u(64)
        sigmask = r.u(32)
        st = self.msm.get(system)
        if st is None or st["epoch"] != epoch:
            prev = st["mask"] if st else 0
            st = {"epoch": epoch, "mask": 0, "prev": prev, "sigs": 0}
            self.msm[system] = st
        st["mask"] |= satmask
        st["sigs"] |= sigmask
        st["time"] = time.time()

    # ------------------------------------------------------------------
    def status(self):
        now = time.time()
        with self.lock:
            messages = []
            for msg in sorted(self.counts):
                ts = [t for t in self.times[msg] if now - t <= self.RATE_WINDOW]
                messages.append({
                    "type": msg,
                    "count": self.counts[msg],
                    "rate": round(len(ts) / self.RATE_WINDOW, 2),
                    "age": round(now - self.last_seen[msg], 1),
                })
            sats = []
            for system, st in self.msm.items():
                age = now - st.get("time", 0)
                n = max(bin(st["mask"]).count("1"), bin(st["prev"]).count("1"))
                sats.append({
                    "system": system,
                    "sats": n if age < 30 else 0,
                    "signals": bin(st["sigs"]).count("1"),
                    "age": round(age, 1),
                })
            order = list(SYSTEMS.values())
            sats.sort(key=lambda s: order.index(s["system"]))
            return {
                "bytes": self.bytes,
                "crc_errors": self.crc_errors,
                "last_frame_age": round(now - self.last_frame, 1) if self.last_frame else None,
                "messages": messages,
                "satellites": sats,
                "total_sats": sum(s["sats"] for s in sats),
                "station": self.station,
            }
