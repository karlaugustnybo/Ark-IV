"""Build the MODI code payload on the laptop: tracked and unignored files plus the private extras.

Reuses the CoreWeave launcher's payload builder (secret scan included). Writes
<out>/payload-<sha>.tar with payload-identity.json inside, ready to copy to
$ARK_HOME/code/ (for example through the ERDA mount).
"""
import io
import json
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "sandbox/coreweave/scripts"))
import cloud_run  # noqa: E402

extras = json.loads((ROOT / "sandbox/coreweave/results/cloud-run.json").read_text())["extras"]
data, identity = cloud_run.payload(extras)
buffer = io.BytesIO(data)
with tarfile.open(fileobj=buffer, mode="a") as archive:
    raw = json.dumps(identity, indent=1).encode()
    item = tarfile.TarInfo("payload-identity.json")
    item.size = len(raw)
    archive.addfile(item, io.BytesIO(raw))
out = Path(sys.argv[1]) / f"payload-{identity['payload_sha256'][:12]}.tar"
out.write_bytes(buffer.getvalue())
print(json.dumps({**identity, "path": str(out)}))
