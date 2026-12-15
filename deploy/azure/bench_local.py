"""Bounded, read-only Docker resource probe of a named disposable Compose project.

This is a lower-bound local-mode probe, not hosted acceptance. It never starts or
removes containers, and refuses to inspect a non-smoke project or the 5.2 PoC.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import time
import urllib.request


def docker(*args: str) -> str:
    return subprocess.run([os.environ.get("UDYOG_DOCKER", "docker"), *args],
                          check=True, capture_output=True, text=True).stdout


def mib(value: str) -> float:
    match = re.fullmatch(r"([0-9.]+)(B|KiB|MiB|GiB)", value.split(" / ", 1)[0].strip())
    if match is None:
        raise ValueError("unrecognized Docker memory unit")
    number, unit = match.groups()
    return float(number) * {"B": 1 / 1048576, "KiB": 1 / 1024,
                            "MiB": 1, "GiB": 1024}[unit]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--project", required=True)
    p.add_argument("--api-port", type=int, required=True)
    p.add_argument("--web-port", type=int, required=True)
    p.add_argument("--seconds", type=int, default=15)
    a = p.parse_args()
    if not a.project.startswith("udyogsaathi-smoke-") or not 5 <= a.seconds <= 30:
        p.error("requires a disposable smoke project and 5-30 seconds")
    ids = docker("ps", "-q", "--filter", f"label=com.docker.compose.project={a.project}").split()
    if len(ids) != 3:
        p.error("expected exactly the disposable web, api and db containers")
    names = docker("ps", "--filter", f"label=com.docker.compose.project={a.project}",
                   "--format", "{{.Names}}").splitlines()
    if {name.rsplit("-", 2)[-2] for name in names} != {"web", "api", "db"}:
        p.error("container identity mismatch")

    end = time.monotonic() + a.seconds
    counts = {"web": 0, "api": 0}

    def request(service: str, port: int, path: str) -> None:
        while time.monotonic() < end:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
                    if r.status == 200:
                        counts[service] += 1
            except (OSError, TimeoutError):
                pass

    samples = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(request, "web", a.web_port, "/activity") for _ in range(4)]
        futures += [pool.submit(request, "api", a.api_port, "/rates") for _ in range(4)]
        while time.monotonic() < end:
            rows = [json.loads(line) for line in docker("stats", "--no-stream", "--format", "{{json .}}", *ids).splitlines()]
            samples.append({"mib": round(sum(mib(row["MemUsage"]) for row in rows), 1),
                            "cpu_pct_one_core": round(sum(float(row["CPUPerc"].rstrip("%")) for row in rows), 1),
                            "per_service": {row["Name"].rsplit("-", 2)[-2]: round(mib(row["MemUsage"]), 1)
                                            for row in rows}})
        for future in futures:
            future.result()
    print(json.dumps({"project": a.project, "mode": "offline lower bound",
                      "seconds": a.seconds, "successful_requests": counts,
                      "samples": samples,
                      "peak_mib": max(row["mib"] for row in samples),
                      "peak_cpu_pct_one_core": max(row["cpu_pct_one_core"] for row in samples)}, indent=2))


if __name__ == "__main__":
    main()
