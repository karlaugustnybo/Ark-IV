# Inside python:3.13-bookworm (the CoreWeave image): tools, environment, driver.
set -euo pipefail
cd "$ARK_RUN"
TIPPECANOE="$ARK_HOME/tippecanoe-2.75.1"
if [ ! -x "$TIPPECANOE/bin/tippecanoe" ]; then
  rm -rf /tmp/tippecanoe-$SLURM_JOB_ID
  git clone -q --depth 1 --branch 2.75.1 https://github.com/felt/tippecanoe /tmp/tippecanoe-$SLURM_JOB_ID
  make -s -C /tmp/tippecanoe-$SLURM_JOB_ID -j"$(nproc)" >/dev/null
  make -s -C /tmp/tippecanoe-$SLURM_JOB_ID install PREFIX="$TIPPECANOE" >/dev/null
fi
export PATH="$TIPPECANOE/bin:$ARK_HOME/bin:$PATH"  # apptainer resets PATH
export UV_PROJECT_ENVIRONMENT="$ARK_RUN/.venv" UV_PYTHON_PREFERENCE=only-system UV_FROZEN=1
uv sync --frozen --group edge -q
uv pip install -q 'paramiko>=3.5,<5'
if [ -n "${ARK_PREPARE_ONLY:-}" ]; then
  tippecanoe --version; .venv/bin/python -c "import duckdb, h3, paramiko, ark_pipeline; print('environment ok')"
  exit 0
fi
exec .venv/bin/python sandbox/erda/scripts/modi_driver.py
