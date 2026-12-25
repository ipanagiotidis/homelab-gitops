"""Offline loader and init container. Only the Git-owned lock selects files."""

from contextlib import nullcontext
import hashlib
import os
import sys
import tempfile
import time
from pathlib import Path

LOCK = Path(__file__).with_name("models.lock")
MODELS = Path("/models/verified")
SYNC_INTERVAL = 8 * 1024 * 1024


def check_files(stream=None, destination=None):
    """Only publish fixed-length, verified bytes. Never unpack an uploaded archive."""
    for entry in LOCK.read_text().splitlines():
        expected, size, _, name = entry.split()
        if stream is not None:
            reader = nullcontext(stream)
        else:
            path = MODELS / name
            if path.resolve() != path or not path.is_file() or path.stat().st_size != int(size):
                raise SystemExit(f"Invalid model file: {name}")
            reader = path.open("rb")
        target = destination / name if destination else Path(os.devnull)
        if destination:
            target.parent.mkdir(parents=True, exist_ok=True)
        remaining = int(size)
        digest = hashlib.sha256()
        pending = 0
        with reader as source, target.open("wb") as output:
            while remaining:
                block = source.read(min(remaining, 1024 * 1024))
                if not block:
                    raise SystemExit(f"Incomplete transfer: {name}")
                output.write(block)
                digest.update(block)
                remaining -= len(block)
                # Bound dirty writes to NFS and the init container's disk cache.
                pending += len(block)
                if destination and (pending >= SYNC_INTERVAL or not remaining):
                    output.flush()
                    os.fsync(output.fileno())
                    pending = 0
        if digest.hexdigest() != expected:
            raise SystemExit(f"Checksum mismatch: {name}")


if __name__ == "__main__":
    action = sys.argv[1]
    if action == "wait":
        while not MODELS.is_dir():
            time.sleep(5)
        check_files()
        print("Model cache verified")
    elif action == "receive":
        if sys.argv[2] != hashlib.sha256(LOCK.read_bytes()).hexdigest():
            raise SystemExit("Local and deployed model locks differ")
        if MODELS.exists():
            raise SystemExit("Refusing to overwrite the existing model cache")
        with tempfile.TemporaryDirectory(dir=MODELS.parent) as tmp:
            staged = Path(tmp) / "incoming"
            check_files(sys.stdin.buffer, staged)
            staged.rename(MODELS)
    elif action == "prepare":
        # Copy only verified files into a pod-local volume, not a live NAS view.
        check_files(destination=Path("/cache"))
    else:
        raise SystemExit("Unknown action")
