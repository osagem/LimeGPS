#!/bin/zsh
# 双击即可启动 LimeGPS 图形界面
cd -- "$(dirname -- "$0")" || exit 1
for PY in "$HOME/anaconda3/bin/python3" "$HOME/miniconda3/bin/python3" "$(command -v python3)"; do
  [[ -x "$PY" ]] || continue
  if "$PY" -c "import tkinter" >/dev/null 2>&1; then
    exec "$PY" limegps_gui.py
  fi
done
echo "未找到带 tkinter 的 Python 3，请安装 Python 3 后重试。"
read -r "?按回车键关闭..."
