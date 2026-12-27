"""What the GPUs are doing: who holds memory, and what a run cost.

Everything comes from nvidia-smi and degrades to "unknown" without it."""

from __future__ import annotations

import subprocess
import threading
import time
from typing import Any


def _smi(query: str) -> list[list[str]]:
    try:
        out = subprocess.run(["nvidia-smi", query, "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if out.returncode:
        return []
    return [[c.strip() for c in line.split(",")] for line in out.stdout.splitlines() if line.strip()]


def _num(x: str) -> float:
    try:
        return float(x)
    except ValueError:
        return 0.0


def holders(min_mib: int = 1000) -> list[dict[str, Any]]:
    """Processes that compute on a GPU and hold a relevant part of it."""
    by_pid: dict[str, dict[str, Any]] = {}
    for row in _smi("--query-compute-apps=pid,used_memory,process_name"):
        if len(row) < 3:
            continue
        name = ",".join(row[2:]).split(" --")[0]
        p = by_pid.setdefault(row[0], {"pid": int(_num(row[0])), "mib": 0.0, "name": name})
        p["mib"] += _num(row[1])
    return [p for p in by_pid.values() if p["mib"] >= min_mib]


def cards() -> list[dict[str, Any]]:
    """Each GPU at this moment."""
    return [{"index": int(_num(r[0])), "name": r[1].replace("NVIDIA ", "").replace("GeForce ", ""),
             "used_gb": round(_num(r[2]) / 1024, 1), "total_gb": round(_num(r[3]) / 1024),
             "busy_pct": round(_num(r[4])), "temp_c": round(_num(r[5])), "watts": round(_num(r[6]))}
            for r in _smi("--query-gpu=index,name,memory.used,memory.total,utilization.gpu,"
                          "temperature.gpu,power.draw") if len(r) == 7]


def is_ollama(holder: dict[str, Any]) -> bool:
    return "ollama" in holder["name"]


def describe(hs: list[dict[str, Any]]) -> str:
    return ", ".join(f"{h['name'].rsplit('/', 1)[-1]} (pid {h['pid']}, {h['mib'] / 1024:.1f} GB)" for h in hs)


def _mem_available_gb() -> float:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024**2
    except OSError:
        pass
    return 0.0


class Telemetry(threading.Thread):
    """Samples the GPUs and RAM while a run is going on."""

    def __init__(self, every_s: float = 2.0):
        super().__init__(daemon=True, name="telemetry")
        self._every = every_s
        self._halt = threading.Event()
        self._ram0 = _mem_available_gb()
        self._ram_low = self._ram0
        self._vram0 = self._vram = 0.0
        self._joule = self._seconds = self._watt_peak = 0.0
        self._clock = self._temp = 0.0
        self._n = 0

    def baseline(self) -> None:
        """What the desktop uses, which is not the model's. Programs that
        compute are left out: they are about to go, or are the model itself."""
        used = sum(_num(r[0]) for r in _smi("--query-gpu=memory.used"))
        self._vram0 = max(0.0, used - sum(h["mib"] for h in holders()))
        self._ram0 = self._ram_low = _mem_available_gb()

    def run(self) -> None:
        last = None
        while not self._halt.is_set():
            rows = _smi("--query-gpu=memory.used,power.draw,clocks.gr,temperature.gpu")
            now = time.monotonic()
            if rows and all(len(r) == 4 for r in rows):
                watt = sum(_num(r[1]) for r in rows)
                self._vram = max(self._vram, sum(_num(r[0]) for r in rows))
                self._watt_peak = max(self._watt_peak, watt)
                self._clock = max(self._clock, *(_num(r[2]) for r in rows))
                self._temp = max(self._temp, *(_num(r[3]) for r in rows))
                if last is not None:
                    self._joule += watt * (now - last)
                    self._seconds += now - last
                last = now
                self._n += 1
            self._ram_low = min(self._ram_low, _mem_available_gb())
            self._halt.wait(self._every)

    def stop(self) -> dict[str, Any]:
        self._halt.set()
        if self.is_alive():
            self.join(12)
        if not self._n:
            return {}
        return {
            "vram_gb": round(max(0.0, self._vram - self._vram0) / 1024, 1),
            "ram_gb": round(max(0.0, self._ram0 - self._ram_low), 1),
            "gpu_watt_avg": round(self._joule / self._seconds) if self._seconds else None,
            "gpu_watt_max": round(self._watt_peak),
            "gpu_wh": round(self._joule / 3600, 1),
            "gpu_mhz_max": round(self._clock),
            "gpu_temp_max": round(self._temp),
        }
