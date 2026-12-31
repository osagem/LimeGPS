#!/bin/zsh
# 双击即可启动 LimeGPS 图形界面（经系统“终端”运行）。
# 日常使用推荐双击同目录下的“LimeGPS 控制台.app”：它不经过终端，从始至终不会出现终端窗口。
cd -- "$(dirname -- "$0")" || exit 1

close_terminal_window() {
  # 仅系统自带“终端”支持：脚本退出后延迟关闭本脚本所在的终端窗口。
  # 延迟是为了等本脚本进程先结束、窗口回到空闲状态，避免“终止正在运行的进程”询问。
  # 首次使用时若系统询问是否允许“终端”控制“终端”，请选择“好”。
  if [[ "$TERM_PROGRAM" == "Apple_Terminal" && -n "$TTY" ]]; then
    ( sleep 0.4; /usr/bin/osascript -e "tell application \"Terminal\" to close (every window whose tty is \"$TTY\")" ) >/dev/null 2>&1 &!
  fi
}

for PY in "$HOME/anaconda3/bin/python3" "$HOME/miniconda3/bin/python3" "$(command -v python3)"; do
  [[ -x "$PY" ]] || continue
  if "$PY" -c "import tkinter" >/dev/null 2>&1; then
    "$PY" limegps_gui.py
    rc=$?
    close_terminal_window
    exit $rc
  fi
done

echo "未找到带 tkinter 的 Python 3，请安装 Python 3 后重试。"
read -r "?按回车键关闭..."
exit 1
