# Sourced by the MODI jobs. Secrets are read from files and never echoed.
# Layout (all under the 50 GB modi_mount quota; data lives on ERDA and node /tmp):
#   $ARK_HOME/secrets/{erda_ed25519,known_hosts,wandb_api_key}  mode 600
#   $ARK_HOME/bin/uv, $ARK_HOME/python/  tools
#   $ARK_HOME/code/                       pipeline payloads
#   $ARK_HOME/logs/, $ARK_HOME/state/     job output and progress journals
export ARK_HOME="${ARK_HOME:-$HOME/modi_mount/ark}"
# Set ERDA_SFTP_USER (the ERDA SFTP login) before sourcing; it is not stored here.
export ERDA_SFTP_USER="${ERDA_SFTP_USER:?set ERDA_SFTP_USER to the ERDA SFTP login}"
export ERDA_SFTP_KEY="$ARK_HOME/secrets/erda_ed25519"
export ERDA_SFTP_KNOWN_HOSTS="$ARK_HOME/secrets/known_hosts"
export ERDA_STORE="${ERDA_STORE:-sftp://io.erda.dk/ark-store}"
export UV_PYTHON_INSTALL_DIR="$ARK_HOME/python"
export UV_CACHE_DIR="${TMPDIR:-/tmp}/ark-uv-cache-$USER"
export UV_NO_MODIFY_PATH=1
export PATH="$ARK_HOME/bin:$PATH"
if [ -s "$ARK_HOME/secrets/wandb_api_key" ]; then
  WANDB_API_KEY="$(cat "$ARK_HOME/secrets/wandb_api_key")"
  export WANDB_API_KEY
fi
export WANDB_SILENT=true

ark_uv() {
  # The standalone uv binary in $ARK_HOME/bin (no root, no shell profile changes).
  if [ ! -x "$ARK_HOME/bin/uv" ]; then
    curl -LsSf https://astral.sh/uv/0.13.6/install.sh | env UV_INSTALL_DIR="$ARK_HOME/bin" sh >/dev/null
  fi
}
