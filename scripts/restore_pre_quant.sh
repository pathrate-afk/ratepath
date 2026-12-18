#!/usr/bin/env bash
# RatePath — Pre-Quant Skills Restore Script
# Safely restores all existing files that Phases 2-3 may eventually touch from
# the timestamped Phase 0 backup archive (or falls back to git checkout if needed).
#
# Usage:
#   bash scripts/restore_pre_quant.sh                  # Restore backed-up existing files
#   bash scripts/restore_pre_quant.sh --remove-engine  # Also remove isolated engines/quant_skills/

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ARCHIVE="${REPO_ROOT}/dist/backups/pre_quant_20261218_1540.tar.gz"
CHECKSUM_FILE="${REPO_ROOT}/dist/backups/pre_quant_20261218_1540.sha256"

cd "${REPO_ROOT}"

if [[ -f "${ARCHIVE}" ]]; then
  if [[ -f "${CHECKSUM_FILE}" ]] && command -v sha256sum >/dev/null 2>&1; then
    (cd "$(dirname "${ARCHIVE}")" && sha256sum -c "$(basename "${CHECKSUM_FILE}")")
  fi
  echo "[RatePath] Restoring pre-quant files from ${ARCHIVE}..."
  tar -xzf "${ARCHIVE}" -C "${REPO_ROOT}"
  echo "[RatePath] Restored all 12 backed-up files cleanly."
else
  echo "[RatePath] Archive not found at ${ARCHIVE}; falling back to git checkout from main..."
  git checkout main -- \
    functions/api/telegram-webhook.js \
    backend/config.py \
    backend/schema.sql \
    backend/agents/daily_drill.py \
    backend/evaluator.py \
    .github/workflows/ratepath_worker.yml \
    .github/workflows/ratepath_daily_drill.yml \
    .github/workflows/tests.yml \
    frontend/index.html \
    frontend/styles/terminal.css \
    frontend/js/app.js \
    frontend/js/i18n.js
fi

if [[ "${1:-}" == "--remove-engine" ]]; then
  echo "[RatePath] Removing isolated engines/quant_skills/ and preview artifacts..."
  rm -rf "${REPO_ROOT}/engines/quant_skills" "${REPO_ROOT}/frontend/previews/quant-card-preview.html"
  echo "[RatePath] Quant engine removed."
fi

echo "[RatePath] Pre-quant restore complete."
