#!/bin/bash
# 打包 jacar-archive skill，输出到指定目录，供其他 agent / 机器安装。
#
# 用法：./pack.sh [输出目录]      默认 ~/Downloads（不存在则用当前目录）
set -euo pipefail

SRC="$(cd "$(dirname "$0")/.." && pwd)"
exec python3 "$SRC/scripts/pack.py" "$@"
