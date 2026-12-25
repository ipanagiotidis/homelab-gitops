"""Run on the trusted workstation, not inside the cluster. Requires curl and kubectl."""

import hashlib
import subprocess
import tempfile
from pathlib import Path

LOCK = Path(__file__).resolve().parents[1] / "kustomization-runtime" / "models.lock"
JOB = "job/immich-ml-loader-v2"


def download(bundle, lock):
    for line in lock.decode().splitlines():
        expected, size, revision, path = line.split()
        _, model, _, filename = path.split("/", 3)
        url = f"https://huggingface.co/immich-app/{model}/resolve/{revision}/{filename}"
        print(f"Downloading {model}/{filename}", flush=True)
        offset = bundle.tell()
        subprocess.run(
            ["curl", "-q", "--fail", "--silent", "--show-error", "--location",
             "--proto", "=https", "--proto-redir", "=https", "--connect-timeout", "20",
             "--max-time", "600", "--max-filesize", size, url],
            stdout=bundle, check=True,
        )
        if bundle.tell() - offset != int(size):
            raise SystemExit(f"Unexpected file size: {path}")
        bundle.seek(offset)
        digest = hashlib.sha256()
        while block := bundle.read(1024 * 1024):
            digest.update(block)
        if digest.hexdigest() != expected:
            raise SystemExit(f"Checksum mismatch: {path}")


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
    with tempfile.TemporaryFile() as bundle:
        download(bundle, lock)
        bundle.seek(0)
        print("All checksums matched. Transferring to the offline loader...", flush=True)
        subprocess.run(kubectl + ["exec", "-i", JOB, "-c", "loader", "--", "python",
                       "-I", "-B", "/bootstrap/cache.py", "receive", hashlib.sha256(lock).hexdigest()],
                       stdin=bundle, check=True)
    subprocess.run(kubectl + ["wait", "--for=condition=complete", JOB, "--timeout=180s"], check=True)
    print("Verified on the volume. Remove the loader from GitOps before starting ML.")


if __name__ == "__main__":
    main()
