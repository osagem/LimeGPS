#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LimeGPS 图形化启动器。

提供三个核心能力：
1. 选择名为 LimeGPS 的可执行文件；
2. 选择 RINEX 星历文件（附 NASA CDDIS 下载指引）；
3. 手动输入南北纬、东西经与海拔，自动组装并执行 LimeGPS 命令。
"""

from __future__ import annotations

import atexit
import json
import math
import mimetypes
import os
import pty
import queue
import re
import secrets
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import webbrowser
from datetime import datetime, timedelta, timezone, tzinfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qs, urlparse

try:  # Python 3.9+
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment,misc]

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_TITLE = "LimeGPS 控制台"
DOWNLOAD_URL = "https://cddis.nasa.gov/archive/gnss/data/daily/2026/brdc/"
PROGRAM_NAME = "LimeGPS"
MAX_DURATION_SEC = 86400

GPS_EPOCH = datetime(1980, 1, 6, 0, 0, 0)  # GPS 时起点（1980-01-06 00:00:00）
DEFAULT_LEAP_SECONDS = 18  # 星历文件未注明"LEAP SECONDS"时的回退值
TIME_MODES = ("T", "t", "off")


def system_is_dark() -> bool:
    """判断 macOS 是否处于深色外观（决定提示文字配色）。"""
    if sys.platform == "darwin":
        try:
            res = subprocess.run(
                ["defaults", "read", "-g", "AppleInterfaceStyle"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            return res.stdout.strip().lower() == "dark"
        except (OSError, subprocess.SubprocessError):
            return False
    return False

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "limegps_gui_config.json"
MAP_ASSET_DIR = BASE_DIR / "map_assets" / "leaflet"
MAP_APP_BIN = BASE_DIR / "map_window.app" / "Contents" / "MacOS" / "LimeGPSMap"

DEFAULT_PROG = "/Users/osagem/Documents/ham/github/LimeGPS/LimeGPS"

DEFAULTS = {
    "prog": DEFAULT_PROG,
    "eph": "",
    "lat": "37.389927",
    "lat_hemi": "N",
    "lon": "122.042072",
    "lon_hemi": "W",
    "hgt": "100",
    "gain": "1.0",
    "duration": "",
    "time_mode": "T",
}


class InputError(ValueError):
    """用户输入校验失败。"""


def format_number(value: float, max_decimals: int = 8) -> str:
    """格式化数字并去掉多余的尾随 0。"""
    text = f"{value:.{max_decimals}f}".rstrip("0").rstrip(".")
    if text in ("", "-0"):
        return "0"
    return text


def _parse_float(raw: str, label: str) -> float:
    text = raw.strip()
    if not text:
        raise InputError(f"请填写{label}。")
    try:
        value = float(text)
    except ValueError:
        raise InputError(f"{label}必须是数字，当前为“{raw}”。") from None
    if not math.isfinite(value):
        raise InputError(f"{label}必须是有限数字。")
    return value


class NavMeta(NamedTuple):
    """从 RINEX 导航文件提取的元数据（时标均为 GPS 时间）。"""

    tocs: tuple[datetime, ...]
    leap_seconds: int


def _iana_zone_name() -> str | None:
    """尝试取得系统时区的 IANA 名称（如 Asia/Shanghai）。"""
    if ZoneInfo is None:
        return None
    candidates: list[str] = []
    env = os.environ.get("TZ", "").strip().lstrip(":")
    if env:
        candidates.append(env)
    for etc in ("/etc/localtime", "/etc/timezone"):
        try:
            if etc == "/etc/localtime":
                real = os.path.realpath(etc)
                if "/zoneinfo/" in real:
                    candidates.append(real.split("/zoneinfo/", 1)[1])
            else:
                text = Path(etc).read_text(encoding="utf-8", errors="ignore").strip()
                if text:
                    candidates.append(text)
        except OSError:
            continue
    for name in candidates:
        if not name:
            continue
        try:
            ZoneInfo(name)
        except Exception:
            continue
        return name
    return None


def local_zone() -> tuple[tzinfo, str]:
    """返回 (本地时区, 时区名称)；优先使用 IANA 名称，回退为缩写（如 CST）。"""
    name = _iana_zone_name()
    if name is not None and ZoneInfo is not None:
        return ZoneInfo(name), name
    fixed = datetime.now().astimezone().tzinfo
    if fixed is None:
        fixed = timezone.utc
    return fixed, (fixed.tzname(None) or "本地时区")


def format_utc_offset(offset: timedelta) -> str:
    total = int(round(offset.total_seconds()))
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    hours, rem = divmod(total, 3600)
    return f"UTC{sign}{hours:02d}:{rem // 60:02d}"


def zone_offset_label(local_dt: datetime, tz: tzinfo) -> str:
    """给定本地时刻在该时区下的 UTC 偏移标签（自动处理夏令时）。"""
    offset = local_dt.replace(tzinfo=tz).utcoffset() or timedelta(0)
    return format_utc_offset(offset)


_LOCAL_TIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d,%H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
)


def parse_local_time(text: str) -> datetime:
    """解析 24 小时制的本地时间输入，返回不带时区的 datetime。"""
    raw = " ".join(text.strip().replace("：", ":").split())
    if not raw:
        raise InputError("请填写本地时间，或点击“读取本地时间”。")
    parsed: datetime | None = None
    for fmt in _LOCAL_TIME_FORMATS:
        try:
            parsed = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        break
    if parsed is None:
        raise InputError(
            "时间格式应为 YYYY-MM-DD HH:MM:SS（24 小时制），例如 2026-12-31 20:30:00。"
        )
    if parsed.year <= 1980:
        raise InputError("LimeGPS 要求起始时间晚于 1980 年。")
    return parsed


def local_to_gps(
    local_dt: datetime, tz: tzinfo, leap_seconds: int
) -> tuple[datetime, datetime]:
    """本地时间 → (UTC, GPS 时间)；二者均为不带时区的 datetime。"""
    utc_dt = (
        local_dt.replace(tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
    )
    return utc_dt, utc_dt + timedelta(seconds=leap_seconds)


_RINEX2_EPOCH_RE = re.compile(
    r"^\s{0,2}(\d{1,2})\s+(\d{2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\.\d+"
)
_RINEX3_EPOCH_RE = re.compile(
    r"^[A-Z]\d{2}\s+(\d{4})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})(?:\.\d+)?"
)
_NAV_CACHE: dict[tuple[str, int, int], NavMeta | None] = {}


def _safe_datetime(*parts: int) -> datetime | None:
    try:
        return datetime(*parts)
    except ValueError:
        return None


def read_nav_meta(nav_path: str) -> NavMeta | None:
    """读取 RINEX 导航文件的 TOC 列表与闰秒数；无法解析时返回 None。"""
    if not nav_path.strip():
        return None
    path = Path(os.path.abspath(os.path.expanduser(nav_path.strip())))
    try:
        st = path.stat()
    except OSError:
        return None
    if not path.is_file() or path.name.lower().endswith(".gz"):
        return None
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key in _NAV_CACHE:
        return _NAV_CACHE[key]

    tocs: set[datetime] = set()
    leap = DEFAULT_LEAP_SECONDS
    in_header = True
    meta: NavMeta | None = None
    try:
        with path.open("r", encoding="ascii", errors="ignore") as fh:
            for line in fh:
                if in_header:
                    if "LEAP SECONDS" in line:
                        first = line[:60].split()
                        if first and first[0].isdigit():
                            leap = int(first[0])
                    elif "END OF HEADER" in line:
                        in_header = False
                    continue
                m3 = _RINEX3_EPOCH_RE.match(line)
                if m3 is not None and len(line) > 22 and any(
                    c in line[20:] for c in ".DdEe"
                ):
                    y, mo, dd, hh, mi, ss = (int(g) for g in m3.groups())
                    dt = _safe_datetime(y, mo, dd, hh, mi, ss)
                    if dt is not None:
                        tocs.add(dt)
                    continue
                m2 = _RINEX2_EPOCH_RE.match(line)
                if m2 is not None and any(c in line[22:] for c in "DdEe"):
                    _prn, yy, mo, dd, hh, mi, ss = (int(g) for g in m2.groups())
                    dt = _safe_datetime(yy + 2000 if yy < 80 else yy + 1900,
                                        mo, dd, hh, mi, ss)
                    if dt is not None:
                        tocs.add(dt)
    except OSError:
        return None
    if tocs:
        meta = NavMeta(tuple(sorted(tocs)), leap)
    if len(_NAV_CACHE) >= 8:
        _NAV_CACHE.clear()
    _NAV_CACHE[key] = meta
    return meta


def _format_toc_range(tmin: datetime, tmax: datetime) -> str:
    def stamp(dt: datetime, with_date: bool = True) -> str:
        fmt = "%Y-%m-%d %H:%M" if with_date else "%H:%M"
        return dt.strftime(fmt) + ("" if dt.second == 0 else f":{dt.second:02d}")

    if tmin.date() == tmax.date():
        return f"{stamp(tmin)}–{stamp(tmax, with_date=False)}（GPS 时）"
    return f"{stamp(tmin)} – {stamp(tmax)}（GPS 时）"


def check_gps_time(
    meta: NavMeta | None, gps_dt: datetime, flag: str
) -> tuple[bool, str]:
    """预校验起始时间在 LimeGPS 中是否可用，返回 (是否可用, 说明)。"""
    if meta is None or not meta.tocs:
        return True, "未解析到该星历的 TOC，是否可用将由 LimeGPS 启动时判断。"
    tmin, tmax = meta.tocs[0], meta.tocs[-1]
    rng = _format_toc_range(tmin, tmax)
    stamp = gps_dt.strftime("%Y-%m-%d %H:%M:%S")
    if flag == "-t":
        if not (tmin <= gps_dt <= tmax):
            return (
                False,
                f"⚠ GPS 时间 {stamp} 超出星历 TOC 覆盖范围 {rng}，-t 会启动失败；"
                "请改用 -T 模式或更换星历文件。",
            )
        if not any(abs((gps_dt - toc).total_seconds()) < 3600.0 for toc in meta.tocs):
            return (
                False,
                f"⚠ GPS 时间 {stamp} 前后 1 小时内没有星历记录（LimeGPS 要求 TOC 与起始时间"
                "相差小于 1 小时），-t 会启动失败；请改用 -T 模式或更换星历文件。",
            )
        return True, f"✓ GPS 时间在星历 TOC 覆盖范围 {rng} 内，-t 可用。"

    # -T：LimeGPS 把 TOC/TOE 整体平移到 floor(g0.sec/7200)*7200 附近
    sec = int((gps_dt - GPS_EPOCH).total_seconds())
    aligned = GPS_EPOCH + timedelta(seconds=sec // 7200 * 7200)
    offset = (gps_dt - aligned).total_seconds()
    if any(
        abs(offset - (toc - tmin).total_seconds()) < 3600.0 for toc in meta.tocs
    ):
        return (
            True,
            f"星历 TOC 覆盖 {rng}；-T 会把 TOC/TOE 整体平移到起始时刻"
            f"（基准对齐 GPS {aligned:%H:%M}），任意时间均可运行。",
        )
    return (
        False,
        "⚠ 当前星历经 -T 平移后，起始时刻前后 1 小时内没有星历记录，无法运行；"
        "请更换星历文件或改用 -t。",
    )


def build_command(
    prog: str,
    eph: str,
    lat_text: str,
    lat_hemi: str,
    lon_text: str,
    lon_hemi: str,
    hgt_text: str,
    gain_text: str,
    duration_text: str = "",
    time_args: list[str] | None = None,
) -> tuple[list[str], str]:
    """校验输入并返回 (argv, 可读命令)。失败时抛出 InputError。"""
    # 1. 程序路径
    prog_raw = prog.strip()
    if not prog_raw:
        raise InputError("请选择 LimeGPS 可执行文件。")
    prog_path = Path(os.path.abspath(os.path.expanduser(prog_raw)))
    if not prog_path.exists():
        raise InputError(f"找不到程序：{prog_path}")
    if not prog_path.is_file():
        raise InputError(f"程序路径不是文件：{prog_path}")
    if prog_path.name != PROGRAM_NAME:
        raise InputError(
            f"程序名称必须为 {PROGRAM_NAME}，当前文件名为“{prog_path.name}”。"
        )
    if not os.access(prog_path, os.X_OK):
        raise InputError(f"该文件没有可执行权限：{prog_path}")

    # 2. 星历文件
    eph_raw = eph.strip()
    if not eph_raw:
        raise InputError("请选择 RINEX 星历文件（如 brdc3650.26n）。")
    eph_path = Path(os.path.abspath(os.path.expanduser(eph_raw)))
    if not eph_path.exists():
        raise InputError(f"找不到星历文件：{eph_path}")
    if not eph_path.is_file():
        raise InputError(f"星历路径不是文件：{eph_path}")
    if eph_path.name.lower().endswith(".gz"):
        raise InputError(
            "LimeGPS 不能直接读取 .gz 压缩包，请先解压得到 .n / .rnx 文件。"
        )

    # 3. 经纬度与海拔
    lat = _parse_float(lat_text, "纬度")
    if not 0.0 <= lat <= 90.0:
        raise InputError("纬度必须在 0 到 90 之间；南纬请选择“南纬 S”后输入正数。")
    if lat_hemi not in ("N", "S"):
        raise InputError("请选择纬度方向（北纬 N / 南纬 S）。")

    lon = _parse_float(lon_text, "经度")
    if not 0.0 <= lon <= 180.0:
        raise InputError("经度必须在 0 到 180 之间；西经请选择“西经 W”后输入正数。")
    if lon_hemi not in ("E", "W"):
        raise InputError("请选择经度方向（东经 E / 西经 W）。")

    hgt = _parse_float(hgt_text, "海拔")
    if not -1000.0 <= hgt <= 100000.0:
        raise InputError("海拔范围应为 -1000 到 100000 米。")

    signed_lat = lat if lat_hemi == "N" or lat == 0 else -lat
    signed_lon = lon if lon_hemi == "E" or lon == 0 else -lon
    location = ",".join(
        (format_number(signed_lat), format_number(signed_lon), format_number(hgt, 3))
    )

    # 4. 可选项
    gain = _parse_float(gain_text, "射频增益")
    if not 0.0 <= gain <= 1.0:
        raise InputError("射频增益必须在 0.0 到 1.0 之间。")

    argv = [
        str(prog_path),
        "-e",
        str(eph_path),
        "-l",
        location,
        "-a",
        format_number(gain, 4),
    ]

    if time_args:
        argv += list(time_args)

    if duration_text.strip():
        duration = _parse_float(duration_text, "仿真时长")
        if duration < 0 or duration > MAX_DURATION_SEC:
            raise InputError(f"仿真时长范围为 0 到 {MAX_DURATION_SEC} 秒。")
        argv += ["-d", format_number(duration, 1)]

    return argv, shlex.join(argv)


MAP_PAGE_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LimeGPS · 地图选点</title>
<link rel="stylesheet" href="/assets/leaflet.css">
<style>
  html, body { height: 100%; }
  body { margin: 0; display: flex; flex-direction: column; overflow: hidden;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Helvetica Neue", Arial, sans-serif;
    color: #1f2328; background: #fff; }
  header { flex: none; display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 10px 16px; border-bottom: 1px solid #e5e7eb; }
  header h1 { margin: 0; font-size: 15px; font-weight: 600; letter-spacing: .2px; }
  header p { margin: 2px 0 0; font-size: 12px; color: #6b7280; }
  .badge { flex: none; font-size: 11px; color: #1d4ed8; background: #eff6ff; border-radius: 999px;
    padding: 3px 9px; white-space: nowrap; }
  #map { flex: 1; min-height: 0; background: #eef1f4; }
  footer { flex: none; padding: 10px 16px 12px; border-top: 1px solid #e5e7eb; background: #fafafa;
    display: flex; flex-direction: column; gap: 9px; }
  .coords { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .coord { background: #fff; border: 1px solid #e5e7eb; border-radius: 9px; padding: 6px 10px; min-width: 0; }
  .coord .label { font-size: 11px; color: #6b7280; }
  .coord .value { margin-top: 1px; font-size: 13px; font-weight: 600; font-variant-numeric: tabular-nums;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .coord .value.empty { color: #9ca3af; font-weight: 500; }
  .actions { display: flex; align-items: center; gap: 10px; }
  #confirm { flex: 1; height: 38px; border: 0; border-radius: 9px; background: #2563eb; color: #fff;
    font-size: 14px; font-weight: 600; cursor: pointer; transition: background .15s; }
  #confirm:hover:not(:disabled) { background: #1d4ed8; }
  #confirm:disabled { background: #bfdbfe; cursor: not-allowed; }
  #msg { margin: 0; min-height: 16px; font-size: 12px; color: #6b7280; }
  #msg.ok { color: #15803d; }
  #msg.err { color: #b91c1c; }
  .pick-pin { background: transparent; border: none; }
  .pick-pin .pin { position: absolute; left: 2px; top: 3px; width: 24px; height: 24px;
    border-radius: 50% 50% 50% 0; background: #2563eb; border: 3px solid #fff; box-sizing: border-box;
    transform: rotate(-45deg); box-shadow: 0 3px 10px rgba(15, 23, 42, .35); }
  .leaflet-control-attribution { font-size: 10px; }
  @media (max-width: 420px) { header p { display: none; } }
</style>
</head>
<body>
<header>
  <div>
    <h1>选择 GPS 坐标</h1>
    <p>点击地图放置标记，拖动标记可微调；确认后坐标将回填到 LimeGPS 控制台。</p>
  </div>
  <span class="badge">OpenStreetMap · 免费开源</span>
</header>
<div id="map"></div>
<footer>
  <div class="coords">
    <div class="coord"><div class="label">纬度</div><div class="value empty" id="latValue">尚未选择</div></div>
    <div class="coord"><div class="label">经度</div><div class="value empty" id="lonValue">尚未选择</div></div>
  </div>
  <div class="actions">
    <button id="confirm" type="button" disabled>确定并回填坐标</button>
  </div>
  <p id="msg"></p>
</footer>
<script src="/assets/leaflet.js"></script>
<script>
(function () {
  'use strict';
  var TOKEN = __TOKEN_JSON__;
  var INITIAL = __INITIAL_JSON__;
  var confirmBtn = document.getElementById('confirm');
  var latValue = document.getElementById('latValue');
  var lonValue = document.getElementById('lonValue');
  var msg = document.getElementById('msg');

  if (!window.L) {
    msg.className = 'err';
    msg.textContent = '地图库 Leaflet 加载失败，请确认 map_assets/leaflet 资源完整。';
    return;
  }

  var map = L.map('map', {
    zoomControl: false,
    worldCopyJump: true,
    attributionControl: true
  });
  L.control.zoom({ position: 'bottomright' }).addTo(map);
  L.control.scale({ position: 'bottomleft', imperial: false }).addTo(map);

  var osm = L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors'
  });
  var topo = L.tileLayer('https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png', {
    maxZoom: 17,
    subdomains: 'abc',
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors, SRTM | &copy; <a href="https://opentopomap.org" target="_blank" rel="noopener">OpenTopoMap</a> (CC-BY-SA)'
  });
  osm.addTo(map);
  L.control.layers({ 'OpenStreetMap 标准': osm, 'OpenTopoMap 地形': topo }, null, { position: 'topright' }).addTo(map);

  if (INITIAL) {
    map.setView([INITIAL.lat, INITIAL.lon], 13);
  } else {
    map.setView([20, 0], 2);
  }

  var marker = null;
  var selected = null;
  var pinIcon = L.divIcon({
    className: 'pick-pin',
    html: '<div class="pin"></div>',
    iconSize: [28, 34],
    iconAnchor: [14, 32]
  });

  function normalizeLon(lon) {
    return ((lon + 540) % 360) - 180;
  }

  function renderValue(el, absText, hemi) {
    el.textContent = absText + '° ' + hemi;
    el.classList.remove('empty');
  }

  function setSelection(lat, lon) {
    lat = Math.max(-90, Math.min(90, lat));
    lon = normalizeLon(lon);
    selected = { lat: lat, lon: lon };
    if (!marker) {
      marker = L.marker([lat, lon], { draggable: true, icon: pinIcon, keyboard: false }).addTo(map);
      marker.on('dragend', function () {
        var p = marker.getLatLng();
        setSelection(p.lat, p.lng);
      });
    } else {
      marker.setLatLng([lat, lon]);
    }
    renderValue(latValue, Math.abs(lat).toFixed(6), lat >= 0 ? 'N（北纬）' : 'S（南纬）');
    renderValue(lonValue, Math.abs(lon).toFixed(6), lon >= 0 ? 'E（东经）' : 'W（西经）');
    confirmBtn.disabled = false;
    msg.className = '';
    msg.textContent = '已选位置，点击“确定并回填坐标”完成选择，或继续点击地图调整。';
  }

  map.on('click', function (e) {
    setSelection(e.latlng.lat, e.latlng.lng);
  });

  if (INITIAL) {
    setSelection(INITIAL.lat, INITIAL.lon);
    msg.textContent = '已定位到当前输入坐标，可点击地图重新选择。';
  } else {
    msg.textContent = '请在地图上点击选择位置。';
  }

  function closeWindow() {
    try {
      if (window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.limegps) {
        window.webkit.messageHandlers.limegps.postMessage({ action: 'close' });
        return;
      }
    } catch (err) { /* ignore */ }
    window.close();
  }

  window.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') { closeWindow(); }
  });

  confirmBtn.addEventListener('click', function () {
    if (!selected) { return; }
    confirmBtn.disabled = true;
    msg.className = '';
    msg.textContent = '正在回填坐标…';
    var url = '/api/pick?token=' + encodeURIComponent(TOKEN) +
      '&lat=' + selected.lat.toFixed(7) + '&lon=' + selected.lon.toFixed(7);
    fetch(url, { cache: 'no-store' }).then(function (res) {
      if (!res.ok) { throw new Error('HTTP ' + res.status); }
      return res.json();
    }).then(function () {
      msg.className = 'ok';
      msg.textContent = '坐标已回填到 LimeGPS 控制台，正在关闭窗口…';
      setTimeout(function () {
        closeWindow();
        setTimeout(function () {
          msg.textContent = '坐标已回填。如窗口未自动关闭，请手动关闭本窗口。';
        }, 700);
      }, 250);
    }).catch(function (err) {
      confirmBtn.disabled = false;
      msg.className = 'err';
      msg.textContent = '回填失败：' + err.message + '（请确认 LimeGPS 控制台仍在运行）';
    });
  });
})();
</script>
</body>
</html>
"""


def build_map_html(token: str, initial: tuple[float, float] | None) -> str:
    initial_obj = None
    if initial is not None:
        initial_obj = {"lat": initial[0], "lon": initial[1]}
    return MAP_PAGE_TEMPLATE.replace(
        "__TOKEN_JSON__", json.dumps(token)
    ).replace("__INITIAL_JSON__", json.dumps(initial_obj))


def make_map_handler(
    token: str,
    pick_queue: "queue.Queue[tuple[float, float]]",
    asset_dir: Path,
) -> type[BaseHTTPRequestHandler]:
    """创建仅服务本地地图页面与坐标回填接口的请求处理器。"""

    class MapRequestHandler(BaseHTTPRequestHandler):
        server_version = "LimeGPSMap/1.0"

        def log_message(self, fmt: str, *args: object) -> None:  # noqa: A003
            return

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_text(self, status: int, text: str) -> None:
            self._send(status, text.encode("utf-8"), "text/plain; charset=utf-8")

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            params = parse_qs(parsed.query)

            if path == "/":
                if params.get("token", [""])[0] != token:
                    self._send_text(403, "Forbidden")
                    return
                initial: tuple[float, float] | None = None
                lat_raw = params.get("lat", [None])[0]
                lon_raw = params.get("lon", [None])[0]
                if lat_raw is not None and lon_raw is not None:
                    try:
                        lat = float(lat_raw)
                        lon = float(lon_raw)
                    except ValueError:
                        pass
                    else:
                        if (
                            math.isfinite(lat)
                            and math.isfinite(lon)
                            and -90.0 <= lat <= 90.0
                            and -180.0 <= lon <= 180.0
                        ):
                            initial = (lat, lon)
                html = build_map_html(token, initial)
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
                return

            if path == "/api/pick":
                if params.get("token", [""])[0] != token:
                    self._send_text(403, "Forbidden")
                    return
                try:
                    lat = float(params.get("lat", [""])[0])
                    lon = float(params.get("lon", [""])[0])
                except ValueError:
                    self._send(400, b'{"ok":false}', "application/json; charset=utf-8")
                    return
                if not (
                    math.isfinite(lat)
                    and math.isfinite(lon)
                    and -90.0 <= lat <= 90.0
                    and -180.0 <= lon <= 180.0
                ):
                    self._send(400, b'{"ok":false}', "application/json; charset=utf-8")
                    return
                pick_queue.put((lat, lon))
                self._send(200, b'{"ok":true}', "application/json; charset=utf-8")
                return

            if path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
                return

            if path.startswith("/assets/"):
                rel = path[len("/assets/"):]
                try:
                    target = (asset_dir / rel).resolve()
                    target.relative_to(asset_dir.resolve())
                except (OSError, ValueError):
                    self._send_text(403, "Forbidden")
                    return
                if not target.is_file():
                    self._send_text(404, "Not Found")
                    return
                ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                try:
                    body = target.read_bytes()
                except OSError:
                    self._send_text(500, "Internal Server Error")
                    return
                self._send(200, body, ctype)
                return

            self._send_text(404, "Not Found")

    return MapRequestHandler


class LimeGpsApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        height = min(880, self.winfo_screenheight() - 100)
        width = 860
        x = max(0, (self.winfo_screenwidth() - width) // 2)
        y = max(30, (self.winfo_screenheight() - height) // 2 - 20)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.minsize(760, 560)

        self.proc: subprocess.Popen[bytes] | None = None
        self.master_fd: int | None = None
        self.log_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._closing = False
        self._stop_requested = False
        atexit.register(self._cleanup_child)

        self.map_server: ThreadingHTTPServer | None = None
        self.map_token = secrets.token_urlsafe(18)
        self.map_pick_queue: queue.Queue[tuple[float, float]] = queue.Queue()
        self._map_procs: list[subprocess.Popen[bytes]] = []

        cfg = self._load_config()
        self.prog_var = tk.StringVar(value=cfg["prog"])
        self.eph_var = tk.StringVar(value=cfg["eph"])
        self.lat_var = tk.StringVar(value=cfg["lat"])
        self.lat_hemi = tk.StringVar(value=cfg["lat_hemi"])
        self.lon_var = tk.StringVar(value=cfg["lon"])
        self.lon_hemi = tk.StringVar(value=cfg["lon_hemi"])
        self.hgt_var = tk.StringVar(value=cfg["hgt"])
        self.gain_var = tk.StringVar(value=cfg["gain"])
        self.duration_var = tk.StringVar(value=cfg["duration"])
        time_mode = cfg.get("time_mode", "T")
        self.time_mode = tk.StringVar(value=time_mode if time_mode in TIME_MODES else "T")
        self.time_var = tk.StringVar(value=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        self.status_var = tk.StringVar(value="就绪")
        if system_is_dark():
            self._color_ok, self._color_neutral, self._color_warn = "", "#9ca3af", "#f87171"
        else:
            self._color_ok, self._color_neutral, self._color_warn = "", "#4b5563", "#b91c1c"

        self._build_ui()
        self._bind_traces()
        self._refresh_preview()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(80, self._poll_log)
        self.after(120, self._poll_map_pick)

    # ------------------------------------------------------------------ 配置
    def _load_config(self) -> dict[str, str]:
        cfg = dict(DEFAULTS)
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in DEFAULTS:
                    if isinstance(data.get(key), str):
                        cfg[key] = data[key]
        except (OSError, ValueError):
            pass
        return cfg

    def _save_config(self) -> None:
        data = {
            "prog": self.prog_var.get().strip(),
            "eph": self.eph_var.get().strip(),
            "lat": self.lat_var.get().strip(),
            "lat_hemi": self.lat_hemi.get(),
            "lon": self.lon_var.get().strip(),
            "lon_hemi": self.lon_hemi.get(),
            "hgt": self.hgt_var.get().strip(),
            "gain": self.gain_var.get().strip(),
            "duration": self.duration_var.get().strip(),
            "time_mode": self.time_mode.get(),
        }
        try:
            CONFIG_PATH.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            pass

    # ------------------------------------------------------------------ 界面
    def _build_ui(self) -> None:
        main = ttk.Frame(self, padding=(16, 10, 16, 10))
        main.pack(fill="both", expand=True)

        # 标题
        header = ttk.Frame(main)
        header.pack(fill="x", pady=(0, 4))
        ttk.Label(
            header, text="LimeGPS 信号模拟控制台", font=("Helvetica", 16, "bold")
        ).pack(anchor="w")
        ttk.Label(
            header,
            text="选择程序与星历文件，填写静态坐标与起始时间后启动实时 GPS 信号模拟。",
            font=("Helvetica", 11),
        ).pack(anchor="w", pady=(1, 0))

        self._build_program_section(main)
        self._build_ephemeris_section(main)
        self._build_location_section(main)
        self._build_options_section(main)
        self._build_preview_section(main)
        self._build_actions(main)
        self._build_log_section(main)

    def _section(self, parent: tk.Misc, title: str) -> ttk.LabelFrame:
        frame = ttk.LabelFrame(parent, text=title, padding=(12, 3, 12, 5))
        frame.pack(fill="x", pady=(0, 4))
        return frame

    def _build_program_section(self, parent: tk.Misc) -> None:
        sec = self._section(parent, " 1 · LimeGPS 程序 ")
        sec.columnconfigure(1, weight=1)

        ttk.Label(sec, text="可执行文件").grid(row=0, column=0, sticky="w", padx=(0, 10))
        ttk.Entry(sec, textvariable=self.prog_var).grid(row=0, column=1, sticky="ew")
        ttk.Button(sec, text="浏览…", width=8, command=self._browse_program).grid(
            row=0, column=2, padx=(8, 0)
        )

        self.prog_hint = ttk.Label(sec, text="", font=("Helvetica", 11))
        self.prog_hint.grid(row=1, column=1, columnspan=2, sticky="w", pady=(3, 0))

    def _build_ephemeris_section(self, parent: tk.Misc) -> None:
        sec = self._section(parent, " 2 · 星历文件（RINEX NAV） ")
        sec.columnconfigure(1, weight=1)

        ttk.Label(sec, text="星历文件").grid(row=0, column=0, sticky="w", padx=(0, 10))
        ttk.Entry(sec, textvariable=self.eph_var).grid(row=0, column=1, sticky="ew")
        ttk.Button(sec, text="浏览…", width=8, command=self._browse_ephemeris).grid(
            row=0, column=2, padx=(8, 0)
        )

        ttk.Label(
            sec,
            text="支持 RINEX 导航文件（如 brdc3650.26n）；.gz 压缩包需先解压。",
            font=("Helvetica", 11),
        ).grid(row=1, column=1, columnspan=2, sticky="w", pady=(3, 0))

        dl = ttk.Frame(sec)
        dl.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        dl.columnconfigure(1, weight=1)
        ttk.Label(dl, text="下载指引").grid(row=0, column=0, sticky="w", padx=(0, 10))
        url_entry = ttk.Entry(dl, font=("Menlo", 10))
        url_entry.insert(0, DOWNLOAD_URL)
        url_entry.configure(state="readonly")
        url_entry.grid(row=0, column=1, sticky="ew")
        ttk.Button(dl, text="打开下载页面", command=self._open_download_page).grid(
            row=0, column=2, padx=(8, 0)
        )

        ttk.Label(
            sec,
            text=(
                "NASA CDDIS 需注册 Earthdata 账号登录后下载。命名规则：brdc + 三位年积日 + 0 + . + 两位年份 + n，"
                "例如 2026 年第 365 天为 brdc3650.26n。"
            ),
            font=("Helvetica", 11),
            wraplength=740,
            justify="left",
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))

    def _build_location_section(self, parent: tk.Misc) -> None:
        sec = self._section(parent, " 3 · 静态坐标（-l 纬度,经度,海拔） ")
        sec.columnconfigure(1, weight=1)

        ttk.Label(sec, text="纬度（度）").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=1)
        ttk.Entry(sec, textvariable=self.lat_var, width=18).grid(row=0, column=1, sticky="ew", pady=1)
        lat_dir = ttk.Frame(sec)
        lat_dir.grid(row=0, column=2, sticky="w", padx=(14, 0))
        ttk.Radiobutton(lat_dir, text="北纬 N", variable=self.lat_hemi, value="N").pack(side="left")
        ttk.Radiobutton(lat_dir, text="南纬 S", variable=self.lat_hemi, value="S").pack(
            side="left", padx=(14, 0)
        )

        ttk.Label(sec, text="经度（度）").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=1)
        ttk.Entry(sec, textvariable=self.lon_var, width=18).grid(row=1, column=1, sticky="ew", pady=1)
        lon_dir = ttk.Frame(sec)
        lon_dir.grid(row=1, column=2, sticky="w", padx=(14, 0))
        ttk.Radiobutton(lon_dir, text="东经 E", variable=self.lon_hemi, value="E").pack(side="left")
        ttk.Radiobutton(lon_dir, text="西经 W", variable=self.lon_hemi, value="W").pack(
            side="left", padx=(14, 0)
        )

        ttk.Label(sec, text="海拔（米）").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=1)
        ttk.Entry(sec, textvariable=self.hgt_var, width=18).grid(row=2, column=1, sticky="ew", pady=1)
        ttk.Button(sec, text="地图选点…", width=11, command=self._open_map).grid(
            row=2, column=2, sticky="w", padx=(14, 0), pady=2
        )

        self.coord_hint = ttk.Label(sec, text="", font=("Helvetica", 11))
        self.coord_hint.grid(row=3, column=0, columnspan=3, sticky="w", pady=(3, 0))

    def _build_options_section(self, parent: tk.Misc) -> None:
        sec = self._section(parent, " 4 · 起始时间与可选参数 ")
        sec.columnconfigure(4, weight=1)

        # 第 0 行：本地时间输入 + 读取按钮 + 系统时区
        ttk.Label(sec, text="本地时间").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=1)
        ttk.Entry(sec, textvariable=self.time_var, width=21, font=("Menlo", 12)).grid(
            row=0, column=1, sticky="w", pady=2
        )
        ttk.Button(sec, text="读取本地时间", width=13, command=self._read_local_time).grid(
            row=0, column=2, sticky="w", padx=(8, 0), pady=2
        )
        self.tz_label = ttk.Label(sec, text="", font=("Helvetica", 11))
        self.tz_label.grid(row=0, column=3, columnspan=2, sticky="w", padx=(12, 0), pady=1)

        # 第 1 行：时间参数模式
        modes = ttk.Frame(sec)
        modes.grid(row=1, column=0, columnspan=5, sticky="w", pady=(5, 0))
        ttk.Radiobutton(
            modes,
            text="改写星历对齐 -T（默认，任意时间）",
            variable=self.time_mode,
            value="T",
            command=self._refresh_preview,
        ).pack(side="left")
        ttk.Radiobutton(
            modes,
            text="严格星历时间 -t",
            variable=self.time_mode,
            value="t",
            command=self._refresh_preview,
        ).pack(side="left", padx=(18, 0))
        ttk.Radiobutton(
            modes,
            text="不指定（星历最早时刻）",
            variable=self.time_mode,
            value="off",
            command=self._refresh_preview,
        ).pack(side="left", padx=(18, 0))

        # 第 2 行：换算链与可用性说明
        self.time_hint = ttk.Label(
            sec, text="", font=("Helvetica", 11), wraplength=740, justify="left"
        )
        self.time_hint.grid(row=2, column=0, columnspan=5, sticky="w", pady=(4, 0))

        # 第 3 行：增益 / 时长
        ttk.Label(sec, text="射频增益 -a").grid(row=3, column=0, sticky="w", padx=(0, 8), pady=(6, 0))
        ttk.Entry(sec, textvariable=self.gain_var, width=7).grid(
            row=3, column=1, sticky="w", pady=(6, 0)
        )
        ttk.Label(sec, text="时长 -d（秒）").grid(row=3, column=2, sticky="w", padx=(22, 8), pady=(6, 0))
        ttk.Entry(sec, textvariable=self.duration_var, width=7).grid(
            row=3, column=3, sticky="w", pady=(6, 0)
        )
        ttk.Label(
            sec,
            text=f"增益 0.0–1.0；时长留空用默认，最长 {MAX_DURATION_SEC} 秒",
            font=("Helvetica", 11),
        ).grid(row=3, column=4, sticky="w", padx=(12, 0), pady=(6, 0))

    def _build_preview_section(self, parent: tk.Misc) -> None:
        sec = self._section(parent, " 命令预览 ")
        self.preview_text = tk.Text(
            sec,
            height=2,
            wrap="word",
            font=("Menlo", 11),
            relief="flat",
            borderwidth=0,
            padx=10,
            pady=8,
            background="#f2f3f5",
            foreground="#1f2328",
            highlightthickness=0,
        )
        self.preview_text.pack(fill="x")
        self.preview_text.configure(state="disabled")

    def _build_actions(self, parent: tk.Misc) -> None:
        bar = ttk.Frame(parent)
        bar.pack(fill="x", pady=(0, 4))

        self.start_btn = ttk.Button(bar, text="启动 LimeGPS", command=self._start)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(bar, text="停止", command=self._stop, state="disabled")
        self.stop_btn.pack(side="left", padx=(8, 0))
        ttk.Button(bar, text="清空日志", width=9, command=self._clear_log).pack(
            side="left", padx=(16, 0)
        )

        self.status_label = ttk.Label(bar, textvariable=self.status_var, font=("Helvetica", 12))
        self.status_label.pack(side="right")

    def _build_log_section(self, parent: tk.Misc) -> None:
        sec = ttk.LabelFrame(parent, text=" 运行日志 ", padding=(12, 3, 12, 6))
        sec.pack(fill="both", expand=True)

        body = ttk.Frame(sec)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        self.log_text = tk.Text(
            body,
            height=3,
            wrap="word",
            font=("Menlo", 11),
            relief="flat",
            borderwidth=0,
            padx=10,
            pady=8,
            background="#f2f3f5",
            foreground="#1f2328",
            highlightthickness=0,
            state="disabled",
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.log_text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.tag_configure("err", foreground="#c0392b")
        self.log_text.tag_configure("sys", foreground="#7d8590")

    # ------------------------------------------------------------------ 交互
    def _bind_traces(self) -> None:
        watched = (
            self.prog_var,
            self.eph_var,
            self.lat_var,
            self.lat_hemi,
            self.lon_var,
            self.lon_hemi,
            self.hgt_var,
            self.gain_var,
            self.duration_var,
            self.time_var,
        )
        for var in watched:
            var.trace_add("write", lambda *_: self._refresh_preview())

    def _browse_program(self) -> None:
        current = self.prog_var.get().strip()
        initial = str(Path(current).parent) if current else str(Path.home())
        path = filedialog.askopenfilename(
            parent=self,
            title="选择 LimeGPS 可执行文件",
            initialdir=initial if Path(initial).is_dir() else str(Path.home()),
            filetypes=[("所有文件", "*")],
        )
        if not path:
            return
        self.prog_var.set(path)
        if Path(path).name != PROGRAM_NAME:
            messagebox.showwarning(
                "文件名不符合要求",
                f"所选文件名为“{Path(path).name}”，程序名称必须为 {PROGRAM_NAME}。",
                parent=self,
            )

    def _browse_ephemeris(self) -> None:
        current = self.eph_var.get().strip()
        if current:
            initial = str(Path(current).parent)
        else:
            prog = self.prog_var.get().strip()
            initial = str(Path(prog).parent) if prog else str(Path.home())
        path = filedialog.askopenfilename(
            parent=self,
            title="选择 RINEX 星历文件",
            initialdir=initial if Path(initial).is_dir() else str(Path.home()),
            filetypes=[
                ("RINEX 导航文件", ("*.n", "*.??n", "*.rnx", "*.nav")),
                ("所有文件", "*"),
            ],
        )
        if path:
            self.eph_var.set(path)

    def _open_download_page(self) -> None:
        webbrowser.open(DOWNLOAD_URL)

    def _update_prog_hint(self) -> None:
        raw = self.prog_var.get().strip()
        if not raw:
            self.prog_hint.configure(text="请选择名为 LimeGPS 的可执行文件。")
            return
        path = Path(os.path.abspath(os.path.expanduser(raw)))
        if not path.exists():
            self.prog_hint.configure(text="✗ 未找到该路径。")
        elif path.name != PROGRAM_NAME:
            self.prog_hint.configure(text=f"✗ 程序名称必须为 {PROGRAM_NAME}。")
        elif not path.is_file():
            self.prog_hint.configure(text="✗ 该路径不是文件。")
        elif not os.access(path, os.X_OK):
            self.prog_hint.configure(text="✗ 该文件没有可执行权限。")
        else:
            self.prog_hint.configure(text="✓ 已找到 LimeGPS 可执行文件。")

    def _update_coord_hint(self) -> None:
        try:
            lat = _parse_float(self.lat_var.get(), "纬度")
            lon = _parse_float(self.lon_var.get(), "经度")
            hgt = _parse_float(self.hgt_var.get(), "海拔")
            if not (0 <= lat <= 90 and 0 <= lon <= 180):
                raise InputError("")
            signed_lat = lat if self.lat_hemi.get() == "N" or lat == 0 else -lat
            signed_lon = lon if self.lon_hemi.get() == "E" or lon == 0 else -lon
            self.coord_hint.configure(
                text=(
                    f"解析结果：纬度 {format_number(signed_lat)}°，经度 {format_number(signed_lon)}°，"
                    f"海拔 {format_number(hgt, 3)} 米  →  -l {format_number(signed_lat)},"
                    f"{format_number(signed_lon)},{format_number(hgt, 3)}"
                )
            )
        except InputError:
            self.coord_hint.configure(
                text="输入十进制度数：纬度 0–90，经度 0–180；方向由北纬/南纬、东经/西经决定。"
            )

    def _set_preview(self, text: str) -> None:
        self.preview_text.configure(state="normal")
        self.preview_text.delete("1.0", "end")
        self.preview_text.insert("1.0", text)
        self.preview_text.configure(state="disabled")

    def _evaluate_time(self) -> dict:
        """解析时间设置并换算为 GPS 时间，返回换算上下文；输入不合法时抛出 InputError。"""
        _tz, zone_name = local_zone()
        mode = self.time_mode.get()
        nav_path = self.eph_var.get().strip()
        meta = read_nav_meta(nav_path) if nav_path else None
        leap = meta.leap_seconds if meta is not None else DEFAULT_LEAP_SECONDS
        if mode == "off":
            return {
                "mode": mode,
                "meta": meta,
                "leap": leap,
                "ok": True,
                "detail": "",
                "short": "",
            }
        tz, zone_name = local_zone()
        local_dt = parse_local_time(self.time_var.get())
        utc_dt, gps_dt = local_to_gps(local_dt, tz, leap)
        ok, detail = check_gps_time(meta, gps_dt, "-" + mode)
        return {
            "mode": mode,
            "meta": meta,
            "leap": leap,
            "local": local_dt,
            "utc": utc_dt,
            "gps": gps_dt,
            "offset": zone_offset_label(local_dt, tz),
            "zone": zone_name,
            "ok": ok,
            "detail": detail,
            "short": detail.lstrip("⚠ ").strip() if not ok else "",
        }

    def _update_time_hints(self) -> None:
        tz, zone_name = local_zone()
        now = datetime.now()
        self.tz_label.configure(
            text=f"系统时区 {zone_offset_label(now, tz)} · {zone_name}"
        )
        try:
            info = self._evaluate_time()
        except InputError as exc:
            self.time_hint.configure(text=f"⚠ {exc}", foreground=self._color_warn)
            return
        if info["mode"] == "off":
            meta = info["meta"]
            extra = ""
            if meta is not None and meta.tocs:
                extra = f"，覆盖 {_format_toc_range(meta.tocs[0], meta.tocs[-1])}"
            self.time_hint.configure(
                text=f"未启用自定义时间：不传递 -t / -T，LimeGPS 从星历最早 TOC 开始仿真{extra}。",
                foreground=self._color_neutral,
            )
            return
        gps_dt = info["gps"]
        flag = "-" + info["mode"]
        conv = (
            f"换算：本地 {info['local']:%Y-%m-%d %H:%M:%S}（{info['offset']}）"
            f" → UTC {info['utc']:%Y-%m-%d %H:%M:%S}"
            f" → GPS {gps_dt:%Y-%m-%d %H:%M:%S}（+{info['leap']} 秒闰秒）"
            f" → {flag} {gps_dt:%Y/%m/%d,%H:%M:%S}"
        )
        detail = info["detail"]
        self.time_hint.configure(
            text=f"{conv}\n{detail}" if detail else conv,
            foreground=self._color_ok if info["ok"] else self._color_warn,
        )

    def _resolve_time_args(self) -> list[str]:
        """返回追加到 LimeGPS 命令的起始时间参数；未启用或非法时返回空列表/抛 InputError。"""
        mode = self.time_mode.get()
        if mode == "off":
            return []
        info = self._evaluate_time()
        if not info["ok"]:
            raise InputError(info["short"] or "起始时间不可用。")
        return ["-" + mode, info["gps"].strftime("%Y/%m/%d,%H:%M:%S")]

    def _read_local_time(self) -> None:
        now = datetime.now()
        tz, zone_name = local_zone()
        self.time_var.set(now.strftime("%Y-%m-%d %H:%M:%S"))
        self._refresh_preview()
        self.status_var.set(
            f"已读取本地时间 {now:%H:%M:%S}（{zone_offset_label(now, tz)} · {zone_name}）"
        )

    def _refresh_preview(self) -> None:
        self._update_prog_hint()
        self._update_coord_hint()
        self._update_time_hints()
        try:
            time_args = self._resolve_time_args()
            _argv, display = build_command(
                self.prog_var.get(),
                self.eph_var.get(),
                self.lat_var.get(),
                self.lat_hemi.get(),
                self.lon_var.get(),
                self.lon_hemi.get(),
                self.hgt_var.get(),
                self.gain_var.get(),
                self.duration_var.get(),
                time_args,
            )
        except InputError as exc:
            self._set_preview(f"⚠ 未就绪：{exc}")
        else:
            self._set_preview(display)

    # ------------------------------------------------------------------ 地图选点
    def _current_map_center(self) -> tuple[float, float] | None:
        """读取当前输入坐标作为地图初始中心；输入无效时返回 None。"""
        try:
            lat = _parse_float(self.lat_var.get(), "纬度")
            lon = _parse_float(self.lon_var.get(), "经度")
        except InputError:
            return None
        if not (0.0 <= lat <= 90.0 and 0.0 <= lon <= 180.0):
            return None
        signed_lat = lat if self.lat_hemi.get() == "N" or lat == 0 else -lat
        signed_lon = lon if self.lon_hemi.get() == "E" or lon == 0 else -lon
        return signed_lat, signed_lon

    def _ensure_map_server(self) -> None:
        if self.map_server is not None:
            return
        missing = [
            str(path)
            for path in (MAP_ASSET_DIR / "leaflet.js", MAP_ASSET_DIR / "leaflet.css")
            if not path.is_file()
        ]
        if missing:
            raise RuntimeError("缺少地图资源文件：\n" + "\n".join(missing))
        handler = make_map_handler(self.map_token, self.map_pick_queue, MAP_ASSET_DIR)
        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        except OSError as exc:
            raise RuntimeError(f"无法启动本地地图服务：{exc}") from exc
        server.daemon_threads = True
        self.map_server = server
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True
        ).start()

    @staticmethod
    def _find_chromium_browser() -> str | None:
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Vivaldi.app/Contents/MacOS/Vivaldi",
        ]
        for path in candidates:
            if Path(path).is_file() and os.access(path, os.X_OK):
                return path
        return None

    def _launch_map_window(self, url: str) -> None:
        # 优先使用原生 WebKit 窗口（独立应用窗口，无浏览器地址栏/标签页）
        if sys.platform == "darwin" and MAP_APP_BIN.is_file() and os.access(MAP_APP_BIN, os.X_OK):
            proc = subprocess.Popen(
                [str(MAP_APP_BIN), url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._map_procs.append(proc)
            return
        # 次选 Chromium 系浏览器的应用模式（无地址栏窗口）
        chrome = self._find_chromium_browser()
        if chrome is not None:
            profile_dir = tempfile.mkdtemp(prefix="limegps-map-")
            width, height = 560, 780
            x = self.winfo_rootx() + max(0, (self.winfo_width() - width) // 2)
            y = self.winfo_rooty() + max(0, (self.winfo_height() - height) // 2)
            proc = subprocess.Popen(
                [
                    chrome,
                    f"--app={url}",
                    f"--window-size={width},{height}",
                    f"--window-position={x},{y}",
                    f"--user-data-dir={profile_dir}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-features=Translate",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._map_procs.append(proc)
            return
        # 最后兜底：系统默认浏览器标签页
        if not webbrowser.open_new_tab(url):
            raise OSError("未找到可用的地图窗口宿主或系统浏览器。")

    def _open_map(self) -> None:
        try:
            self._ensure_map_server()
        except RuntimeError as exc:
            messagebox.showerror("无法打开地图", str(exc), parent=self)
            return
        port = self.map_server.server_address[1]
        url = f"http://127.0.0.1:{port}/?token={self.map_token}"
        center = self._current_map_center()
        if center is not None:
            url += f"&lat={format_number(center[0], 7)}&lon={format_number(center[1], 7)}"
        try:
            self._launch_map_window(url)
        except (OSError, RuntimeError) as exc:
            messagebox.showerror(
                "无法打开地图窗口", f"无法启动地图窗口：\n{exc}", parent=self
            )
            return
        self.status_var.set("已打开地图窗口，请在地图上选择位置")

    def _poll_map_pick(self) -> None:
        if self._closing:
            return
        try:
            while True:
                lat, lon = self.map_pick_queue.get_nowait()
                self._apply_map_pick(lat, lon)
        except queue.Empty:
            pass
        self._map_procs = [proc for proc in self._map_procs if proc.poll() is None]
        self.after(120, self._poll_map_pick)

    def _apply_map_pick(self, lat: float, lon: float) -> None:
        lat_value = format_number(round(abs(lat), 6), 6)
        lon_value = format_number(round(abs(lon), 6), 6)
        self.lat_hemi.set("N" if lat >= 0 else "S")
        self.lat_var.set(lat_value)
        self.lon_hemi.set("E" if lon >= 0 else "W")
        self.lon_var.set(lon_value)
        self.status_var.set(
            f"已从地图回填坐标：{format_number(lat, 6)}, {format_number(lon, 6)}"
        )
        self.deiconify()
        self.lift()
        self.focus_force()

    def _shutdown_map(self) -> None:
        for proc in list(self._map_procs):
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except OSError:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
        self._map_procs.clear()
        server = self.map_server
        self.map_server = None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except OSError:
                pass

    # ------------------------------------------------------------------ 日志
    def _append_log(self, text: str, tag: str | None = None) -> None:
        if self._closing:
            return
        self.log_text.configure(state="normal")
        if self.log_text.index("end-1c") != "1.0":
            self.log_text.insert("end", "\n")
        self.log_text.insert("end", text, (tag,) if tag else ())
        self.log_text.configure(state="disabled")
        self.log_text.see("end")

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    # ------------------------------------------------------------------ 进程
    def _start(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        try:
            time_args = self._resolve_time_args()
            argv, display = build_command(
                self.prog_var.get(),
                self.eph_var.get(),
                self.lat_var.get(),
                self.lat_hemi.get(),
                self.lon_var.get(),
                self.lon_hemi.get(),
                self.hgt_var.get(),
                self.gain_var.get(),
                self.duration_var.get(),
                time_args,
            )
        except InputError as exc:
            self.status_var.set("参数有误，未启动")
            messagebox.showerror("无法启动", str(exc), parent=self)
            return

        self._save_config()
        self._stop_requested = False
        self._append_log(f"$ {display}", "sys")
        self._append_log("正在启动 LimeGPS…", "sys")

        try:
            proc, master_fd = self._spawn_with_pty(argv, Path(argv[0]).parent)
        except OSError as exc:
            self.status_var.set("启动失败")
            self._append_log(f"启动失败：{exc}", "err")
            messagebox.showerror("启动失败", f"无法启动 LimeGPS：\n{exc}", parent=self)
            return

        self.proc = proc
        self.master_fd = master_fd
        self._set_running(True)
        self.status_var.set(f"运行中（PID {proc.pid}）")

        threading.Thread(
            target=self._reader_loop, args=(master_fd, proc), daemon=True
        ).start()

    def _spawn_with_pty(
        self, argv: list[str], cwd: Path
    ) -> tuple[subprocess.Popen[bytes], int]:
        """通过伪终端启动子进程，使 C 程序按行缓冲实时输出日志。"""
        master_fd, slave_fd = pty.openpty()
        try:
            import fcntl
            import struct
            import termios

            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        except OSError:
            pass
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd),
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
                close_fds=True,
            )
        except OSError:
            os.close(master_fd)
            os.close(slave_fd)
            raise
        os.close(slave_fd)
        return proc, master_fd

    def _reader_loop(self, master_fd: int, proc: subprocess.Popen[bytes]) -> None:
        buffer = ""
        try:
            while True:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                buffer += data.decode("utf-8", errors="replace")
                lines = buffer.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                buffer = lines.pop()
                for line in lines:
                    self.log_queue.put(("line", line))
            if buffer.strip():
                self.log_queue.put(("line", buffer.rstrip("\r\n")))
        finally:
            try:
                os.close(master_fd)
            except OSError:
                pass
            code = proc.wait()
            self.log_queue.put(("done", code))

    def _poll_log(self) -> None:
        if self._closing:
            return
        try:
            while True:
                kind, payload = self.log_queue.get_nowait()
                if kind == "line":
                    text = str(payload)
                    lowered = text.lower()
                    tag = "err" if ("error" in lowered or "fail" in lowered) else None
                    self._append_log(text, tag)
                elif kind == "done":
                    self._handle_done(int(payload))
        except queue.Empty:
            pass
        self.after(80, self._poll_log)

    def _handle_done(self, code: int) -> None:
        self.proc = None
        self.master_fd = None
        self._set_running(False)
        stopped_by_user = self._stop_requested
        self._stop_requested = False
        if code == 0:
            self.status_var.set("运行结束（退出码 0）")
            self._append_log("进程正常结束。", "sys")
        elif stopped_by_user:
            self.status_var.set("已停止")
            self._append_log("LimeGPS 已停止。", "sys")
        else:
            self.status_var.set(f"进程已退出（退出码 {code}）")
            self._append_log(f"进程已退出，退出码 {code}。", "err")

    def _kill_process(self, proc: subprocess.Popen[bytes], hard: bool = False) -> None:
        if proc.poll() is not None:
            return
        sig = signal.SIGKILL if hard else signal.SIGTERM
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.send_signal(sig)
            except OSError:
                pass

    def _stop(self) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        self._stop_requested = True
        self.status_var.set("正在停止…")
        self._append_log("正在向 LimeGPS 发送终止信号…", "sys")
        self._kill_process(proc)

        def force_kill() -> None:
            if self.proc is proc and proc.poll() is None:
                self._append_log("进程未响应，强制结束。", "err")
                self._kill_process(proc, hard=True)

        self.after(3000, force_kill)

    def _set_running(self, running: bool) -> None:
        self.start_btn.configure(state="disabled" if running else "normal")
        self.stop_btn.configure(state="normal" if running else "disabled")

    # ------------------------------------------------------------------ 退出
    def _on_close(self) -> None:
        proc = self.proc
        if proc is not None and proc.poll() is None:
            if not messagebox.askyesno(
                "退出确认", "LimeGPS 正在运行，确定要停止并退出吗？", parent=self
            ):
                return
            self._closing = True
            self._kill_process(proc)
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                self._kill_process(proc, hard=True)
        else:
            self._closing = True
        self._save_config()
        self._shutdown_map()
        self.destroy()

    def _cleanup_child(self) -> None:
        """解释器退出时兜底清理仍在运行的子进程。"""
        proc = getattr(self, "proc", None)
        if proc is not None and proc.poll() is None:
            self._closing = True
            self._kill_process(proc, hard=True)
        try:
            self._shutdown_map()
        except Exception:
            pass

    def report_callback_exception(self, exc, val, tb) -> None:  # type: ignore[override]
        try:
            self._append_log(f"界面异常：{val}", "err")
        except tk.TclError:
            pass


def main() -> None:
    app = LimeGpsApp()
    app.mainloop()


if __name__ == "__main__":
    main()
