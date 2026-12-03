#!/usr/bin/env bash
# Copy the private W&B store to the private ERDA store; rerun to resume.
#SBATCH --job-name=ark-mirror
#SBATCH --partition=modi_long
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=16
#SBATCH --mem=32G
#SBATCH --time=2-00:00:00
#SBATCH --output=logs/%x-%j.out
set -euo pipefail
source "$HOME/modi_mount/ark/code/erda/modi/env.sh"
ark_uv
STAGE="${TMPDIR:-/tmp}/ark-mirror-$SLURM_JOB_ID"
trap 'rm -rf "$STAGE"' EXIT
uv run --quiet --python 3.13 --no-project --with wandb==0.30.0 --with 'paramiko>=3.5,<5' \
  python "$ARK_HOME/code/erda/scripts/mirror_wandb.py" \
  --wandb "${ARK_WANDB_PROJECT:?set ARK_WANDB_PROJECT to <entity>/ark-pipeline-storage}" \
  --erda "$ERDA_STORE" --stage "$STAGE" --state "$ARK_HOME/state" --workers "${MIRROR_WORKERS:-6}"
