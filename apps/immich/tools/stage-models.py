"""Run on the trusted workstation, not inside the cluster. Requires curl and kubectl."""

import hashlib
import subprocess
import tempfile
from pathlib import Path

LOCK = Path(__file__).resolve().parents[1] / "kustomization-runtime" / "models.lock"
JOB = "job/immich-ml-loader-v2-r2"
CACHE = Path(__file__).resolve().parents[3] / "tmp" / "immich-models"


def verify_file(bundle, path, size, expected):
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        block = bundle.read(min(remaining, 1024 * 1024))
        if not block:
            raise SystemExit(f"Incomplete file: {path}")
        digest.update(block)
        remaining -= len(block)
    if digest.hexdigest() != expected:
        raise SystemExit(f"Checksum mismatch: {path}")


def download(bundle, lock):
    for line in lock.decode().splitlines():
        expected, size, revision, path = line.split()
        _, model, _, filename = path.split("/", 3)
        url = f"https://huggingface.co/immich-app/{model}/resolve/{revision}/{filename}"
        print(f"Downloading {model}/{filename}", flush=True)
        offset = bundle.tell()
        # curl checks redirect bodies too. Enforce the exact final size below.
        transfer_limit = max(int(size), 16 * 1024)
        subprocess.run(
            ["curl", "-q", "--fail", "--silent", "--show-error", "--location",
             "--proto", "=https", "--proto-redir", "=https", "--connect-timeout", "20",
             "--max-time", "600", "--max-filesize", str(transfer_limit), url],
            stdout=bundle, check=True,
        )
        if bundle.tell() - offset != int(size):
            raise SystemExit(f"Unexpected file size: {path}")
        bundle.seek(offset)
        verify_file(bundle, path, int(size), expected)


def prepare_bundle(lock):
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    cached = CACHE / (hashlib.sha256(lock).hexdigest() + ".bundle")
    if cached.exists():
        print("Rechecking locally cached model files...", flush=True)
        with cached.open("rb") as bundle:
            for entry in lock.decode().splitlines():
                expected, size, _, path = entry.split()
                verify_file(bundle, path, int(size), expected)
            if bundle.read(1):
                raise SystemExit(f"Unexpected trailing data in {cached}")
    else:
        # Publish only a complete bundle; retain it across failed kubectl sessions.
        with tempfile.TemporaryDirectory(dir=CACHE) as tmp:
            staged = Path(tmp) / "models"
            with staged.open("x+b") as bundle:
                download(bundle, lock)
            staged.replace(cached)
    return cached


def main():
    context = subprocess.check_output(["kubectl", "config", "current-context"], text=True).strip()
    kubectl = ["kubectl", "--context", context, "-n", "immich"]
    lock = LOCK.read_bytes()
    deployed = subprocess.check_output(
        kubectl + ["get", "configmap", "immich-ml-bootstrap-v2", "-o", "jsonpath={.data.models\\.lock}"]
    )
    if deployed != lock:
        raise SystemExit("Deployed model lock differs. Check context and sync status.")
    subprocess.run(kubectl + ["exec", JOB, "-c", "loader", "--", "python", "-I", "-c",
                   "import os,sys; sys.exit(not os.access('/models', os.W_OK) or os.path.exists('/models/verified'))"],
                   check=True)
    if input(f"Stage verified models on {context} / immich only? Type yes: ") != "yes":
        raise SystemExit("Cancelled")
    cached = prepare_bundle(lock)
    try:
        with cached.open("rb") as bundle:
            print("All checksums matched. Transferring to the offline loader...", flush=True)
            subprocess.run(kubectl + ["exec", "-i", JOB, "-c", "loader", "--", "python",
                           "-I", "-B", "/bootstrap/cache.py", "receive", hashlib.sha256(lock).hexdigest()],
                           stdin=bundle, check=True)
        subprocess.run(kubectl + ["wait", "--for=condition=complete", JOB, "--timeout=180s"], check=True)
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"Check the Job before retrying. Local bundle retained at {cached}") from error
    cached.unlink()
    print("Verified on the volume. Remove the loader from GitOps before starting ML.")


if __name__ == "__main__":
    main()
