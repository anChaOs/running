#!/usr/bin/env bash
set -euo pipefail

# Idempotent deployment for the Tokyo SSH Bilibili dual-cover uploader (e.g. aliyun_jp).
# Reuses the existing us-west1 GCS bucket from cloud_yt (100 GB/month Always Free egress to Japan).
# Uploads bilibili_upload.py, ssh_worker.py, and cookies.json to <SSH_HOST>:~/bili-uploader/
# and configures ~/.bili-cloud/config.json to use runner="ssh" with default_line="qn".

SSH_HOST="${1:-${BILI_SSH_HOST:-aliyun_jp}}"
REMOTE_DIR="${BILI_REMOTE_DIR:-~/bili-uploader}"
LOCAL_COOKIES="${BILI_LOCAL_COOKIES:-$HOME/Movies/running-content/.biliup/cookies.json}"
LOCAL_SA_KEY="${BILI_LOCAL_SA_KEY:-$HOME/Movies/running-content/.bili-cloud/gcs-sa.json}"
CONFIG_PATH="$HOME/Movies/running-content/.bili-cloud/config.json"
YT_CONFIG_PATH="$HOME/Movies/running-content/.yt-cloud/config.json"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PUBLISH_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd "$PUBLISH_DIR/../.." && pwd)"
PY="${BILI_PYTHON:-$REPO_ROOT/.venv/bin/python}"
if [[ ! -x "$PY" ]]; then
  COMMON_GIT="$(git -C "$REPO_ROOT" rev-parse --git-common-dir 2>/dev/null || true)"
  if [[ -n "$COMMON_GIT" && -x "$(cd "$REPO_ROOT" && cd "$COMMON_GIT/.." && pwd)/.venv/bin/python" ]]; then
    PY="$(cd "$REPO_ROOT" && cd "$COMMON_GIT/.." && pwd)/.venv/bin/python"
  else
    PY="python3"
  fi
fi

echo "==> Target SSH host: ${SSH_HOST}  Remote dir: ${REMOTE_DIR}"

echo "==> 1/5 Ensuring remote directory & Python dependencies (requests, cryptography)..."
ssh "$SSH_HOST" "mkdir -p ${REMOTE_DIR} && chmod 700 ${REMOTE_DIR}"
ssh "$SSH_HOST" 'bash -s' <<'REMOTE'
set -euo pipefail
if python3 -c "import requests, cryptography" >/dev/null 2>&1; then
  echo "    remote python3 already has requests & cryptography"
else
  echo "    installing requests & cryptography into ~/bili-uploader/.venv ..."
  python3 -m venv ~/bili-uploader/.venv
  ~/bili-uploader/.venv/bin/pip install --quiet --upgrade requests cryptography
fi
REMOTE

echo "==> 2/5 Uploading worker scripts (bilibili_upload.py, ssh_worker.py)..."
scp -q "$PUBLISH_DIR/bilibili_upload.py" "$SCRIPT_DIR/ssh_worker.py" "${SSH_HOST}:${REMOTE_DIR}/"
ssh "$SSH_HOST" "chmod 700 ${REMOTE_DIR}/ssh_worker.py"

echo "==> 3/5 Validating and syncing Bilibili cookies.json..."
if [[ -f "$LOCAL_COOKIES" ]]; then
  "$PY" - "$PUBLISH_DIR" "$LOCAL_COOKIES" <<'PY'
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import bilibili_upload

bilibili_upload.load_cookies(Path(sys.argv[2]))
PY
  scp -q "$LOCAL_COOKIES" "${SSH_HOST}:${REMOTE_DIR}/cookies.json"
  ssh "$SSH_HOST" "chmod 600 ${REMOTE_DIR}/cookies.json"
  echo "    Synced ${LOCAL_COOKIES} -> ${SSH_HOST}:${REMOTE_DIR}/cookies.json"
else
  echo "    WARNING: ${LOCAL_COOKIES} not found; run 'bilibili_cloud.py sync-cookies --runner ssh' later." >&2
fi

echo "==> 4/5 Syncing GCS Service Account key (auto-refreshing auth)..."
if [[ -f "$LOCAL_SA_KEY" ]]; then
  scp -q "$LOCAL_SA_KEY" "${SSH_HOST}:${REMOTE_DIR}/gcs-sa.json"
  ssh "$SSH_HOST" "chmod 600 ${REMOTE_DIR}/gcs-sa.json"
  echo "    Synced ${LOCAL_SA_KEY} -> ${SSH_HOST}:${REMOTE_DIR}/gcs-sa.json"
else
  echo "    INFO: ${LOCAL_SA_KEY} not found; worker will fall back to short-lived --token-file." >&2
fi

echo "==> 5/5 Updating local CLI config -> ${CONFIG_PATH}"
mkdir -p "$(dirname "$CONFIG_PATH")"
"$PY" - "$CONFIG_PATH" "$YT_CONFIG_PATH" "$SSH_HOST" "$REMOTE_DIR" <<'PY'
import json
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
yt_path = Path(sys.argv[2])
ssh_host = sys.argv[3]
remote_dir = sys.argv[4]

cfg = {}
if cfg_path.is_file():
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
elif yt_path.is_file():
    yt = json.loads(yt_path.read_text(encoding="utf-8"))
    project = yt.get("project", "")
    cfg = {
        "project": project,
        "region": yt.get("region", "us-west1"),
        "bucket": yt.get("bucket") or (f"running-yt-stage-{project}" if project else ""),
        "job": "running-bili-upload",
        "secret_name": "bilibili-cookies",
        "default_limit": 6,
    }

cfg["runner"] = "ssh"
cfg["ssh_host"] = ssh_host
cfg["remote_dir"] = remote_dir
cfg["default_line"] = "qn"
cfg.setdefault("default_limit", 6)

cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
chmod 600 "$CONFIG_PATH"

echo "==> DONE. Bilibili uploader configured to use SSH host '${SSH_HOST}' (line: qn)."
