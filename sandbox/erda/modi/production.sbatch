#!/usr/bin/env bash
# ARK pipeline build on one MODI node; resubmit to resume from the ERDA journal.
# Usage (from $ARK_HOME): sbatch code/erda/modi/production.sbatch code/payloads/payload-<sha>.tar
# Fixture check first: ARK_MODE=fixture sbatch --job-name=ark-fixture --time=12:00:00 code/erda/modi/production.sbatch ...
# ARK_MODE, ARK_BUILD and ARK_KEEP reach the driver (see scripts/modi_driver.py).
# ARK_PREPARE_ONLY=1 builds the tools and environment, then stops before the driver.
#SBATCH --job-name=ark-production
#SBATCH --partition=modi_long
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=128
#SBATCH --mem=230G
#SBATCH --time=3-00:00:00
#SBATCH --output=logs/%x-%j.out
set -euo pipefail
# 128 logical CPUs and 230G (of 240000 MB) is the whole node, so no other job shares its /tmp.
source "$HOME/modi_mount/ark/code/erda/modi/env.sh"
ark_uv
export ARK_PAYLOAD="$(realpath "${1:?payload tar}")"
export ARK_RUN="${TMPDIR:-/tmp}/ark-run-$SLURM_JOB_ID"
export ARK_DEADLINE_EPOCH="$(date -d "$(squeue -h -j "$SLURM_JOB_ID" -o %e)" +%s)"
SIF="$ARK_HOME/python-3.13-bookworm.sif"
trap 'rm -rf "$ARK_RUN"' EXIT
mkdir -p "$ARK_RUN"
tar -xf "$ARK_PAYLOAD" -C "$ARK_RUN"
export APPTAINER_CACHEDIR="${TMPDIR:-/tmp}/apptainer-cache-$USER" APPTAINER_TMPDIR="${TMPDIR:-/tmp}"
[ -f "$SIF" ] || apptainer pull "$SIF" docker://python:3.13-bookworm
apptainer exec --bind "$ARK_RUN" "$SIF" bash "$ARK_RUN/sandbox/erda/modi/inside.sh"
