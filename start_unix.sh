#!/usr/bin/env bash
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEV_ROOT="$(cd "${ROOT_DIR}/.." && pwd)"
export PYTHONPATH="${ROOT_DIR}/src"
export CHUANSHU_DATA_DIR="${DEV_ROOT}/runtime/数据"
export CHUANSHU_INPUT_DIR="${DEV_ROOT}/runtime/输入"
mkdir -p "${CHUANSHU_DATA_DIR}" "${CHUANSHU_INPUT_DIR}"
python3 -u -m chuanshu --root "${ROOT_DIR}" --port 8766 "$@"
