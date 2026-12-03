#!/usr/bin/env bash
# One-minute check that a node reaches the ERDA store with the MODI key.
#SBATCH --job-name=ark-store-check
#SBATCH --partition=modi_devel
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=2
#SBATCH --mem=2G
#SBATCH --time=00:10:00
#SBATCH --output=logs/%x-%j.out
set -euo pipefail
source "$HOME/modi_mount/ark/code/erda/modi/env.sh"
ark_uv
uv run --quiet --python 3.13 --no-project --with 'paramiko>=3.5,<5' python - <<'PY'
import hashlib, os, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, os.path.expandvars("$ARK_HOME/code/erda/scripts"))
from erda_store import ErdaStore
store = ErdaStore.from_url(os.environ["ERDA_STORE"])
with tempfile.TemporaryDirectory() as folder:
    probe = Path(folder) / "probe.bin"
    probe.write_bytes(os.urandom(256 << 20))
    sha = hashlib.sha256(probe.read_bytes()).hexdigest()
    started = time.monotonic(); store.upload(probe, "receipts/.probe.bin"); up = time.monotonic() - started
    started = time.monotonic(); store.download("receipts/.probe.bin", Path(folder) / "back.bin"); down = time.monotonic() - started
    assert hashlib.sha256((Path(folder) / "back.bin").read_bytes()).hexdigest() == sha
    store._call(lambda sftp: sftp.remove(store.path("receipts/.probe.bin")))
store.write_json("receipts/.probe.json", {"n": 1})
store.write_json("receipts/.probe.json", {"n": 2})
assert store.read_json("receipts/.probe.json") == {"n": 2}
store._call(lambda sftp: sftp.remove(store.path("receipts/.probe.json")))
print(f"store ok: 256 MiB up {256/up:.1f} MiB/s, down {256/down:.1f} MiB/s; top level {store.listdir('.')}")
PY
