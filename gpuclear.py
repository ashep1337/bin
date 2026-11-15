import os
import re
import time
from pathlib import Path

pool = Path("/sys/kernel/debug/ttm/page_pool")
shrinker = Path("/sys/kernel/debug/ttm/page_pool_shrink")
page_size = os.sysconf("SC_PAGE_SIZE")


def cached_bytes():
    counts = re.findall(r"^total node\d+\s*:\s*(\d+)", pool.read_text(), re.MULTILINE)
    if not counts:
        raise RuntimeError("Could not read TTM pool totals")
    return sum(map(int, counts)) * page_size


before = cached_bytes()
deadline = time.monotonic() + 30

for _ in range(20000):
    if cached_bytes() <= 256 * 1024**2 or time.monotonic() >= deadline:
        break
    shrinker.read_text()

print(f"GPU pool: {before / 1024**3:.2f} → {cached_bytes() / 1024**3:.2f} GiB")
