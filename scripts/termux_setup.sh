#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

echo "========================================================"
echo "  Colab GPU Studio — Android Termux 一键安装与启动脚本"
echo "========================================================"

SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

# Android shared storage (/storage/emulated/0 or /sdcard) blocks symlinks and exec permissions.
# Automatically relocate/sync into Termux $HOME/colab-gpu-studio when run from shared storage.
case "$SRC_DIR" in
  /storage/*|/sdcard/*)
    TARGET_DIR="$HOME/colab-gpu-studio"
    echo "[提示] 检测到当前目录位于安卓共享存储 ($SRC_DIR)，不支持软链接与可执行权限。"
    echo "       正在自动同步到 Termux 内部目录: $TARGET_DIR ..."
    mkdir -p "$TARGET_DIR"
    cp -rf "$SRC_DIR"/* "$TARGET_DIR"/
    if [ -f "$SRC_DIR/.env.example" ]; then
      cp -f "$SRC_DIR/.env.example" "$TARGET_DIR/.env.example"
    fi
    if [ -f "$SRC_DIR/.env" ] && [ ! -f "$TARGET_DIR/.env" ]; then
      cp -f "$SRC_DIR/.env" "$TARGET_DIR/.env"
    fi
    ROOT_DIR="$TARGET_DIR"
    ;;
  *)
    ROOT_DIR="$SRC_DIR"
    ;;
esac

cd "$ROOT_DIR"

if ! command -v pkg >/dev/null 2>&1; then
  echo "提示：未检测到 Termux pkg 命令，将尝试使用当前系统 Python 环境运行。"
else
  echo "[1/4] 正在安装系统基础与预编译扩展包 (python, python-cryptography, python-pillow)..."
  pkg update -y
  pkg install -y python python-pip python-cryptography python-pillow git openssl libffi
fi

if [ ! -x ".venv/bin/python" ] || ! grep -q "include-system-site-packages = true" ".venv/pyvenv.cfg" 2>/dev/null; then
  rm -rf .venv
  echo "[2/4] 正在创建本地 Python 虚拟环境（复用系统预编译扩展）..."
  python3 -m venv --system-site-packages .venv
fi

echo "[3/4] 正在安装 Python 依赖（使用 Termux 专用二进制轮子仓库，无需现场编译）..."
./.venv/bin/pip install --upgrade pip

# Clean requirements for Termux:
# 1. psycopg is postgres driver, not needed for SQLite
# 2. cryptography and pillow are already provided by Termux pkg
# 3. argon2-cffi was legacy unused dependency
grep -Ev '^(psycopg|cryptography==|pillow==|argon2)' requirements.lock > .requirements-termux.txt

# Use TUR PyPI index so pydantic-core and other native extensions download precompiled aarch64 wheels directly
./.venv/bin/pip install \
  --extra-index-url https://termux-user-repository.github.io/pypi/ \
  --prefer-binary \
  -r .requirements-termux.txt

rm -f .requirements-termux.txt

# Check the system builds against the locked security floors without compiling replacements.
if ! ./.venv/bin/pip install --dry-run --no-index --no-deps \
  "$(sed -n 's/^cryptography==/cryptography>=/p' requirements.lock)" \
  "$(sed -n 's/^pillow==/pillow>=/p' requirements.lock)"; then
  echo "请先用 pkg 升级 python-cryptography 和 python-pillow，再重新启动。" >&2
  exit 1
fi

echo "[4/4] 启动 Colab GPU Studio..."
if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock || true
  echo "已开启 Termux WakeLock 防止后台休眠。"
fi

export PYTHONPATH="$ROOT_DIR/api${PYTHONPATH:+:$PYTHONPATH}"
exec ./.venv/bin/python -m app.launcher --host 127.0.0.1 --port 8788
