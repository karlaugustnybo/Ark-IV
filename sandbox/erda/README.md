# ARK on KU ERDA / MODI

Private storage and compute on UCPH ERDA (10 TB) and its MODI Slurm cluster
(8 nodes × 64 cores / 128 Slurm CPUs, 240,000 MB schedulable RAM, 226 GB node-local `/tmp`). This is the
CoreWeave sandbox's counterpart. Data policy is unchanged: everything here
stays in the private ERDA account; nothing is published.

## Model

- **Data lives on ERDA** in `ark-store/`. The layout is the `LocalStore` layout
  (`blobs/file-<sha256>`, `manifests/`, `catalogs/`) plus
  `wandb/<collection>/v<N>/`, the mirrored W&B catalog artifacts and their
  inventories, and `receipts/`.
- **Jobs work on node `/tmp`.** A job restores its inputs from ERDA over SFTP,
  computes, and writes records and blobs back through `ErdaStore`
  (`--cloud-store sftp://io.erda.dk/ark-store`). A resubmitted job resumes by
  record key.
- **`~/modi_mount/ark` (50 GB quota)** holds only tools, code payloads, secrets,
  logs and progress journals. Compute nodes see `~/modi_mount` but not
  `~/erda_mount` (that mount exists only in the notebook container).

```
~/modi_mount/ark/
  secrets/      erda_ed25519 (SFTP key, in ERDA Setup → SFTP as "ark-modi-erda"),
                known_hosts (ERDA RSA key, SHA256 d+oJRfuhkZ2GWpS257nBk1U6Fq/wZLFY/KCxwEAu7Qg),
                wandb_api_key       — all mode 600
  bin/uv, python/, python-3.13-bookworm.sif, tippecanoe-2.75.1/
  code/erda/    this directory;  code/payloads/payload-<sha>.tar
  logs/, state/ Slurm output, mirror.json, production-<job>.json
```

## Control

There is no SSH to MODI. You control it from a JupyterHub session
(https://oidc.erda.dk/MODI/hub/, KU login + 2FA, Slurm Notebook image). Use its
terminal, which agents can drive through the Jupyter terminal websocket. Code
moves laptop → ERDA mount → notebook → `modi_mount`:

```bash
# laptop
rsync -a --delete --exclude __pycache__ sandbox/erda/ ~/ERDA/ark-code/erda/
PYTHONPATH=$PWD uv run --project sandbox/coreweave --frozen \
  python sandbox/erda/modi/payload.py ~/ERDA/ark-code/payloads
# MODI notebook terminal
rsync -a --delete --exclude '._*' ~/erda_mount/ark-code/ ~/modi_mount/ark/code/
cd ~/modi_mount/ark
export ERDA_SFTP_USER=<ERDA SFTP login>              # required by every job
export ARK_WANDB_PROJECT=<entity>/ark-pipeline-storage  # mirror.sbatch only
sbatch code/erda/modi/store-check.sbatch            # SFTP round trip and throughput
sbatch code/erda/modi/mirror.sbatch                 # W&B → ERDA; rerun to resume
ARK_PREPARE_ONLY=1 sbatch code/erda/modi/production.sbatch code/payloads/payload-<sha>.tar
ARK_MODE=fixture sbatch --job-name=ark-fixture --time=12:00:00 \
  code/erda/modi/production.sbatch code/payloads/payload-<sha>.tar   # small end-to-end check
sbatch code/erda/modi/production.sbatch code/payloads/payload-<sha>.tar   # full, nothing reused
squeue -u $USER; cat state/<mode>-<job>.json
```

Jobs keep running after the browser closes. Only the notebook server needs the
session.

## Pieces

- `scripts/erda_store.py`: the `Store` over paramiko SFTP. Uploads go to a
  temporary name and are renamed into place, so an existing `file-<sha256>` is
  complete. ERDA lacks `posix-rename` and answers EACCES when removing a missing
  file, so rewritten JSON is replaced by stat, remove and rename. Dropped
  connections are reopened.
- **Session limit.** ERDA rejects a user's 17th concurrent SFTP session ("Too
  many open sessions", counting the notebook's `erda_mount`) and rate-limits new
  connections ("Exceeded rate limit"); both arrive as e-mail warnings, and
  connections from MODI are then refused for hours. `ErdaStore` therefore shares
  one pool per process (4 sessions by default, `ARK_RESTORE_WORKERS`, default 6, in
  the driver) and closes an SSH transport together with its SFTP channel. The
  driver closes its idle sessions before each `ark` step. One stream already gets
  ~58 MiB/s and 8 streams ~66 MB/s, so more sessions buy little. The notebook
  container cannot reach port 22; only compute nodes can.
- `scripts/mirror_wandb.py`: every `pipeline-file` artifact becomes a blob,
  checked against its SHA-256; every other artifact version is copied entry by
  entry, with `_artifact.json` written last. W&B run telemetry is skipped.
- `scripts/modi_driver.py`: restores what the CoreWeave driver restored, from
  ERDA. `ARK_MODE=fixture` runs `ark build fixture` (every production stage on
  the stratified IUCN sample) as a cheap end-to-end check, keeping the selected
  sample on ERDA under `fixture-samples/` so later checks skip the archive scan; the default runs
  `ark build production`, then the DNA, phylogenetic and opportunity stages.
  The build is `modi-<mode>` unless ARK_BUILD says otherwise. Every stage's
  outputs are uploaded (`--persist-all`; ERDA has no 200 GB cap), so the next
  build of the same name restores unchanged stages. Uploads run on
  `ARK_UPLOAD_WORKERS` (default 4) threads, sharing the build's 4 sessions, while later stages compute; a stage is
  journaled only once all its blobs are stored. Other builds' records are
  reused only when ARK_KEEP names them (e.g. `ARK_KEEP=production` for the
  cloud build). The served bundle is retained as the catalog `<build>-bundle`.
- `modi/production.sbatch` + `modi/inside.sh`: run in `python:3.13-bookworm`
  under apptainer (the CoreWeave image, no root). They build tippecanoe 2.75.1
  once into `modi_mount` and run `uv sync --frozen --group edge` into node `/tmp`.
