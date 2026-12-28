"""Общие поля локальных замеров."""

import subprocess
import sys
from pathlib import Path
from statistics import median


def memory():
    result = {}
    status = Path("/proc/self/status")
    if status.exists():
        for line in status.read_text().splitlines():
            if line.startswith(("VmHWM:", "VmRSS:")):
                result[line.split(":")[0] + "_KiB"] = int(line.split()[1])
    return result


def summary(values):
    stats = {"median": median(values), "max": max(values)}
    if len(values) >= 20:
        stats["p95"] = sorted(values)[-1 - len(values) // 20]
    return {key: round(value, 3) for key, value in stats.items()}


def environment():
    return {
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip(),
        "dirty": bool(subprocess.check_output(["git", "status", "--porcelain"])),
        **memory(),
    }
