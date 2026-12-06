#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gpu_indicator.py — индикатор GPU NVIDIA в панели GNOME Shell (Ubuntu 24.04).

Функции:
  * компактный индикатор в панели: «60°  VRAM 45G  RAM 12G  GPU 48%  12W»
    (температура ядра, занятое VRAM, занятая RAM, загрузка ядра,
     потребление); иконка панели — SVG-кольцо с % утилизации,
    заголовки dashboard-секций — собственные SVG-иконки;
  * тёмное всплывающее окно (dashboard) со всеми метриками GPU;
  * обновление каждые 2 секунды через GLib.timeout_add (без ресозда UI);
  * устойчивость к ошибкам: недоступные параметры просто скрываются,
    а сам процесс никогда не падает;
  * режимы CLI:
      gpu_indicator.py            — запустить индикатор,
      gpu_indicator.py --test     — печать статистики в терминал и выход,
      gpu_indicator.py --install  — создать .desktop для автозагрузки,
      gpu_indicator.py --help     — помощь.

Зависимости (Ubuntu 24.04):
  sudo apt install python3-gi gir1.2-ayatana-appindicator3-0.1
  pip3 install --user pynvml
"""

import math
import json
import os
import re
import signal
import sys
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# Gtk-3 / Gdk / GLib (у нас точно GTK3, не 4!)
# ---------------------------------------------------------------------------
import warnings
# pynvml (nvidia-ml-py) и Gtk3 выдают Future/DeprecationWarning — подавляем их
# до импорта библиотек, чтобы лог автозапуска был чистым.
warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")

from gi.repository import Gtk, Gdk, GLib, GdkPixbuf  # noqa: E402

# На Ubuntu 24.04 в gir установлен namespace AyatanaAppIndicator3,
# но оставим fallback на классический AppIndicator3 (сигнатуры различаются!).
_IS_AYATANA = False
try:
    import gi as _gi  # noqa: E402
    _gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import AyatanaAppIndicator3 as AppIndicator  # noqa: E402
    _IS_AYATANA = True
except Exception:
    import gi as _gi
    _gi.require_version("AppIndicator3", "0.1")
    from gi.repository import AppIndicator3 as AppIndicator  # noqa: E402


def _ain_create(ind_id, icon):
    """Создаёт AppIndicator. AYATANA: new(id, icon, cat); classic: new(id, cat, icon)."""
    if _IS_AYATANA:
        return AppIndicator.Indicator.new(
            ind_id, icon, AppIndicator.IndicatorCategory.APPLICATION_STATUS
        )
    return AppIndicator.Indicator.new(
        ind_id, AppIndicator.CATEGORY_APPLICATION_STATUS, icon
    )


def _ain_set_active(ind):
    if _IS_AYATANA:
        ind.set_status(AppIndicator.IndicatorStatus.ACTIVE)
    else:
        ind.set_status(AppIndicator.STATUS_ACTIVE)


def _ain_set_label(ind, label):
    # Ayatana set_label(label, guide): guide — строка-подсказка для доступности.
    # Пустой label скрываем явльно (guide тоже пустой) — GNOME его не рендерит.
    # Непустой label показываем с непустым guide, иначе GNOME «теряет» надпись.
    if _IS_AYATANA:
        if label == "":
            ind.set_label("", "")
        else:
            ind.set_label(label, "gpu-indicator")
    else:
        ind.set_label(label)


def _ain_set_icon_full(ind, path, desc):
    ind.set_icon_full(path, desc)

# pynvml (nvidia-ml-py; старое имя pynvml совместимо)
try:
    import pynvml as nvml  # noqa: E402
except Exception as exc:  # pragma: no cover — только без zavisimosti
    sys.stderr.write(
        "Ошибка: не удалось импортировать pynvml. "
        "Установите:  pip3 install --user pynvml\n"
        f"Детали: {exc}\n"
    )
    raise SystemExit(2)


# ---------------------------------------------------------------------------
# Константы
# ---------------------------------------------------------------------------
UPDATE_MS   = 2000          # период опроса, мс
GPU_INDEX   = 0             # индекс GPU (0 = первый)
ICON_DIR    = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "gpu-indicator-icons"
ICON_SVG    = ICON_DIR / "icon.svg"

COLOR_GREEN  = "#00CC88"    # < 50 %
COLOR_YELLOW = "#FFAA00"    # 50 % – 80 %
COLOR_RED    = "#FF3355"    # > 80 %
COLOR_GRAY   = "#5A5C66"    # индикатор «офлайн»

CSS = b"""
window.gpu-root { background-color: rgba(20, 21, 27, 0.82); }
.gpu-bg         { background-color: rgba(20, 21, 27, 0.82); }
.gpu-bg scrolledwindow, .gpu-bg box { background-color: transparent; }
.gpu-title   { color: #ffffff; font-weight: 800; font-size: 15px;
               font-family: sans-serif; margin-bottom: 2px; }
.gpu-sub     { color: #9aa0b4; font-size: 11px; margin-bottom: 2px; }
.gpu-sechead { color: #cdd1e0; font-weight: 700; font-size: 12px;
               margin-top: 12px; margin-bottom: 2px; }
.gpu-k  { color: #8a90a6; font-family: monospace; }
.gpu-v  { color: #eceef6; font-family: monospace; font-weight: 600; }
.gpu-warn  { color: #ff3355; }
.gpu-warn2 { color: #ffaa00; }
.gpu-div   { background-color: #2c2e3a; min-height: 1px;
             margin-top: 12px; margin-bottom: 2px; }
.gpu-btn      { background-color: #2c3142; color: #e8eaf4;
                border: 1px solid #484e66; border-radius: 4px;
                padding: 4px 8px; font-weight: 600; font-family: monospace;
                min-height: 18px; min-width: 28px; }
.gpu-btn:hover    { background-color: #3a4158; }
.gpu-btn:active   { background-color: #4a5270; }
.gpu-btn-danger   { background-color: #3a2030; border-color: #7a3452; }
.gpu-btn-danger:hover   { background-color: #4a2b3e; }
.gpu-val        { color: #eceef6; font-family: monospace; font-weight: 600;
                  min-width: 84px; }
.gpu-status     { color: #7fd99a; font-family: monospace; font-size: 11px; }
.gpu-status.warn { color: #ffaa00; }
.scale            { min-height: 20px; }
.scale highlight { background-color: #3a6fb0; }
.scale slider    { background-color: #b6bdde; min-width: 14px; min-height: 14px;
                  border-radius: 50%; border: 1px solid #484c60; }
"""


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------
def _call(name, *args):
    """Безопасный вызов функции pynvml: ошибка / отсутствие → None."""
    fn = getattr(nvml, name, None)
    if fn is None:
        return None
    try:
        return fn(*args)
    except Exception:
        return None


def _field(h, field_id):
    """Скалярное значение поля NVML (GetFieldValues). None если недоступно."""
    val = _call("nvmlDeviceGetFieldValues", h, [field_id])
    try:
        item = val[0]
        if getattr(item, "nvmlReturn", 1) != 0:
            return None
        v = item.value
        for attr in ("uiVal", "usVal", "ulVal", "ullVal", "siVal", "sllVal"):
            n = getattr(v, attr, 0)
            if n:
                return int(n)
        d = getattr(v, "dVal", 0.0)
        if d and d < 1e6:
            return float(d)
    except Exception:
        return None
    return None


def _pstate_name(code):
    if code is None:
        return None
    for i in range(20):
        const = getattr(nvml, f"NVML_PSTATE_{i}", None)
        if const == code:
            return f"P{i}"
    return "P?"


def _compute_mode_name(code):
    names = {
        nvml.NVML_COMPUTEMODE_DEFAULT:            "Default",
        nvml.NVML_COMPUTEMODE_EXCLUSIVE_PROCESS:  "Exclusive Process",
        nvml.NVML_COMPUTEMODE_EXCLUSIVE_THREAD:   "Exclusive Thread",
        nvml.NVML_COMPUTEMODE_PROHIBITED:         "Prohibited",
    }
    return names.get(code)


def status_color(pct):
    """Цвет индикатора по проценту использования."""
    if pct < 50:
        return COLOR_GREEN
    if pct <= 80:
        return COLOR_YELLOW
    return COLOR_RED


def _badge_svg(badge, cx, cy, r, fs):
    """Бейдж статуса SGLang в углу иконки: (цвет, буква) или None."""
    if not badge:
        return ""
    bcol, btxt = badge
    s = (
        f"<circle cx='{cx}' cy='{cy}' r='{r}' fill='{bcol}' "
        f"stroke='#14151b' stroke-width='2'/>"
    )
    if btxt:
        s += (
            f"<text x='{cx}' y='{cy + fs * 0.36}' text-anchor='middle' "
            f"font-family='sans-serif' font-size='{fs}' font-weight='800' "
            f"fill='#14151b'>{btxt}</text>"
        )
    return s


def make_ring_svg(pct, color, badge=None):
    """Иконка панели: крупный жирный процент + тонкая цветная дуга.

    GNOME extension appindicator скрывает set_label — показывает только
    иконку. Поэтому процент рисуем прямо в SVG и делаем его крупным и жирным,
    чтобы при scale-2 панели (фактический размер ~ 22x22 px) читался чисто.
    Размер SVG 64x64, dуга тонкая, чтобы не «съедала» текст.
    badge — кружок статуса SGLang (модель/загрузка) в правом нижнем углу.
    """
    w = 64.0
    c = w / 2.0
    r = 26.0
    sw = 5.0
    full = 2.0 * math.pi * r
    arc = max(0.7, min(100.0, float(pct))) / 100.0 * full
    # Размер текста в % от ширины иконки, чтобы читался после масштабирования.
    return (
        f"<svg xmlns='http://www.w3.org/2000/svg' width='{int(w)}' height='{int(w)}' "
        f"viewBox='0 0 {w} {w}'>"
        f"<circle cx='{c}' cy='{c}' r='{r}' fill='none' "
        f"stroke='#000000' stroke-opacity='0.25' stroke-width='{sw}'/>"
        f"<circle cx='{c}' cy='{c}' r='{r}' fill='none' "
        f"stroke='{color}' stroke-width='{sw}' stroke-linecap='round' "
        f"stroke-dasharray='{arc:.1f} {full:.1f}' "
        f"transform='rotate(-90 {c} {c})'/>"
        f"<text x='{c}' y='{c + 9}' text-anchor='middle' "
        f"font-family='sans-serif' font-size='24' font-weight='800' "
        f"fill='{color}'>{int(round(float(pct)))}</text>"
        f"{_badge_svg(badge, 52, 52, 9.5, 10)}"
        f"</svg>"
    )


def make_offline_svg(badge=None):
    """Серая иконка с зачёркиванием — драйвер / NVML недоступен."""
    w = 48.0
    c = w / 2.0
    return (
        f"<svg xmlns='http://www.w3.org/2000/svg' width='{int(w)}' height='{int(w)}' "
        f"viewBox='0 0 {w} {w}'>"
        f"<circle cx='{c}' cy='{c}' r='16' fill='none' "
        f"stroke='{COLOR_GRAY}' stroke-width='4.5'/>"
    f"<line x1='18' y1='18' x2='30' y2='30' stroke='{COLOR_GRAY}' "
    f"stroke-width='4.5' stroke-linecap='round'/>\n"
    f"{_badge_svg(badge, 39, 39, 7, 8)}\n"
    f"</svg>\n"
    )


# ---------------------------------------------------------------------------
# Собственные SVG-иконки заголовков dashboard-секций
# ---------------------------------------------------------------------------
# GNOME panel label поддерживает только текст (emoji в заголовках
# dashboard-окна не рендерятся одинаково), поэтому каждая секция
# имеет свою монохромную иконку: SVG → GdkPixbuf → Gtk.Image рядом
# с текстом заголовка.
ICON_PX = 18


def _icon_image(svg_body, color):
    """Обёртка SVG-тела в полный SVG → Gdk.Pixbuf → Gtk.Image."""
    svg = (
        f"<svg xmlns='http://www.w3.org/2000/svg' width='{ICON_PX}' "
        f"height='{ICON_PX}' viewBox='0 0 24 24' "
        f"fill='none' stroke='{color}' stroke-width='1.8' "
        f"stroke-linecap='round' stroke-linejoin='round'>"
        f"{svg_body}</svg>\n"
    )
    loader = GdkPixbuf.PixbufLoader.new_with_type("svg")
    loader.write(svg.encode("utf-8"))
    loader.close()
    img = Gtk.Image.new_from_pixbuf(loader.get_pixbuf())
    img.set_valign(Gtk.Align.CENTER)
    return img


def _vram_icon():
    # чип памяти (VRAM): квадрат с внутренним чипом и выводами
    return _icon_image(
        "<rect x='6' y='6' width='12' height='12' rx='1.5'/>"
        "<rect x='10' y='10' width='4' height='4'/>"
        "<path d='M9 6V3M12 6V3M15 6V3M9 18v3M12 18v3M15 18v3'/>"
        "<path d='M6 9H3M6 12H3M6 15H3M18 9h3M18 12h3M18 15h3'/>",
        "#5B8DEF",
    )


def _ram_icon():
    # планка RAM с чипами
    return _icon_image(
        "<rect x='4' y='7' width='16' height='9' rx='1'/>"
        "<path d='M8 16v3M16 16v3'/>"
        "<path d='M8 7v5M12 7v5M16 7v5'/>",
        "#4FB8FF",
    )


def _temp_icon():
    # термометр
    return _icon_image(
        "<path d='M10 4a2 2 0 0 1 4 0v9.5a4.5 4.5 0 1 1-4 0Z'/>"
        "<circle cx='12' cy='17' r='1.8' fill='#FF5C6C' stroke='none'/>"
        "<path d='M12 15.2V9'/>",
        "#FF5C6C",
    )


def _power_icon():
    # молния
    return _icon_image(
        "<path d='M13 2 4.5 13.5H11l-1.5 8.5L18 10.5h-6.5Z'/>",
        "#FFB020",
    )


def _status_icon():
    # шестерёнка (статус: PCIe / P-state / режим вычислений)
    return _icon_image(
        "<circle cx='12' cy='12' r='3.2'/>"
        "<path d='M12 4v3M12 17v3M4 12h3M17 12h3M6.3 6.3l2.1 2.1"
        "M15.6 15.6l2.1 2.1M17.7 6.3l-2.1 2.1M8.4 15.6l-2.1 2.1'/>",
        "#9AA0B4",
    )


def _extra_icon():
    # ползунок настроек
    return _icon_image(
        "<path d='M4 7h16M4 12h16M4 17h16'/>"
        "<circle cx='9' cy='7' r='1.7' fill='#8A90A6' stroke='none'/>"
        "<circle cx='15' cy='12' r='1.7' fill='#8A90A6' stroke='none'/>"
        "<circle cx='7' cy='17' r='1.7' fill='#8A90A6' stroke='none'/>",
        "#8A90A6",
    )


def _gauge_icon():
    # полукруглая шкала с указателем (использование)
    return _icon_image(
        "<path d='M4 17a8 8 0 0 1 16 0'/>"
        "<path d='M12 17l4.5-5'/>"
        "<circle cx='12' cy='17' r='1.4' fill='#00CC88' stroke='none'/>",
        "#00CC88",
    )


def _chart_icon():
    # столбчатый график
    return _icon_image(
        "<path d='M5 20V10M10 20V4M15 20v-7M20 20V7'/>",
        "#00CC88",
    )


def _ollama_icon():
    # волна (живой контроль Ollama)
    return _icon_image(
        "<path d='M3 12c2.5-4 5.5-4 8 0s5.5 4 8 0'/>"
        "<path d='M3 17c2.5-4 5.5-4 8 0s5.5 4 8 0'/>",
        "#5B8DEF",
    )


def _sglang_icon():
    # антенна с расходящимися волнами (переключаемые SGLang-варианты)
    return _icon_image(
        "<path d='M12 21v-6.5'/>"
        "<circle cx='12' cy='11.5' r='2.1' fill='#B07CFF' stroke='none'/>"
        "<path d='M8.2 15.3a5.4 5.4 0 0 1 0-7.6M15.8 7.7a5.4 5.4 0 0 1 0 7.6'/>"
        "<path d='M5.5 18a9.2 9.2 0 0 1 0-12.4M18.5 5.6a9.2 9.2 0 0 1 0 12.4'/>",
        "#B07CFF",
    )


SECTION_ICONS = {
    "vram": _vram_icon,
    "gauge": _gauge_icon,
    "ram": _ram_icon,
    "temp": _temp_icon,
    "power": _power_icon,
    "status": _status_icon,
    "extra": _extra_icon,
    "chart": _chart_icon,
    "ollama": _ollama_icon,
    "sglang": _sglang_icon,
}


def mib(b):
    """Байты → 'X MiB' (округление, thousands separator)."""
    return f"{int(round(b / 1024.0 / 1024.0)):,} MiB"


# ---------------------------------------------------------------------------
# Читающий NVML
# ---------------------------------------------------------------------------
class GpuReader:
    """Обёртка над pynvml: одна точка входа read() → dict метрик.

    Любое поле, которого нет на данном GPU/драйвере, = None.
    """

    def __init__(self, index):
        self.index = index
        self.handle = None
        self.ok = False
        self.last_error = None

    def open(self):
        if self.ok:
            return True
        try:
            nvml.nvmlInit()
        except Exception as e:
            self.last_error = f"nvmlInit: {e}"
            return False
        try:
            self.handle = nvml.nvmlDeviceGetHandleByIndex(self.index)
        except Exception as e:
            self.last_error = f"handle[{self.index}]: {e}"
            return False
        self.ok = True
        return True

    def read(self):
        """Соберёт словарь метрик. Ключи с None — не показываем в UI."""
        s = {
            "name": None, "driver": None, "cuda": None,
            "mem_total": None, "mem_used": None, "mem_free": None,
            "util_gpu": None, "util_mem": None,
            "enc": None, "dec": None,
            "temp_gpu": None, "temp_mem": None, "temp_hotspot": None,
            "power_w": None, "power_limit_w": None,
            "fan": None,
            "clk_gpu": None, "clk_mem": None,
            "clk_gpu_max": None, "clk_mem_max": None,
            "pstate": None,
            "pcie_gen": None, "pcie_width": None,
            "pcie_gen_max": None, "pcie_width_max": None,
            "cmode": None,
            "bar1_total": None, "bar1_used": None, "bar1_free": None,
            "voltage": None,
            "pcie_tx": None, "pcie_rx": None,
            "enc_util": None, "enc_len": None,
        }
        h = self.handle
        if h is None or not self.ok:
            return s

        s["name"] = _call("nvmlDeviceGetName", h)
        s["driver"] = _call("nvmlSystemGetDriverVersion")
        cc = _call("nvmlDeviceGetCudaComputeCapability", h)
        if isinstance(cc, (tuple, list)) and len(cc) >= 2:
            s["cuda"] = f"{cc[0]}.{cc[1]}"
        elif cc is not None:
            s["cuda"] = str(cc)

        mem = _call("nvmlDeviceGetMemoryInfo", h)
        if mem:
            s["mem_total"], s["mem_used"], s["mem_free"] = mem.total, mem.used, mem.free

        util = _call("nvmlDeviceGetUtilizationRates", h)
        if util:
            s["util_gpu"], s["util_mem"] = int(util.gpu), int(util.memory)

        enc = _call("nvmlDeviceGetEncoderUtilization", h)
        if enc:
            s["enc_util"] = enc[0] if len(enc) >= 1 else None
            s["enc_len"]  = enc[1] if len(enc) >= 2 else None
        dec = _call("nvmlDeviceGetDecoderUtilization", h)
        if dec:
            s["dec"] = dec[0] if len(dec) >= 1 else None

        s["temp_gpu"] = _call("nvmlDeviceGetTemperature", h, nvml.NVML_TEMPERATURE_GPU)

        # Текущая температура памяти — есть не на каждом чипе
        if _call("nvmlDeviceGetTemperature", h, getattr(nvml, "NVML_TEMPERATURE_MEM", 1)) is not None:
            s["temp_mem"] = _call("nvmlDeviceGetTemperature", h, nvml.NVML_TEMPERATURE_MEM) if hasattr(nvml, "NVML_TEMPERATURE_MEM") else None
        # Hotspot (GPU_MAX) — на потребительских GPU часто = None
        if hasattr(nvml, "NVML_TEMPERATURE_GPU_MAX"):
            s["temp_hotspot"] = _call("nvmlDeviceGetTemperature", h, nvml.NVML_TEMPERATURE_GPU_MAX)

        pw = _call("nvmlDeviceGetPowerUsage", h)
        if pw is not None:
            s["power_w"] = pw / 1000.0
        pml = _call("nvmlDeviceGetPowerManagementLimit", h)
        if pml:
            s["power_limit_w"] = pml / 1000.0

        s["fan"] = _call("nvmlDeviceGetFanSpeed", h)

        s["clk_gpu"] = _call("nvmlDeviceGetClockInfo", h, nvml.NVML_CLOCK_SM)
        s["clk_mem"] = _call("nvmlDeviceGetClockInfo", h, nvml.NVML_CLOCK_MEM)
        s["clk_gpu_max"] = _call("nvmlDeviceGetMaxClockInfo", h, nvml.NVML_CLOCK_SM)
        s["clk_mem_max"] = _call("nvmlDeviceGetMaxClockInfo", h, nvml.NVML_CLOCK_MEM)

        s["pstate"] = _pstate_name(_call("nvmlDeviceGetPerformanceState", h))

        s["pcie_gen"] = _call("nvmlDeviceGetCurrPcieLinkGeneration", h)
        if s["pcie_gen"] is None:
            s["pcie_gen"] = _call("nvmlDeviceGetPcieLinkGen", h)
        s["pcie_width"] = _call("nvmlDeviceGetCurrPcieLinkWidth", h)
        if s["pcie_width"] is None:
            s["pcie_width"] = _call("nvmlDeviceGetPcieLinkWidth", h)
        s["pcie_gen_max"] = _call("nvmlDeviceGetMaxPcieLinkGeneration", h)
        s["pcie_width_max"] = _call("nvmlDeviceGetMaxPcieLinkWidth", h)

        cm = _call("nvmlDeviceGetComputeMode", h)
        if cm is not None:
            s["cmode"] = _compute_mode_name(cm)

        bar1 = _call("nvmlDeviceGetBar1MemoryInfo", h)
        if bar1:
            s["bar1_total"] = getattr(bar1, "bar1Total", None)
            s["bar1_used"] = getattr(bar1, "bar1Used", None)
            s["bar1_free"] = getattr(bar1, "bar1Free", None)

        # Напряжение: пробуем несколько id полей; валидный диапазон 0.1–2.5V (в мВ)
        for fid in (105, 156, 166, 169):
            v = _field(h, fid)
            if v is not None and (100 <= v <= 2500 or 100000 <= v <= 2000000):
                # Приводим всё к мВ для единообразия
                if v > 100000:
                    v = v // 1000  # мкВ → мВ
                s["voltage"] = v
                break

        if hasattr(nvml, "NVML_PCIE_UTIL_TX_BYTES"):
            s["pcie_tx"] = _call("nvmlDeviceGetPcieThroughput", h, nvml.NVML_PCIE_UTIL_TX_BYTES)
        if hasattr(nvml, "NVML_PCIE_UTIL_RX_BYTES"):
            s["pcie_rx"] = _call("nvmlDeviceGetPcieThroughput", h, nvml.NVML_PCIE_UTIL_RX_BYTES)

        # Топ-5 процессов по VRAM.
        # nvmlDeviceGetComputeRunningProcesses — только CUDA-compute (llm, trt).
        # nvmlDeviceGetGraphicsRunningProcesses — композитор/окна/cursor и пр.
        # Реальная картина = объединение обоих списков (dedup по pid).
        try:
            merged: dict[int, dict] = {}
            for fn in ("nvmlDeviceGetComputeRunningProcesses",
                       "nvmlDeviceGetGraphicsRunningProcesses"):
                call = getattr(nvml, fn, None)
                if call is None:
                    continue
                try:
                    procs = call(h)
                except Exception:
                    continue
                for p in (procs or []):
                    try:
                        pid = int(p.pid)
                        mem = int(p.usedGpuMemory or 0)
                    except Exception:
                        continue
                    if pid in merged:
                        prev = merged[pid]
                        if mem > prev["mem"]:
                            prev["mem"] = mem
                    else:
                        merged[pid] = {"pid": pid, "mem": mem,
                                       "name": _proc_name(pid)}
            items = list(merged.values())
        except Exception:
            items = []
        items.sort(key=lambda x: x["mem"], reverse=True)
        s["top_procs"] = items[:5]

        return s

    def sample(self):
        """Лёгкая выборка для графика: (утилизация ядра %, % памяти).

        Только два NVML-вызова — достаточно дёшево для тика раз в секунду,
        не дублирует тяжёлое read().
        """
        h = self.handle
        if h is None:
            return (None, None)
        gpu_pct = None
        mem_pct = None
        u = _call("nvmlDeviceGetUtilizationRates", h)
        if u:
            gpu_pct = int(u.gpu)
        m = _call("nvmlDeviceGetMemoryInfo", h)
        if m and m.total:
            mem_pct = int(round(100.0 * m.used / m.total))
        return (gpu_pct, mem_pct)


import subprocess

# systemd drop-in для ollama: локальный файл /home/ibragim/ollama-override.conf
# редактируется вручную; apply-кнопка запускает pkexec-скрипт
# /home/ibragim/bin/ollama-override-apply, который MERGE'ит его с текущим
# системным drop-in (ничего не затирает) и перезапускает сервис.

def apply_ollama_override():
    """Применяет локальный override через привилегированный скрипт-мержер.

    Поведение: /home/ibragim/bin/ollama-override-apply читает и текущий
    системный drop-in, и локальный /home/ibragim/ollama-override.conf,
    объединяет Environment-переменные (системные сохраняются, локальные
    перезаписывают одноимённые), пишет drop-in, daemon-reload, restart ollama.
    Всё из уже работающего конфига переживает применение.
    Возврат (ok: bool, combined_output: str).
    """
    try:
        p = subprocess.run(
            ["pkexec", "/home/ibragim/bin/ollama-override-apply"],
            capture_output=True, text=True, timeout=120)
    except (subprocess.SubprocessError, FileNotFoundError) as e:
        return False, str(e)
    out = (p.stdout or "") + (p.stderr or "")
    return p.returncode == 0, out


def _proc_name(pid):
    """Имя процесса по pid через /proc; fallback '?' если недоступно."""
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as f:
            name = f.read().strip()
            if name:
                return name
    except Exception:
        pass
    try:
        import os
        c = open(f"/proc/{pid}/cmdline", "rb").read().decode(errors="ignore").split("\0")
        if c and c[0]:
            return os.path.basename(c[0])[:40]
    except Exception:
        pass
    return "?"


def system_ram():
    """Свободная/занятая RAM из /proc/meminfo (кИбайты) или (None, None)."""
    try:
        info = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                name, rest = line.split(":", 1)
                info[name.strip()] = int(rest.strip().split()[0])
        mem_total = info.get("MemTotal")
        if not mem_total:
            return None, None
        free = info.get("MemAvailable")
        if free is None:
            free = info.get("MemFree", 0)
        return free, mem_total
    except (OSError, ValueError, IndexError):
        return None, None


# ---------------------------------------------------------------------------
# Оллaма-контроль (live-управление моделью, которая сидит в VRAM)
# ---------------------------------------------------------------------------
# Настоящие рычаги Ollama:
#   * выгрузить модель     -> POST /api/generate {"model": M, "keep_alive": 0}
#                             (это официальный способ заставить ollama stop)
#   * сменить num_ctx       -> перезагрузка модели с num_ctx=N
#   * ограничить GPU-память -> нет нативного API; единственный рычаг — watchdog:
#                             при росте VRAM модели выше порога — авто-stop (keep_alive:0).
#                             «Порог» вырабатывается из VRAM, занятых моделью сейчас,
#                             плюс свободные байты (модель не может требовать больше,
#                             чем есть — физически, драйвер не даст).
OLLAMA_URL  = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "")   # авто-детект из /api/ps
OLLAMA_CTX_MIN   = 1024                 # нижняя граница num_ctx (1K)
OLLAMA_CTX_MAX_HARD = 250000            # максимум контекста (250K)
OLLAMA_VRAM_HEADROOM_BYTES = int(2 * 1024**3)  # запас 2 GiB для системы/окон

def _ollama_ps():
    """Вернёт список (name, size_vram_bytes, context_length) из /api/ps или []."""
    import urllib.request
    try:
        with urllib.request.urlopen(OLLAMA_URL + "/api/ps", timeout=1.0) as r:
            d = json.loads(r.read().decode())
            out = []
            for m in (d.get("models") or []):
                out.append({
                    "name":  m.get("name", ""),
                    "vram":  int(m.get("size_vram") or 0),
                    "ctx":   int(m.get("context_length") or OLLAMA_CTX_MAX_HARD),
                })
            return out
    except Exception:
        return []


def ollama_menu_rows():
    """Строки для меню панели: список (label, status).

    API /api/ps не отдаёт processor — считаем сами: доля size_vram от
    общего size модели. 100% -> «GPU», 0% -> «CPU», между -> «GPU N% + CPU».
    Status: "ok" | "empty" | "down".
    """
    import urllib.request
    try:
        with urllib.request.urlopen(OLLAMA_URL + "/api/ps", timeout=1.0) as r:
            d = json.loads(r.read().decode())
    except Exception:
        return [], "down"
    rows = []
    for m in (d.get("models") or []):
        name = m.get("name") or m.get("model") or "?"
        size = int(m.get("size") or 0)
        vram = int(m.get("size_vram") or 0)
        ctx = int(m.get("context_length") or 0)
        share = int(round(100.0 * vram / size)) if size else (100 if vram else 0)
        share = max(0, min(100, share))
        if share >= 100:
            proc = "100% GPU"
        elif share <= 0:
            proc = "CPU"
        else:
            proc = f"GPU {share}% + CPU {100 - share}%"
        bit = f"{name}  \u00b7  {proc}"
        if ctx:
            bit += f"  \u00b7  ctx {ctx:,}"
        rows.append(bit)
    return rows, ("ok" if rows else "empty")


def ollama_stop(model):
    """Выгрузка модели: keep_alive:0 в /api/generate — официальный способ stop."""
    import urllib.request
    body = json.dumps({"model": model, "keep_alive": 0}).encode()
    req = urllib.request.Request(
        OLLAMA_URL + "/api/generate", data=body,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status in (200, 204)
    except Exception as exc:
        # keep_alive:0 — иногда 400, иногда 200; главное — модель перестаёт грузиться.
        return (getattr(exc, "code", None) in (400, 404)) or False


def ollama_reload_ctx(model, num_ctx):
    """Перезагружает модель с num_ctx=N. Прерывает активный ход — это по дизайну."""
    import urllib.request
    body = json.dumps({
        "model": model, "prompt": "", "stream": False,
        "options": {"num_ctx": int(num_ctx), "keep_alive": -1},  # не убивать
    }).encode()
    req = urllib.request.Request(
        OLLAMA_URL + "/api/generate", data=body,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return r.status == 200
    except Exception:
        return False


def ollama_load_model(model, num_ctx):
    """Явная загрузка модели с новым num_ctx.

    Короткий warmup-промпт ("ping") с keep_alive=-1 — Ollama поднимает процесс
    llama-servce с -c <num_ctx> и держит его в VRAM.
    """
    import urllib.request
    body = json.dumps({
        "model": model,
        "prompt": "ping",
        "stream": False,
        "options": {
            "num_ctx": int(num_ctx),
            "num_predict": 1,
            "keep_alive": -1,
        },
    }).encode()
    req = urllib.request.Request(
        OLLAMA_URL + "/api/generate", data=body,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return r.status == 200
    except Exception:
        return False


# ---------------------------------------------------------------------------
# SGLang: переключаемые варианты моделей, один GPU
# ---------------------------------------------------------------------------
# Модели не влезают в VRAM одновременно, поэтому переключение последовательное:
# docker stop текущего -> дождаться освобождения VRAM -> docker start целевого
# -> дождаться GET /health. Все контейнеры выставляют контейнерный порт 30000
# на хостовый 30002 — health-проба виджета идёт в хостовый порт.
SGLANG_HOST_PORT = 30002
SGLANG_VARIANTS = {
    "text": {
        "container": "sglang-daisyrose",
        "model": "DaisyRose-27B",
        "label": "DaisyRose-27B (text)",
        "port": SGLANG_HOST_PORT, "ctx": 262144, "ctx_label": "256K",
        "badge_color": "#5B8DEF", "badge_letter": "T",
        "kilo_model": "sglang/DaisyRose-27B",
    },
    "vision": {
        "container": "sglang-daisyrose-vision",
        "model": "DaisyRose-27B-Vision",
        "label": "DaisyRose-27B-Vision",
        "port": SGLANG_HOST_PORT, "ctx": 262144, "ctx_label": "256K",
        "badge_color": "#B07CFF", "badge_letter": "V",
        "kilo_model": "sglang/DaisyRose-27B-Vision",
    },
    "qwen4": {
        "container": "sglang-qwen4",
        "model": "Qwen4-35B-A3B",
        "label": "Qwen4-35B-A3B (NVFP4)",
        "port": SGLANG_HOST_PORT, "ctx": 262144, "ctx_label": "256K",
        "badge_color": "#00CC88", "badge_letter": "Q",
        "kilo_model": "sglang/Qwen4-35B-A3B",
        # Первый запуск грузит ~47 GB весов, Пиннит PLE/experts в RAM и
        # строит CUDA-графы — заметно дольше DaisyRose.
        "ready_wait_s": 900,
    },
    "qwen4mtp": {
        "container": "sglang-qwen4-mtp",
        "model": "Qwen4-35B-A3B-mtp-176k",
        "label": "Qwen4-35B-A3B-mtp-176k",
        "port": SGLANG_HOST_PORT, "ctx": 180224, "ctx_label": "176K",
        "badge_color": "#FFB020", "badge_letter": "M",
        "kilo_model": "sglang/Qwen4-35B-A3B-mtp-176k",
        "ready_wait_s": 900,
    },
}
SGLANG_VRAM_FREE_MIB = 1000               # порог «VRAM освобождена»
SGLANG_VRAM_WAIT_S = 30
SGLANG_READY_WAIT_S = 120


def _sglang_ps_names():
    """Имена running-контейнеров всех SGLang-вариантов; None если docker недоступен.

    Несколько --filter name= у docker — OR: ловит любой из контейнеров вариантов.
    """
    args = ["docker", "ps", "--format", "{{.Names}}"]
    for v in SGLANG_VARIANTS.values():
        args += ["--filter", f"name={v['container']}"]
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=3)
    except Exception:
        return None
    if p.returncode != 0:
        return None
    return {(line or "").strip() for line in p.stdout.splitlines()}


def sglang_active():
    """Ключ активного варианта ('text'|'vision'), '' если не запущено,
    None если docker недоступен."""
    names = _sglang_ps_names()
    if names is None:
        return None
    for key, v in SGLANG_VARIANTS.items():
        if v["container"] in names:
            return key
    return ""


def sglang_exists(container):
    """Создан ли контейнер (running или stopped); None при ошибке docker."""
    try:
        return subprocess.run(["docker", "inspect", container],
                              capture_output=True, timeout=3).returncode == 0
    except Exception:
        return None


KILO_CONFIG = Path.home() / ".config/kilo/kilo.jsonc"


def kilo_set_sglang_model(kilo_model):
    """Пишет top-level model в ~/.config/kilo/kilo.jsonc под активный SGLang-вариант."""
    if not kilo_model or not KILO_CONFIG.is_file():
        return False
    text = KILO_CONFIG.read_text(encoding="utf-8")
    new, n = re.subn(
        r'^(\s*"model"\s*:\s*")sglang/[^"]+(")',
        rf'\1{kilo_model}\2',
        text, count=1, flags=re.M)
    if n != 1 or new == text:
        return False
    KILO_CONFIG.write_text(new, encoding="utf-8")
    return True


def sglang_health(port, timeout=2.0):
    """GET /health — SGLang отвечает 200 только после полной готовности."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health",
                                    timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _vram_used_mib():
    """Занято VRAM, MiB: NVML, fallback nvidia-smi; None если не измерить."""
    try:
        h = nvml.nvmlDeviceGetHandleByIndex(GPU_INDEX)
        return nvml.nvmlDeviceGetMemoryInfo(h).used // (1024 * 1024)
    except Exception:
        pass
    try:
        p = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used",
             "--format=csv,noheader,nounits", "-i", str(GPU_INDEX)],
            capture_output=True, text=True, timeout=5)
        return int(p.stdout.strip().splitlines()[0])
    except Exception:
        return None


def _wait_vram_freed(timeout=SGLANG_VRAM_WAIT_S):
    deadline = time.monotonic() + timeout
    while True:
        used = _vram_used_mib()
        if used is None:
            time.sleep(3)     # измерить нельзя — короткая пауза и допущение
            return True
        if used < SGLANG_VRAM_FREE_MIB:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def sglang_switch(target, report=lambda _t: None):
    """Блокирующее переключение на вариант 'text'|'vision' (для worker-потока).

    report(text) — прогресс из этого потока. Возврат (ok, финальное сообщение).
    """
    dst = SGLANG_VARIANTS.get(target)
    if dst is None:
        return False, f"неизвестный вариант: {target}"
    src_key = sglang_active()
    if src_key is None:
        return False, "docker недоступен"
    if src_key == target:
        return True, f"{dst['label']} уже активна"
    src = SGLANG_VARIANTS.get(src_key)

    if src:
        # -t 1: у inference-сервера нет состояния, ждать graceful 10 с смысла нет
        report(f"Останавливаю {src['model']} …")
        try:
            subprocess.run(["docker", "stop", "-t", "1", src["container"]],
                           capture_output=True, text=True, timeout=60)
        except Exception as e:
            return False, f"docker stop: {e}"
        names = _sglang_ps_names()
        if names is not None and src["container"] in names:
            # graceful stop не помог — жёсткий fallback
            subprocess.run(["docker", "kill", src["container"]],
                           capture_output=True, timeout=30)
            names = _sglang_ps_names()
            if names is not None and src["container"] in names:
                return False, f"не удалось остановить {src['container']}"

    report("Ожидаю освобождение VRAM …")
    if not _wait_vram_freed():
        if src:
            subprocess.run(["docker", "kill", src["container"]],
                           capture_output=True, timeout=30)
        if not _wait_vram_freed(10):
            return False, "VRAM не освободилась после остановки контейнера"

    if sglang_exists(dst["container"]) is False:
        return False, f"контейнер {dst['container']} не создан"
    report(f"Запускаю {dst['model']} …")
    try:
        p = subprocess.run(["docker", "start", dst["container"]],
                           capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            return False, f"docker start: {(p.stderr or p.stdout).strip()[:160]}"
    except subprocess.TimeoutExpired:
        return False, "docker start: таймаут 60 c"

    ready_wait = dst.get("ready_wait_s", SGLANG_READY_WAIT_S)
    report(f"Жду готовности :{dst['port']} /health …")
    deadline = time.monotonic() + ready_wait
    # /health на тёплом сервере сам идёт ~1 с (scheduler tick), таймаут пробы
    # обязан быть заметно больше, иначе детект готовности дёргается retries'ами.
    while time.monotonic() < deadline:
        if sglang_health(dst["port"], timeout=3.0):
            kilo = dst.get("kilo_model")
            if kilo:
                kilo_set_sglang_model(kilo)
            return True, f"готово: {dst['label']} (порт {dst['port']})"
        names = _sglang_ps_names()
        if names is not None and dst["container"] not in names:
            return False, (f"{dst['model']} упал при старте (OOM?) — "
                           f"см. docker logs {dst['container']}")
        time.sleep(0.5)
    return False, f"таймаут {ready_wait} c: /health на :{dst['port']} не ответил"


def sglang_unload(report=lambda _t: None):
    """Блокирующая полная выгрузка: стоп активного контейнера + ожидание VRAM.

    Возврат (ok, финальное сообщение). Для worker-потока.
    """
    key = sglang_active()
    if key is None:
        return False, "docker недоступен"
    if key == "":
        return True, "модели уже выгружены"
    v = SGLANG_VARIANTS[key]
    report(f"Останавливаю {v['model']} …")
    try:
        subprocess.run(["docker", "stop", "-t", "1", v["container"]],
                       capture_output=True, text=True, timeout=60)
    except Exception as e:
        return False, f"docker stop: {e}"
    names = _sglang_ps_names()
    if names is not None and v["container"] in names:
        subprocess.run(["docker", "kill", v["container"]],
                       capture_output=True, timeout=30)
    report("Ожидаю освобождение VRAM …")
    if not _wait_vram_freed():
        subprocess.run(["docker", "kill", v["container"]],
                       capture_output=True, timeout=30)
        if not _wait_vram_freed(10):
            return False, "VRAM не освободилась после остановки"
    return True, "модели выгружены, VRAM свободна"


def sglang_throughput(container):
    """(decode tok/s, prefill tok/s) по строкам движка за последние 5 с.

    Decode-строка пишется каждые 40 токенов генерации; prefill-строка — на
    каждый чанк. health-пробы индикатора (1 токен, 0.01 t/s) отфильтрованы
    порогом #new-token, чтобы собственный опрос не светился как загрузка.
    """
    try:
        p = subprocess.run(["docker", "logs", "--since", "5s", container],
                           capture_output=True, text=True, timeout=2)
    except Exception:
        return None, None
    gen = pre = None
    for line in (p.stderr or "").splitlines():
        i = line.find("gen throughput (token/s):")
        if i >= 0 and "Decode batch" in line:
            try:
                gen = float(line[i + 25:].strip().split(",")[0])
            except ValueError:
                continue
            continue
        j = line.find("input throughput (token/s):")
        if j >= 0 and "Prefill batch" in line:
            k = line.find("#new-token:")
            try:
                if k >= 0 and int(line[k + 11:].split(",")[0]) >= 64:
                    pre = float(line[j + 27:].strip().split(",")[0])
            except ValueError:
                continue
    return gen, pre



# ---------------------------------------------------------------------------
# Тёмное окно (dashboard)
# ---------------------------------------------------------------------------
# -- Фикс-размер окна (GNOME не автомасштабирует, если заданы оба) ----
DASH_W, DASH_H = 1140, 350
HISTORY_MAX = 3600      # 1 час при опросе 1 раз в секунду
CHART_H     = 90        # высота cairo-графика в px (сокращено, чтобы влезть)
class GpuHistory:
    """Кольцевой буфер метрик утилизации GPU/MEM для графика.

    Хранит до HISTORY_MAX сэмплов (по 1 с — «последний час»). Методы потоки
    не защищают — обновляется и читается только из main-loop.
    """

    def __init__(self, maxlen=HISTORY_MAX):
        self.maxlen = maxlen
        self.gpu = []     # % утилиз. ядра
        self.mem = []     # % занятой памяти

    def push(self, gpu_pct, mem_pct):
        self.gpu.append(None if gpu_pct is None else float(gpu_pct))
        self.mem.append(None if mem_pct is None else float(mem_pct))
        if len(self.gpu) > self.maxlen:
            del self.gpu[:len(self.gpu) - self.maxlen]
            del self.mem[:len(self.mem) - self.maxlen]


def _chart_draw(area, cr, hist):
    """Отрисовывает график GPU-core + MEM (0..100 %) за исторический буфер."""
    import cairo  # локальный импорт — cairo-созвездие не всегда есть
    w = area.get_allocated_width()
    h = area.get_allocated_height()
    if w < 20 or h < 20:
        return

    # фон поля
    cr.set_source_rgba(0.05, 0.06, 0.10, 1.0)
    cr.rectangle(0, 0, w, h)
    cr.fill()

    pad = 8
    plot_w = w - pad * 2
    plot_h = h - pad * 2 - 14   # снизу — подписи
    n = len(hist.gpu) if hist and hist.gpu else 1
    step = max(1, n) / float(plot_w) if plot_w else 1

    # горизонтальные линии 0 / 50 / 100
    cr.set_line_width(1.0)
    for pct in (0, 50, 100):
        y = pad + plot_h * (1.0 - pct / 100.0)
        cr.set_source_rgba(1, 1, 1, 0.06)
        cr.move_to(pad, y)
        cr.line_to(pad + plot_w, y)
        cr.stroke()

    def plot(series, color_rgba):
        cr.set_source_rgba(*color_rgba)
        cr.set_line_width(1.6)
        started = False
        # рисуем слева направо последние plot_w сэмплов
        start = max(0, n - plot_w)
        for i in range(start, n):
            v = series[i]
            if v is None:
                started = False
                continue
            x = pad + (i - start) / step
            y = pad + plot_h * (1.0 - v / 100.0)
            if not started:
                cr.move_to(x, y)
                started = True
            else:
                cr.line_to(x, y)
        cr.stroke()

    if n > 1:
        plot(hist.gpu, (0.0, 0.8, 0.5, 1.0))   # GPU-core — зелёный
        plot(hist.mem, (0.25, 0.55, 1.0, 1.0))  # Memory   — синий

    # подписи
    cr.set_source_rgba(0.9, 0.9, 0.9, 0.85)
    cr.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(10)
    g = (hist.gpu[-1] if hist and hist.gpu and hist.gpu[-1] is not None else 0)
    m = (hist.mem[-1] if hist and hist.mem and hist.mem[-1] is not None else 0)
    cr.move_to(pad, h - 3)
    cr.show_text(f"GPU {g:.0f}%   MEM {m:.0f}%")


# Человекочитаемые названия рядов (ключ -> подпись)
ROW_TITLES = {
    "mem_used": "Занято", "mem_free": "Свободно", "mem_total": "Всего",
    "ram_used": "RAM занято",
    "util_gpu": "GPU Core", "util_mem": "Memory",
    "enc_util": "Encode", "dec": "Decode",
    "temp_gpu": "GPU", "temp_mem": "Memory", "temp_hotspot": "Hotspot",
    "power": "Power Draw", "fan": "Fan Speed",
    "clk_gpu": "GPU Clock", "clk_mem": "Mem Clock",
    "pcie": "PCIe Link", "pstate": "Performance State", "cmode": "Compute Mode",
    "voltage": "Voltage", "bar1": "BAR1 Used/Total", "pcie_tx": "PCIe TX",
    "proc1": "1", "proc2": "2", "proc3": "3", "proc4": "4", "proc5": "5",
}


class Dashboard:
    """Тёмное окно-дашборд: виджеты создаются ОДИН раз в `_build_ui()`,
    дальше — только обновление текста через `_update()`.

    Закрывается по Esc, крестику окна или повторному клику на пункт меню.
    Размер фиксирован, чтобы GNOME не автомасштабировал.
    """

    # --- конструктор --------------------------------------------------
    def __init__(self, app):
        self.app = app
        self.win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        self.win.set_decorated(True)
        self.win.set_resizable(False)
        self.win.set_position(Gtk.WindowPosition.NONE)
        self.win.set_title("NVIDIA GPU")
        self.win.set_default_size(DASH_W, DASH_H)
        # Окно обязано оставаться на экране при потере фокуса. GNOME Shell
        # (расширение appindicator) иначе снимает его с отображения.
        self.win.set_keep_above(True)
        self.win.set_skip_taskbar_hint(False)
        self.win.get_style_context().add_class("gpu-root")

        # Контент: Box с фиксированной шириной. ScrolledWindow не используем —
        # он ломает отрисовку при set_resizable(False).
        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.root.get_style_context().add_class("gpu-bg")
        self.root.set_size_request(DASH_W, -1)
        self.root.set_margin_top(12)
        self.root.set_margin_bottom(10)
        self.root.set_margin_start(14)
        self.root.set_margin_end(14)
        self.win.add(self.root)

        # Справочники референсов на Label'ы для обновления
        self._value_labels = {}     # key -> Gtk.Label (value)
        self._build_ui()

        # События
        self.win.connect("key-press-event", self._on_key)
        # Важно: return True — «event обработан», иначе GTK уничтожит окно
        # (destroy) и повторный show() будет молча не создавать новое.
        self.win.connect("delete-event", self._on_delete)
        # Если GNOME Shell / WM снимает окно с отображения (потеря фокуса),
        # принудительно вернём его на экран, пока пользователь не закрыл сам.
        self.win.connect("window-state-event", self._on_window_state)
        self.win.connect("unmap-event", self._on_unmap)
        self._user_closed = False

    # --- events -------------------------------------------------------
    def _on_key(self, _w, ev):
        if ev.keyval in (Gdk.KEY_Escape, Gdk.KEY_q):
            self.hide()
            return True
        return False

    def hide(self):
        self._user_closed = True
        if self.win.get_visible():
            self.win.hide()

    def _on_delete(self, *_a):
        # Крестик окна — скрываем, но НЕ разрушаем. Возврат True останавливает
        # передачу события дальше (иначе GTK3 вызывает destroy и show() больше
        # не работает без пересоздания виджета).
        self.hide()
        return True

    def _on_window_state(self, _w, event):
        # WM/GNOME снял окно с отображения не по нашей воле (потеря фокуса,
        # minimize) — возвращаем на экран. Пока пользователь сам не закрыл.
        if not self._user_closed and event.new_window_state & Gdk.WindowState.ICONIFIED:
            self._restore()
        elif self._user_closed:
            pass
        return False

    def _on_unmap(self, _w, _event):
        if self._user_closed:
            return False
        self._restore()
        return False

    def _restore(self):
        if not self.win.get_visible():
            self._user_closed = False
            self.win.show()
        self.win.present()

    # --- helpers ------------------------------------------------------
    @staticmethod
    def _divider():
        d = Gtk.Box()
        d.get_style_context().add_class("gpu-div")
        return d

    def _section_head(self, title, icon_key):
        """Ряд: собственная SVG-иконка + текстовый заголовок."""
        b = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        b.pack_start(SECTION_ICONS[icon_key](), False, False, 0)
        lab = Gtk.Label(label=title, xalign=0.0)
        lab.get_style_context().add_class("gpu-sechead")
        b.pack_start(lab, False, False, 0)
        return b

    @staticmethod
    def _warn(cls_val, mid=50, high=80):
        if cls_val is None:
            return None
        if cls_val > high:
            return "warn"
        if cls_val >= mid:
            return "warn2"
        return None

    def _add_row(self, key, title):
        """Создаёт строку "key : value", хранит ссылку на value-label."""
        b = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        k = Gtk.Label(label=title, xalign=1.0)
        k.get_style_context().add_class("gpu-k")
        k.set_size_request(180, -1)
        v = Gtk.Label(label="—", xalign=0.0)
        v.get_style_context().add_class("gpu-v")
        b.pack_start(k, False, False, 0)
        b.pack_start(v, True, False, 0)
        self.root.pack_start(b, False, False, 0)
        self._value_labels[key] = v
        return b

    def _add_section(self, title, keys=None, icon_key=None):
        d = self._divider()
        self.root.pack_start(d, False, False, 0)
        h = self._section_head(title, icon_key or "")
        self.root.pack_start(h, False, False, 0)
        for key in (keys or []):
            self._add_row(key, ROW_TITLES[key])

    def _add_section_head(self, title, icon_key=None):
        """Только разделитель + заголовок (без рядов)."""
        self.root.pack_start(self._divider(), False, False, 0)
        self.root.pack_start(self._section_head(title, icon_key or ""),
                             False, False, 0)

    def _on_chart_draw(self, _area, cr):
        hist = getattr(self.app, "history", None)
        _chart_draw(_area, cr, hist)
        return False

    # --- build UI only once ------------------------------------------
    def _build_ui(self):
        # Заголовок + подзаголовок (динамические — обновляются текстом)
        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title_box.pack_start(SECTION_ICONS["vram"](), False, False, 0)
        self._title_lbl = Gtk.Label(label="— — —", xalign=0.0)
        self._title_lbl.get_style_context().add_class("gpu-title")
        title_box.pack_start(self._title_lbl, False, False, 0)
        title_box.set_margin_top(6)
        title_box.set_margin_start(4)
        title_box.set_margin_end(4)
        self.root.pack_start(title_box, False, False, 0)

        self._sub_lbl = Gtk.Label(label="", xalign=0.0)
        self._sub_lbl.get_style_context().add_class("gpu-sub")
        self._sub_lbl.set_margin_start(4)
        self._sub_lbl.set_margin_end(4)
        self.root.pack_start(self._sub_lbl, False, False, 0)

        # Секции (виджеты создаются ОДИН раз)
        self._add_section("ПАМЯТЬ (VRAM / RAM)",
                          ["mem_used", "mem_free", "mem_total", "ram_used"],
                          icon_key="ram")
        self._add_section("ИСПОЛЬЗОВАНИЕ", ["util_gpu", "util_mem",
                          "enc_util", "dec"], icon_key="gauge")
        self._add_section("ТЕМПЕРАТУРА", ["temp_gpu", "temp_mem",
                          "temp_hotspot"], icon_key="temp")
        self._add_section("ПИТАНИЕ / ЧАСТОТЫ",
                          ["power", "fan", "clk_gpu", "clk_mem"],
                          icon_key="power")
        self._add_section("СТАТУС", ["pcie", "pstate", "cmode"],
                          icon_key="status")
        self._add_section("ДОП. ПАРАМЕТРЫ", ["voltage", "bar1", "pcie_tx"],
                          icon_key="extra")

        # --- График утилизации (за 1 ч), обновляется 1 раз/сек ---
        self._add_section_head("ЗАГРУЗКА (1 ЧАС)", icon_key="chart")
        self._chart = Gtk.DrawingArea()
        self._chart.set_size_request(DASH_W - 30, CHART_H)
        self._chart.set_valign(Gtk.Align.START)
        self._chart.set_halign(Gtk.Align.FILL)
        self._chart.connect("draw", self._on_chart_draw)
        self.root.pack_start(self._chart, False, False, 0)

        # --- Ollama live-контроль ---
        self._add_section("OLLAMA", icon_key="ollama")
        # строка статуса (модель + ctx)
        self._ollama_status = Gtk.Label(label="—", xalign=0.0)
        self._ollama_status.get_style_context().add_class("gpu-sub")
        self._ollama_status.set_margin_start(4)
        self.root.pack_start(self._ollama_status, False, False, 0)

        # слайдер контекста + apply
        sl_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        sl_box.set_margin_start(4)
        sl_box.set_margin_top(2)
        sl_lbl = Gtk.Label(label="ctx", xalign=0.0)
        sl_lbl.set_size_request(24, -1)
        sl_lbl.get_style_context().add_class("gpu-k")
        sl_box.pack_start(sl_lbl, False, False, 0)
        self._ctx_scale = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL, OLLAMA_CTX_MIN, OLLAMA_CTX_MAX_HARD, 512)
        self._ctx_scale.set_value(OLLAMA_CTX_MAX_HARD)
        self._ctx_scale.set_digits(0)
        self._ctx_scale.set_hexpand(True)
        self._ctx_scale.set_valign(Gtk.Align.CENTER)
        self._ctx_scale.connect("value-changed", self._on_ctx_scale)
        sl_box.pack_start(self._ctx_scale, True, False, 0)
        self._ctx_val = Gtk.Label(label=f"{OLLAMA_CTX_MAX_HARD:,}", xalign=1.0)
        self._ctx_val.get_style_context().add_class("gpu-val")
        sl_box.pack_start(self._ctx_val, False, False, 0)
        self.root.pack_start(sl_box, False, False, 0)

        btn_apply = Gtk.Button(label="⬇ Применить ctx")
        btn_apply.get_style_context().add_class("gpu-btn")
        btn_apply.set_halign(Gtk.Align.START)
        btn_apply.set_margin_top(2)
        btn_apply.connect("clicked", self._on_ollama_apply_ctx)
        self.root.pack_start(btn_apply, False, False, 0)

        btn_load = Gtk.Button(label="⬆ Загрузить модель")
        btn_load.get_style_context().add_class("gpu-btn")
        btn_load.set_halign(Gtk.Align.START)
        btn_load.set_margin_top(2)
        btn_load.connect("clicked", self._on_ollama_load)
        self.root.pack_start(btn_load, False, False, 0)

        btn_unload = Gtk.Button(label="⏏ Выгрузить модель")
        btn_unload.get_style_context().add_class("gpu-btn")
        btn_unload.get_style_context().add_class("gpu-btn-danger")
        btn_unload.set_halign(Gtk.Align.START)
        btn_unload.set_margin_top(2)
        btn_unload.connect("clicked", self._on_ollama_unload)
        self.root.pack_start(btn_unload, False, False, 0)

        # Применение локального override-конфа (systemd drop-in) — требует
        # pkexec-окна пароля при первом запуске, дальше правило polkit YES.
        btn_override = Gtk.Button(label="🔧 Применить ollama-override")
        btn_override.get_style_context().add_class("gpu-btn")
        btn_override.set_halign(Gtk.Align.START)
        # Разрыв перед кнопкой, чтобы не сливалась с остальными
        btn_override.set_margin_top(8)
        btn_override.set_margin_bottom(2)
        btn_override.connect("clicked", self._on_ollama_apply_override)
        self.root.pack_start(btn_override, False, False, 0)

        self._ollama_result = Gtk.Label(label="", xalign=0.0)
        self._ollama_result.get_style_context().add_class("gpu-status")
        self._ollama_result.set_margin_start(4)
        self._ollama_result.set_margin_top(1)
        self.root.pack_start(self._ollama_result, False, False, 0)

        # --- Переключение вариантов SGLang ---
        self._add_section("SG_LANG МОДЕЛИ", icon_key="sglang")
        self._sglang_status = Gtk.Label(label="—", xalign=0.0)
        self._sglang_status.get_style_context().add_class("gpu-sub")
        self._sglang_status.set_margin_start(4)
        self.root.pack_start(self._sglang_status, False, False, 0)

        self._sglang_radios = {}
        first_rb = None
        for key, v in SGLANG_VARIANTS.items():
            label = f"{v['label']}  (порт {v['port']}, ctx {v['ctx_label']})"
            if first_rb is None:
                rb = Gtk.RadioButton.new_with_label(None, label)
                first_rb = rb
            else:
                rb = Gtk.RadioButton.new_from_widget(first_rb)
                rb.set_label(label)
            rb.set_margin_start(4)
            rb.set_margin_top(2)
            rb.connect("toggled", self._on_sglang_target)
            self._sglang_radios[key] = rb
            self.root.pack_start(rb, False, False, 0)
        first_rb.set_active(True)

        self._sglang_btn_switch = Gtk.Button(label="⬇ Переключить")
        self._sglang_btn_switch.get_style_context().add_class("gpu-btn")
        self._sglang_btn_switch.set_halign(Gtk.Align.START)
        self._sglang_btn_switch.set_margin_top(4)
        self._sglang_btn_switch.connect("clicked", self._on_sglang_switch)

        self._sglang_btn_unload = Gtk.Button(label="⏏ Выгрузить")
        self._sglang_btn_unload.get_style_context().add_class("gpu-btn")
        self._sglang_btn_unload.get_style_context().add_class("gpu-btn-danger")
        self._sglang_btn_unload.connect("clicked", self._on_sglang_unload)

        sg_btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        sg_btn_row.set_margin_start(4)
        sg_btn_row.pack_start(self._sglang_btn_switch, False, False, 0)
        sg_btn_row.pack_start(self._sglang_btn_unload, False, False, 0)
        self.root.pack_start(sg_btn_row, False, False, 0)

        self._sglang_result = Gtk.Label(label="", xalign=0.0)
        self._sglang_result.get_style_context().add_class("gpu-status")
        self._sglang_result.set_margin_start(4)
        self._sglang_result.set_margin_top(1)
        self.root.pack_start(self._sglang_result, False, False, 0)

        # Нижнее падение, чтобы контент не «плыл» у верха
        spacer = Gtk.Box()
        spacer.set_vexpand(True)
        self.root.pack_start(spacer, True, False, 0)

        self.root.show_all()   # первый раз — показываем всё; дальше только текст

    # --- Ollama live-контроль: обработчики ---------------------------
    def _ollama_loaded_model(self):
        """Имя активной (загруженной) модели Ollama или ''."""
        models = _ollama_ps()
        return models[0]["name"] if models and models[0].get("name") else ""

    def _on_ctx_scale(self, scale):
        self._ctx_val.set_text(f"{int(scale.get_value()):,}")

    def _set_ollama_result(self, ok, text):
        self._ollama_result.set_text(text)
        ctx = self._ollama_result.get_style_context()
        ctx.remove_class("warn")
        if not ok:
            ctx.add_class("warn")

    def _on_ollama_apply_ctx(self, _btn):
        model = self._ollama_loaded_model() or os.environ.get("OLLAMA_MODEL_DEFAULT", "qwen3.8:latest")
        new_ctx = int(self._ctx_scale.get_value())
        self._set_ollama_result(False, f"применяю ctx={new_ctx:,} для {model} …")
        import threading

        def work():
            ok = ollama_reload_ctx(model, new_ctx)
            txt = f"ctx={new_ctx:,} применён" if ok else f"не удалось применить ctx={new_ctx:,}"
            GLib.idle_add(lambda: self._set_ollama_result(ok, txt))

        threading.Thread(target=work, daemon=True).start()

    def _on_ollama_load(self, _btn):
        model = self._ollama_loaded_model() or os.environ.get("OLLAMA_MODEL_DEFAULT", "qwen3.8:latest")
        new_ctx = int(self._ctx_scale.get_value())
        self._set_ollama_result(False, f"загружаю {model} с ctx={new_ctx:,} …")
        import threading

        def work():
            ok = ollama_load_model(model, new_ctx)
            txt = f"{model} загружена, ctx={new_ctx:,}" if ok else f"не удалось загрузить {model}"
            GLib.idle_add(lambda: self._set_ollama_result(ok, txt))

        threading.Thread(target=work, daemon=True).start()

    def _on_ollama_unload(self, _btn):
        model = self._ollama_loaded_model()
        if not model:
            self._set_ollama_result(False, "модель не загружена")
            return
        self._set_ollama_result(False, f"выгружаю {model} …")
        import threading

        def work():
            ok = ollama_stop(model)
            txt = "модель выгружена из VRAM" if ok else "не удалось выгрузить"
            GLib.idle_add(lambda: self._set_ollama_result(ok, txt))

        threading.Thread(target=work, daemon=True).start()

    def _on_ollama_apply_override(self, _btn):
        self._set_ollama_result(False, "применяю override.conf …")
        import threading

        def work():
            ok, out = apply_ollama_override()
            txt = out.strip().splitlines()[-1] if out.strip() else ("override применён" if ok else "ошибка")
            if not ok:
                txt = f"ошибка: {txt}"
            else:
                txt = f"{txt} (перезапуск ollama, ~30-60 c)"
            GLib.idle_add(lambda: self._set_ollama_result(ok, txt))

        threading.Thread(target=work, daemon=True).start()

    # --- SGLang: переключение вариантов ---------------------------------
    def _sglang_target_key(self):
        """Ключ варианта с активной radio-кнопкой (fallback — первый)."""
        for key, rb in self._sglang_radios.items():
            if rb.get_active():
                return key
        return next(iter(SGLANG_VARIANTS))

    def _on_sglang_target(self, rb):
        if not rb.get_active() or getattr(self, "_sglang_syncing", False):
            return
        self._sglang_user_touched = True
        tgt = self._sglang_target_key()
        self._sglang_btn_switch.set_label(
            f"⬇ Переключить на {SGLANG_VARIANTS[tgt]['label']}")

    def _on_sglang_switch(self, _btn):
        self.app.sglang_start_switch(self._sglang_target_key())
        self._update_sglang_status()

    def _on_sglang_unload(self, _btn):
        self.app.sglang_start_unload()
        self._update_sglang_status()

    def _update_sglang_status(self):
        app = self.app
        switching = getattr(app, "_sglang_switching", False)
        key = None
        if switching:
            self._sglang_status.set_text(
                getattr(app, "_sglang_msg", "") or "переключение …")
        else:
            key = app.sglang_state()
            if key is None:
                self._sglang_status.set_text("SGLang: docker недоступен")
            elif key == "":
                self._sglang_status.set_text("Действующая: контейнеры не запущены")
            else:
                v = SGLANG_VARIANTS[key]
                self._sglang_status.set_text(
                    f"Действующая: {v['label']}   ·   порт {v['port']}"
                    f"   ·   ctx {v['ctx']:,}")
                # пока пользователь не трогал radio, цель по умолчанию —
                # первый вариант, который сейчас не активен
                if not getattr(self, "_sglang_user_touched", False):
                    other = next(k for k in SGLANG_VARIANTS if k != key)
                    self._sglang_syncing = True
                    self._sglang_radios[other].set_active(True)
                    self._sglang_syncing = False
                    self._sglang_btn_switch.set_label(
                        f"⬇ Переключить на {SGLANG_VARIANTS[other]['label']}")
        self._sglang_result.set_text(getattr(app, "_sglang_msg", ""))
        sctx = self._sglang_result.get_style_context()
        sctx.remove_class("warn")
        if not getattr(app, "_sglang_ok", True):
            sctx.add_class("warn")
        for w in list(self._sglang_radios.values()) + [self._sglang_btn_switch]:
            w.set_sensitive(not switching)
        # «Выгрузить» активна, только пока какой-то контейнер запущен.
        self._sglang_btn_unload.set_sensitive(not switching and bool(key))

    # --- обновление (только текст + скрытие) --------------------------
    def _update(self, s):
        """Обновляет текст существующих виджетов. Скрытые ряды — нет."""
        if not isinstance(s, dict):
            s = {}

        # Заголовок
        if s.get("name"):
            self._title_lbl.set_text(s["name"])
        else:
            self._title_lbl.set_text("NVIDIA GPU")
        meta_bits = []
        if s.get("driver"):
            meta_bits.append(f"Драйвер: {s['driver']}")
        if s.get("cuda"):
            meta_bits.append(f"CUDA: {s['cuda']}")
        self._sub_lbl.set_text("   ".join(meta_bits) if meta_bits else " ")

        # Заполнимые значения
        used_pct = None
        if s.get("mem_total") and s.get("mem_used") is not None:
            used_pct = int(round(100.0 * s["mem_used"] / s["mem_total"]))

        def put(key, text, warn=None):
            lbl = self._value_labels.get(key)
            if lbl is None:
                return
            box = lbl.get_parent()
            if not box.get_visible():
                box.show()
            lbl.set_text(text)
            ctx = lbl.get_style_context()
            ctx.remove_class("gpu-warn")
            ctx.remove_class("gpu-warn2")
            if warn == "warn":
                ctx.add_class("gpu-warn")
            elif warn == "warn2":
                ctx.add_class("gpu-warn2")

        def hide(key):
            lbl = self._value_labels.get(key)
            if lbl is None:
                return
            box = lbl.get_parent()
            if box.get_visible():
                box.hide()

        # --- Память ---
        ram_free, ram_total = system_ram()
        if ram_free is not None and ram_total is not None:
            ram_used = ram_total - ram_free
            ram_pct = int(round(100.0 * ram_used / ram_total))
            put("ram_used", f"{mib(ram_used * 1024)}  ({ram_pct}%)",
                self._warn(ram_pct))
        else:
            hide("ram_used")
        if s.get("mem_used") is not None:
            put("mem_used",
                f"{mib(s['mem_used'])}  ({(used_pct if used_pct is not None else 0)}%)",
                self._warn(used_pct))
            # Показать строки
        else:
            hide("mem_used")
        if s.get("mem_free") is not None:
            put("mem_free", mib(s["mem_free"]))
        else:
            hide("mem_free")
        if s.get("mem_total") is not None:
            put("mem_total", mib(s["mem_total"]))
        else:
            hide("mem_total")

        # --- Использование ---
        for row_key in ("util_gpu", "util_mem"):
            v = s.get(row_key)
            if v is not None:
                put(row_key, f"{v}%", self._warn(v))
            else:
                hide(row_key)
        for row_key in ("enc_util", "dec"):
            v = s.get(row_key)
            if v is not None:
                put(row_key, f"{v}%")
            else:
                hide(row_key)

        # --- Температура ---
        if s.get("temp_gpu") is not None:
            put("temp_gpu", f"{s['temp_gpu']}°C",
                self._warn(s.get("temp_gpu"), mid=70, high=85))
        else:
            hide("temp_gpu")
        if s.get("temp_mem") is not None:
            put("temp_mem", f"{s['temp_mem']}°C")
        else:
            hide("temp_mem")
        if s.get("temp_hotspot") is not None:
            put("temp_hotspot", f"{s['temp_hotspot']}°C")
        else:
            hide("temp_hotspot")

        # --- Питание ---
        if s.get("power_w") is not None:
            lim = s.get("power_limit_w")
            base = f"{int(round(s['power_w']))} W"
            if lim:
                pp = int(round(100.0 * s['power_w'] / lim))
                base += f" / {int(round(lim))} W  ({pp}%)"
                put("power", base,
                    "warn" if pp > 90 else ("warn2" if pp > 75 else None))
            else:
                put("power", base)
        else:
            hide("power")
        if s.get("fan") is not None:
            put("fan", f"{s['fan']}%")
        else:
            hide("fan")
        if s.get("clk_gpu") is not None:
            mx = f"  (max {int(s['clk_gpu_max'])})" if s.get("clk_gpu_max") else ""
            put("clk_gpu", f"{int(s['clk_gpu'])} MHz{mx}")
        else:
            hide("clk_gpu")
        if s.get("clk_mem") is not None:
            mx = f"  (max {int(s['clk_mem_max'])})" if s.get("clk_mem_max") else ""
            put("clk_mem", f"{int(s['clk_mem'])} MHz{mx}")
        else:
            hide("clk_mem")

        # --- Статус ---
        cur = ""
        if s.get("pcie_gen") and s.get("pcie_width"):
            cur = f"Gen{s['pcie_gen']} x{s['pcie_width']}"
            if s.get("pcie_gen_max") and s.get("pcie_width_max"):
                cur += f"  (max Gen{s['pcie_gen_max']} x{s['pcie_width_max']})"
        if cur:
            put("pcie", cur)
        else:
            hide("pcie")
        if s.get("pstate"):
            put("pstate", s["pstate"])
        else:
            hide("pstate")
        if s.get("cmode"):
            put("cmode", s["cmode"])
        else:
            hide("cmode")

        # --- Доп. ---
        if s.get("voltage"):
            volts = s["voltage"] / 1000.0 if s["voltage"] > 100 else s["voltage"]
            put("voltage", f"{volts:.3f} V")
        else:
            hide("voltage")
        if s.get("bar1_total") and s.get("bar1_used") is not None:
            put("bar1", f"{mib(s['bar1_used'])} / {mib(s['bar1_total'])}")
        else:
            hide("bar1")
        if s.get("pcie_tx"):
            put("pcie_tx", f"{int(s['pcie_tx'])} bytes")
        else:
            hide("pcie_tx")

        # --- Топ-5 процессов по VRAM ---
        procs = s.get("top_procs") or []
        for i in range(5):
            key = f"proc{i + 1}"
            if i < len(procs):
                p = procs[i]
                name = (p.get("name") or "?")[:28]
                text = f"{name}  ·  pid {p.get('pid')}  ·  {mib(p.get('mem', 0))}"
                put(key, text)
            else:
                hide(key)

        # --- Ollama live-статус (модель + текущий context) ---
        try:
            models = _ollama_ps()
            if models:
                m0 = models[0]
                ctx_now = int(m0.get("ctx") or 0)
                self._ollama_status.set_text(
                    f"{m0.get('name','?')}   ·   ctx сейчас: {ctx_now:,}")
                # при первом заходе сдвигаем слайдер к текущему ctx модели
                if getattr(self, "_ctx_scale_set", False) is False:
                    v = min(max(ctx_now, OLLAMA_CTX_MIN), OLLAMA_CTX_MAX_HARD)
                    self._ctx_scale.set_value(v)
                    self._ctx_val.set_text(f"{int(v):,}")
                    self._ctx_scale_set = True
            else:
                self._ollama_status.set_text("модель не загружена")
        except Exception:
            self._ollama_status.set_text("OLLAMA недоступна")

        # --- SGLang: действующий вариант и прогресс переключения ---
        try:
            self._update_sglang_status()
        except Exception:
            pass

    # --- show ---------------------------------------------------------
    def show(self):
        s = getattr(self.app, "stats", None) or {}
        self._user_closed = False
        self._update(s)
        scr = Gdk.Screen.get_default()
        geo = scr.get_monitor_geometry(scr.get_primary_monitor())
        x = max(8, geo.x + geo.width - DASH_W - 12)
        y = max(6, geo.y + 34)
        # Сначала показываем (realize/map), потом двигаем — иначе GTK-CRITICAL
        # Полупрозрачный фон: RGBA-визуал с альфа-каналом.
        # Без alpha-вижуала GTK рисует в opaque-буфер — CSS-альфа игнорируется.
        screen = self.win.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            self.win.set_visual(visual)

        # Сначала show (realize), потом move/present — иначе Gtk-CRITICAL
        self.win.show()
        self.win.move(x, y)
        self.win.present()
        self._update(s)  # повторное обновление после первого show (GTK sizing)


# ---------------------------------------------------------------------------
# Приложение
# ---------------------------------------------------------------------------
class GpuIndicatorApp:
    def __init__(self):
        self.reader = GpuReader(GPU_INDEX)
        self.stats = None
        self._last_color = COLOR_RED
        self._last_pct = -1
        self.history = GpuHistory()
        self.chart_timer_id = None
        # Состояние SGLang-переключения живёт в app: его обновляет worker-поток
        # через idle_add, читают dashboard и меню панели.
        self._sglang_switching = False
        self._sglang_msg = ""
        self._sglang_ok = True
        self._sglang_cache_ts = 0.0
        self._sglang_cache = None
        self._sg_pulse = False

        # CSS для тёмной темы dashboard
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        screen = Gdk.Screen.get_default()
        Gtk.StyleContext.add_provider_for_screen(
            screen, provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        ICON_DIR.mkdir(parents=True, exist_ok=True)
        # Начальная иконка (серая), чтобы в треке не было «пустого слота»
        ICON_SVG.write_text(make_offline_svg())

        # AppIndicator: статус в панели + меню (Открыть / Выход)
        self.ind = _ain_create("gpu-indicator", "video-display")
        _ain_set_active(self.ind)
        self.ind.set_title("NVIDIA GPU Monitor")
        _ain_set_icon_full(self.ind, str(ICON_SVG), "gpu-offline")

        menu = Gtk.Menu()
        it_open = Gtk.MenuItem(label="\U0001f4ca  Показать статистику GPU")
        it_open.connect("activate", lambda *_: self.dashboard.show())
        it_quit = Gtk.MenuItem(label="\U0001f44b  Выход (GPU Monitor)")
        it_quit.connect("activate", lambda *_: self.quit())
        menu.append(it_open)
        # SGLang: строка статуса + действия переключения прямо в меню.
        # Ayatana не гарантирует «show» для DBus-меню, поэтому подписи
        # обновляются из тика графика (1 с), а не только при открытии.
        self._sg_menu_status = Gtk.MenuItem(label="\U0001f4e1 SGLang: —")
        self._sg_menu_status.set_sensitive(False)   # только для чтения
        menu.append(self._sg_menu_status)
        self._sg_menu_items = {}
        for key, v in SGLANG_VARIANTS.items():
            mi = Gtk.MenuItem(label=f"\U0001f501 {v['label']}")
            mi.connect("activate", lambda _w, k=key: self.sglang_start_switch(k))
            self._sg_menu_items[key] = mi
            menu.append(mi)
        self._sg_menu_unload = Gtk.MenuItem(label="\U0001f4e4 Выгрузить SGLang")
        self._sg_menu_unload.connect(
            "activate", lambda *_: self.sglang_start_unload())
        menu.append(self._sg_menu_unload)
        # Блок моделей Ollama пересобирается при каждом открытии меню.
        self._ollama_items = []
        self._ollama_sep = Gtk.SeparatorMenuItem()
        menu.append(self._ollama_sep)
        menu.append(it_quit)
        menu.show_all()
        self.ind.set_menu(menu)
        self.menu = menu
        menu.connect("show", lambda *_: self._refresh_ollama_menu())
        self.dashboard = Dashboard(self)
        self.timer_id = None
        # Для классического AppIndicator3 клик = сигнал activate (показать окно).
        # У Ayatana кликом открыто меню, отдельный сигнал не нужно.
        if not _IS_AYATANA:
            self.ind.connect("activate", lambda *_: self.dashboard.show())
        self._refresh_ollama_menu()  # первичное заполнение
        self._update_sglang_menu()

    # ----------------------- SGLang: состояние и переключение -----------
    def sglang_state(self):
        """Ключ активного варианта по docker ps с TTL-кэшем (опрос блокирующий)."""
        now = time.monotonic()
        if now - self._sglang_cache_ts > 1.0:
            self._sglang_cache_ts = now
            self._sglang_cache = sglang_active()
        return self._sglang_cache

    def sglang_start_switch(self, target):
        """Единая точка переключения: кнопка dashboard и пункты меню."""
        if self._sglang_switching:
            return
        self._sglang_switching = True
        self._sglang_msg = f"переключение на {target} …"
        self._sglang_ok = True
        self._sglang_cache_ts = 0.0
        self._update_sglang_menu()
        import threading

        def work():
            ok, txt = sglang_switch(
                target,
                report=lambda t: GLib.idle_add(self._sglang_progress, t))
            GLib.idle_add(self._sglang_done, ok, txt)

        threading.Thread(target=work, daemon=True).start()

    def sglang_start_unload(self):
        """Полная выгрузка активного контейнера (кнопка dashboard и пункт меню)."""
        if self._sglang_switching:
            return
        self._sglang_switching = True
        self._sglang_msg = "выгрузка …"
        self._sglang_ok = True
        self._sglang_cache_ts = 0.0
        self._update_sglang_menu()
        import threading

        def work():
            ok, txt = sglang_unload(
                lambda t: GLib.idle_add(self._sglang_progress, t))
            GLib.idle_add(self._sglang_done, ok, txt)

        threading.Thread(target=work, daemon=True).start()

    def _sglang_progress(self, text):
        self._sglang_msg = text
        self._update_sglang_menu()
        return False

    def _sglang_done(self, ok, text):
        self._sglang_switching = False
        self._sglang_ok = ok
        self._sglang_msg = text
        self._sglang_cache_ts = 0.0
        self._update_sglang_menu()
        return False

    def _sglang_menu_status_label(self, key):
        if key == "":
            return "\U0001f4e1 SGLang: контейнеры не запущены"
        return f"\U0001f4e1 SGLang: {SGLANG_VARIANTS[key]['label']}"

    def _sglang_badge(self):
        """(бейдж иконки, токен подписи, decode tok/s, prefill tok/s).

        Pending мигает (тик 1 с). Prefill меняет букву модели на оранжевую
        «P» — фаза загрузки промпта видна по иконке; decode оставляет
        букву модели, скорость только в подписи.
        """
        if self._sglang_switching:
            self._sg_pulse = not self._sg_pulse
            badge = ("#FFAA00", "…") if self._sg_pulse else ("#3A3D4A", "")
            return badge, "📡…", None, None
        key = self.sglang_state()
        if key is None:
            return ("#FF3355", "?"), "📡?", None, None
        if key == "":
            return ("#5A5C66", "–"), "📡–", None, None
        v = SGLANG_VARIANTS[key]
        gen, pre = sglang_throughput(v["container"])
        col = v["badge_color"]
        letter = v["badge_letter"]
        tok = f"📡{letter}"
        if gen is not None:
            tok += f" {gen:.0f}t/s"
        elif pre is not None:
            col, letter = "#FFB020", "P"
            tok += f" p{pre/1000:.1f}Kt/s" if pre >= 1000 else f" p{pre:.0f}t/s"
        return (col, letter), tok, gen, pre

    def _update_sglang_menu(self):
        if self._sglang_switching:
            self._sg_menu_status.set_label(
                f"\U0001f4e1 SGLang: {self._sglang_msg or 'переключение…'}")
            for mi in self._sg_menu_items.values():
                mi.set_sensitive(False)
            self._sg_menu_unload.set_sensitive(False)
            return
        key = self.sglang_state()
        if key is None:
            self._sg_menu_status.set_label("\U0001f4e1 SGLang: docker недоступен")
        else:
            self._sg_menu_status.set_label(self._sglang_menu_status_label(key))
        # Действующая модель некликабельна, остальные — цели переключения.
        for k, mi in self._sg_menu_items.items():
            mi.set_sensitive(key != k)
        self._sg_menu_unload.set_sensitive(bool(key))

    def _refresh_ollama_menu(self):
        """Пересобирает строки моделей Ollama над разделителем «Выход»."""
        for item in self._ollama_items:
            item.destroy()
        self._ollama_items = []
        try:
            rows, status = ollama_menu_rows()
        except Exception:
            rows, status = [], "down"
        if status == "ok":
            bits = rows
        elif status == "empty":
            bits = ["Ollama: нет загруженных моделей"]
        else:
            bits = ["Ollama недоступна"]
        pos = 0
        for w in self.menu.get_children():
            if w is self._ollama_sep:
                break
            pos += 1
        for row in bits:
            mi = Gtk.MenuItem(label=row)
            mi.set_sensitive(False)   # строки только для чтения
            self.menu.insert(mi, pos)
            pos += 1
            mi.show()
            self._ollama_items.append(mi)

    # ----------------------- icon + panel label -------------------------
    def _set_panel_icon(self, svg, desc):
        # set_icon_full указывает на один файл: запись только при смене
        # содержимого, иначе каждый тик гоняем DBus-перезагрузку иконки.
        if svg == getattr(self, "_last_svg", None):
            return
        self._last_svg = svg
        ICON_SVG.write_text(svg)
        self.ind.set_icon_full(str(ICON_SVG), desc)

    def _set_panel_label(self, label):
        if label == getattr(self, "_last_label", None):
            return
        self._last_label = label
        _ain_set_label(self.ind, label)

    def _set_panel_title(self, title):
        if title == getattr(self, "_last_title", None):
            return
        self._last_title = title
        self.ind.set_title(title)

    def _apply(self, s):
        badge, token, gen, pre = self._sglang_badge()
        used_pct = None
        if s.get("mem_total") and s.get("mem_used") is not None:
            used_pct = int(round(100.0 * s["mem_used"] / s["mem_total"]))

        if not (s.get("name") or (s.get("mem_total") and s.get("mem_used") is not None)):
            self._set_panel_icon(make_offline_svg(badge), "gpu-offline")
            self._set_panel_label("")
            self._set_panel_title("GPU недоступен (драйвер/NVML)")
            return

        # Иконка-кольцо: утилизация ядра GPU, цвет по нагрузке.
        # Если утилизацию ядра взять не удалось — запасной % занятой памяти.
        util = s.get("util_gpu")
        ring_pct = util if util is not None else (used_pct if used_pct is not None else 0)
        color = status_color(ring_pct)
        self._set_panel_icon(make_ring_svg(ring_pct, color, badge), "gpu")

        # Метка панели: иконки + значения, пропущены недоступные.
        bits = []
        t = s.get("temp_gpu")
        if t is not None:
            bits.append(f"\U0001f321\ufe0f {int(round(t))}°")
        if s.get("mem_used") is not None:
            gib = s["mem_used"] / 1024.0**3
            bits.append(f"\U0001f9e0 {gib:.1f}G")
        ram_free, ram_total = system_ram()
        if ram_free is not None and ram_total is not None:
            ram_gib = (ram_total - ram_free) / 1024.0**2
            bits.append(f"\U0001f4bb {ram_gib:.1f}G")
        if util is not None:
            bits.append(f"\U0001f680 {int(util)}%")
        p = s.get("power_w")
        if p is not None:
            bits.append(f"\u26a1 {int(round(p))}W")
        bits.append(token)
        self._set_panel_label("  ".join(bits))

        # Тултип (наведение на иконку в панели) — полный список.
        lines = [f"NVIDIA GPU {s.get('name') or ''}".strip()]
        if t is not None:
            lines.append(f"Температура ядра: {int(round(t))} °C")
        if s.get("mem_used") is not None:
            lines.append(f"VRAM занято: {s['mem_used'] / 1024.0**3:.1f} GiB")
        if util is not None:
            lines.append(f"Загрузка ядра: {int(util)} %")
        if p is not None:
            lines.append(f"Потребление: {int(round(p))} W")
        if gen is not None:
            lines.append(f"Генерация: {gen:.0f} tok/s")
        elif pre is not None:
            lines.append(f"Prefill: {pre:.0f} tok/s")
        if s.get("mem_used") is not None and s.get("mem_total"):
            lines.append(f"VRAM: {mib(s['mem_used'])} / {mib(s['mem_total'])}")
        ram_free, ram_total = system_ram()
        if ram_free is not None and ram_total is not None:
            lines.append(
                f"RAM: {mib((ram_total - ram_free) * 1024)} / "
                f"{mib(ram_total * 1024)}")
        th = s.get("temp_hotspot")
        if th is not None:
            lines.append(f"Hotspot: {int(round(th))} °C")
        self._set_panel_title("\n".join(lines))

    # ----------------------- tick --------------------------------------
    def _chart_tick(self):
        """Раз в секунду: сэмпл в историю, перерисовка графика, панель/меню.

        Иконка и меню SGLang обновляются здесь, а не в _tick: статус модели
        нужен с частотой 1 с, а NVML-метрики — раз в 2 с.
        """
        try:
            if self.reader.ok:
                gpu, mem = self.reader.sample()
                self.history.push(gpu, mem)
        except Exception:
            pass
        if self.dashboard.win.get_visible():
            self.dashboard._chart.queue_draw()
        try:
            if self.stats is not None:
                self._apply(self.stats)
            self._update_sglang_menu()
        except Exception:
            pass
        return True

    def _tick(self):
        try:
            if not self.reader.ok:
                if not self.reader.open():
                    self.stats = {"error": self.reader.last_error or "NVML init failed"}
                    self._apply(self.stats)
                    if self.dashboard.win.get_visible():
                        self.dashboard._update(self.stats)
                    return True
            s = self.reader.read()
            self.stats = s
            self._apply(s)
            if self.dashboard.win.get_visible():
                self.dashboard._update(s)
        except Exception as exc:
            # Сохраняем последние хорошие значения, только обновляем заголовок окна
            self.stats = (self.stats or {})
            if self.stats.get("error"):
                self.stats["error"] = f"{type(exc).__name__}: {exc}"
            if self.dashboard.win.get_visible():
                self.dashboard._update(self.stats)
        return True

    # ----------------------- run ----------------------------------------
    def run(self):
        self._tick()
        self.timer_id = GLib.timeout_add(UPDATE_MS, self._tick)
        # График: сэмпл раз в секунду.
        self.chart_timer_id = GLib.timeout_add(1000, self._chart_tick)
        self._chart_tick()  # первый сэмпл сразу

        def _sig(*a):
            self.quit()

        signal.signal(signal.SIGINT, _sig)
        signal.signal(signal.SIGTERM, _sig)

        self.loop = GLib.MainLoop()
        self.loop.run()

    def quit(self):
        for src in ("timer_id", "chart_timer_id"):
            sid = getattr(self, src, None)
            if sid:
                try:
                    GLib.source_remove(sid)
                except Exception:
                    pass
                setattr(self, src, None)
        try:
            self.loop.quit()
        except Exception:
            pass
        try:
            nvml.nvmlShutdown()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _test():
    """Однократный сбор метрик — проверка, что NVML + pynvml работают."""
    r = GpuReader(GPU_INDEX)
    if not r.open():
        print(f"[FAIL] NVML init: {r.last_error}")
        return 1
    s = r.read()
    ok = bool(s.get("name"))

    print(f"[{'OK' if ok else 'FAIL'}] GPU     = {s.get('name')}")
    print(f"[{'OK' if s.get('driver') else '--'}] Driver  = {s.get('driver')}")
    print(f"[{'OK' if s.get('cuda') else '--'}] CUDA    = {s.get('cuda')}")
    if s.get("mem_total"):
        used_pct = int(round(100.0 * s["mem_used"] / s["mem_total"]))
        print(f"[OK] Mem     = {s['mem_used']:,} / {s['mem_total']:,} MiB "
              f"({used_pct}%)")
    ram_free, ram_total = system_ram()
    if ram_free is not None and ram_total is not None:
        ram_used = ram_total - ram_free
        print(f"[OK] RAM     = {ram_used * 1024:,} / {ram_total * 1024:,} B "
              f"({int(round(100.0 * ram_used / ram_total))}%)")
    fields = (
        ("util_gpu", "%"), ("util_mem", "%"),
        ("enc_util", "%"), ("dec", "%"),
        ("temp_gpu", "°C"), ("temp_mem", "°C"), ("temp_hotspot", "°C"),
        ("power_w", "W"), ("power_limit_w", "W"),
        ("fan", "%"),
        ("clk_gpu", "MHz"), ("clk_mem", "MHz"),
        ("clk_gpu_max", "MHz"), ("clk_mem_max", "MHz"),
        ("pstate", ""),
        ("pcie_gen", ""), ("pcie_width", ""),
        ("pcie_gen_max", ""), ("pcie_width_max", ""),
        ("cmode", ""),
        ("bar1_total", "B"), ("bar1_used", "B"),
        ("voltage", "mV"),
        ("pcie_tx", "bytes"),
    )
    for k, unit in fields:
        v = s.get(k)
        if v is not None:
            print(f"[ok] {k:<16}= {v} {unit}".rstrip())
    try:
        nvml.nvmlShutdown()
    except Exception:
        pass
    return 0 if ok else 1


def _install_autostart():
    target = Path.home() / ".config" / "autostart" / "gpu_indicator.desktop"
    target.parent.mkdir(parents=True, exist_ok=True)
    exe = Path(__file__).resolve()
    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=GPU Indicator (NVIDIA)\n"
        "Comment=Indetifikator GPU NVIDIA dlya paneli (Ubuntu 24.04 / GNOME)\n"
        f"Exec=bash -c 'sleep 5 && {exe} >> /tmp/gpu-indicator.log 2>&1 &'\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-Phase=After\n"
        "X-GNOME-Autostart-Delay=5\n"
        "X-GNOME-Autostart-Notify=false\n"
    )
    target.write_text(content)
    print(f"Автозагрузка: {target}")


def main():
    argv = set(sys.argv[1:])
    if "--test" in argv:
        return _test()
    if "--install" in argv:
        return _install_autostart()
    open_flag = "--open" in argv
    if "--help" in argv or "-h" in argv:
        print(__doc__)
        return 0
    app = GpuIndicatorApp()
    if open_flag:
        def _open_cb():
            app.dashboard.show()
            return False
        GLib.timeout_add(2000, _open_cb)
    try:
        app.run()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
