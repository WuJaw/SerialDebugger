# -*- coding: utf-8 -*-
"""
串口调试助手
========================================
- 多串口同时监控（数量不限），波特率/数据位/校验/停止位按页签可选（默认 115200 8N1，波特率最高 3M）
- 每个通道下拉选择 COM 口，独立线程收发
- 日志：每通道每小时一个文件，缓冲写入 + 每秒 flush
       路径 = logs/20261207/14/COM3_20261207_14.log（按日期/小时分目录）
       格式 = [YYYY/M/D HH:MM:SS.mmm] 内容；内容随显示模式：ASCII 写文本、HEX 写十六进制
- UI   ：tkinter（标准库），无网络/socket 代码

依赖：pip install pyserial
运行：python serial_debugger.py
"""

import os
import re
import sys
import json
import subprocess
import tempfile
import threading
import queue
import time
import datetime
import traceback
import urllib.request
import urllib.error
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    serial = None
    list_ports = None

# ==================== 配置 ====================
VERSION = '1.0.0'

# ---- 自动更新配置（参考 LogAnalyzer）----
# 发布新版：在 GitHub 仓库建 Release，tag 用 v<版本号>，把 SerialDebugger.exe 作为附件上传。
UPDATE_REPO = 'WuJaw/SerialDebugger'
UPDATE_API = 'https://api.github.com/repos/%s/releases/latest' % UPDATE_REPO
# 国内加速镜像：前缀 + 原始 release URL，按顺序尝试，最后回退 GitHub 原地址。
# 校验 PE 头 + 大小，防止错误页/旧文件被当成新版本。
UPDATE_MIRRORS = (
    'https://gh-proxy.com/',
    'https://ghfast.top/',
)

# 程序所在目录：打包后取 exe 所在目录，源码运行取脚本目录。
# 日志目录基于它做绝对路径，避免 cwd 不同导致日志写丢。
if getattr(sys, 'frozen', False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))

# 串口参数：每个选项卡独立可选，默认 115200 8N1
BAUD_CHOICES      = ['300', '600', '1200', '2400', '4800', '9600',
                     '19200', '38400', '57600', '115200', '230400', '460800',
                     '921600', '1000000', '1500000', '2000000', '3000000']
DATABITS_CHOICES  = ['8', '7', '6', '5']
PARITY_CHOICES    = ['N', 'E', 'O', 'M', 'S']       # None/Even/Odd/Mark/Space
STOPBITS_CHOICES  = ['1', '1.5', '2']

def _sc(name, default):
    return getattr(serial, name, default) if serial else default

DEFAULT_BAUDRATE = 115200
DEFAULT_DATABITS = '8'
DEFAULT_PARITY   = 'N'
DEFAULT_STOPBITS = '1'

DATABITS_MAP = dict(zip(DATABITS_CHOICES, [
    _sc('EIGHTBITS', 8), _sc('SEVENBITS', 7), _sc('SIXBITS', 6), _sc('FIVEBITS', 5)]))
PARITY_MAP   = dict(zip(PARITY_CHOICES, [
    _sc('PARITY_NONE', 'N'), _sc('PARITY_EVEN', 'E'), _sc('PARITY_ODD', 'O'),
    _sc('PARITY_MARK', 'M'), _sc('PARITY_SPACE', 'S')]))
STOPBITS_MAP = dict(zip(STOPBITS_CHOICES, [
    _sc('STOPBITS_ONE', 1), _sc('STOPBITS_ONE_POINT_FIVE', 1.5), _sc('STOPBITS_TWO', 2)]))


def _pick_log_dir(base):
    """优先用程序目录下的 logs；不可写则回退到用户目录，保证日志一定落得下来。"""
    primary = os.path.join(base, 'logs')
    try:
        os.makedirs(primary, exist_ok=True)
        probe = os.path.join(primary, '.write_probe')
        with open(probe, 'w') as f:
            f.write('ok')
        os.remove(probe)
        return primary
    except Exception:
        fallback = os.path.join(os.path.expanduser('~'), 'SerialDebuggerLogs')
        try:
            os.makedirs(fallback, exist_ok=True)
        except Exception:
            pass
        return fallback


LOG_DIR           = _pick_log_dir(APP_DIR)
FLUSH_INTERVAL    = 1.0     # 日志刷盘周期（秒）
UI_POLL_MS        = 100     # UI 刷新周期（毫秒）
MAX_DISPLAY_LINES = 1000    # 单页最大显示行数
RECV_SIZE         = 4096
RECONNECT_BASE    = 1.0     # 断线重连初始间隔（秒）
RECONNECT_MAX     = 5.0     # 断线重连最大间隔（秒）


# ==================== 运行日志（异常立即落盘） ====================
class RuntimeLogger:
    """程序运行日志：记录启动/连接/异常等事件，每条立即 flush，便于定位卡死。"""
    def __init__(self, log_dir=LOG_DIR):
        self.log_dir = log_dir
        self.lock = threading.Lock()
        self.fp = None
        self.cur_day = None
        self.sink = None      # 可选：异常/告警同时回显到界面（由 App 设置）
        try:
            os.makedirs(log_dir, exist_ok=True)
        except Exception:
            pass

    def _path(self, dt):
        return os.path.join(self.log_dir, 'runtime_%s.log' % dt.strftime('%Y%m%d'))

    def _rotate(self, dt):
        day = dt.strftime('%Y%m%d')
        if day == self.cur_day:
            return
        if self.fp:
            try:
                self.fp.flush()
                self.fp.close()
            except Exception:
                pass
        self.cur_day = day
        self.fp = open(self._path(dt), 'a', encoding='utf-8', newline='')

    def log(self, level, msg, exc=None):
        now = datetime.datetime.now()
        ts = now.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
        line = '[%s] [%-5s] %s\n' % (ts, level, msg)
        if exc:
            if isinstance(exc, tuple) and len(exc) == 3:
                line += ''.join(traceback.format_exception(*exc))
            else:
                line += traceback.format_exc()
        with self.lock:
            try:
                self._rotate(now)
                self.fp.write(line)
                self.fp.flush()      # 每条立即刷盘，卡死时也能拿到最后的异常
                os.fsync(self.fp.fileno())
            except Exception:
                pass
        # 同时打到控制台（源码运行时可见；打包 -w 无控制台则忽略）
        try:
            sys.stderr.write(line)
            sys.stderr.flush()
        except Exception:
            pass
        # 异常/告警回显到界面系统消息栏，方便直接看到
        if self.sink and level in ('ERROR', 'FATAL', 'WARN'):
            try:
                self.sink('%s %s' % (level, msg))
            except Exception:
                pass

    def info(self, msg):
        self.log('INFO', msg)

    def warn(self, msg):
        self.log('WARN', msg)

    def error(self, msg, exc=True):
        self.log('ERROR', msg, exc=exc)

    def close(self):
        with self.lock:
            if self.fp:
                try:
                    self.fp.flush()
                    self.fp.close()
                except Exception:
                    pass
                self.fp = None
                self.cur_day = None


RUNTIME = RuntimeLogger(LOG_DIR)


def _acquire_single_instance():
    """Windows 命名互斥体防多开。返回 mutex 句柄（需保持引用）或 None 表示已有实例。
    进程退出时系统自动释放，不存在锁文件残留问题。非 Windows 直接放行。"""
    if sys.platform != 'win32':
        return True, None
    try:
        import ctypes
        from ctypes import wintypes
        # use_last_error=True：用 ctypes.get_last_error() 可靠读取线程局部 last error。
        # 直接调 kernel32.GetLastError() 在 ctypes 调用链中可能被污染，导致误判。
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        ctypes.set_last_error(0)
        mutex = kernel32.CreateMutexW(None, True, 'Local\\SerialDebugger_SingleInstance')
        err = ctypes.get_last_error()
        # ERROR_ALREADY_EXISTS = 183：已有一个实例持有该互斥体
        if err == 183 and mutex:
            kernel32.CloseHandle(mutex)
            return False, None
        return True, mutex
    except Exception as e:
        RUNTIME.warn('防多开检测异常，放行启动: %s' % type(e).__name__)
        return True, None   # 防多开失败不应阻止程序启动


def _install_excepthooks():
    """兜底：任何未被捕获的异常（含各线程）都写进运行日志。"""
    def _sys_hook(exc_type, exc_value, exc_tb):
        try:
            RUNTIME.log('FATAL', '未捕获异常(主线程): %s: %s' % (
                exc_type.__name__, exc_value), exc=(exc_type, exc_value, exc_tb))
        except Exception:
            pass
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    def _thread_hook(args):
        try:
            RUNTIME.log('FATAL', '未捕获异常(线程 %s): %s: %s' % (
                args.thread.name, args.exc_type.__name__, args.exc_value),
                exc=(args.exc_type, args.exc_value, args.exc_traceback))
        except Exception:
            pass

    sys.excepthook = _sys_hook
    if hasattr(threading, 'excepthook'):   # Python 3.8+
        threading.excepthook = _thread_hook


# ==================== 日志 ====================
class HourlyLogWriter:
    """单个串口的按小时轮转日志写入器（线程安全）"""

    def __init__(self, prefix, log_dir=LOG_DIR):
        self.prefix = prefix
        self.log_dir = log_dir
        self.cur_hour = None
        self.fp = None
        self.buf = []
        self.lock = threading.Lock()
        os.makedirs(log_dir, exist_ok=True)

    def _filename(self, dt):
        # logs/YYYYMMDD/HH/COM3_YYYYMMDD_HH.log
        return os.path.join(self.log_dir, dt.strftime('%Y%m%d'), dt.strftime('%H'),
                            '%s_%s.log' % (self.prefix, dt.strftime('%Y%m%d_%H')))

    def _rotate(self, dt):
        hour_key = dt.strftime('%Y%m%d_%H')
        if hour_key == self.cur_hour:
            return
        if self.fp:
            self._flush_locked()
            self.fp.close()
            self.fp = None
        self.cur_hour = hour_key
        path = self._filename(dt)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.fp = open(path, 'a', encoding='utf-8', newline='')

    def write(self, direction, data, when=None, mode='HEX'):
        # 格式跟随界面“显示”下拉：ASCII 写解码后的文本，HEX 写十六进制字节。
        # 时间戳 = 本帧实际到达时刻（真实时间，不做 +1ms 之类的人为调整）
        with self.lock:
            now = when if when is not None else datetime.datetime.now()
            ts = '%d/%d/%d %02d:%02d:%02d.%03d' % (
                now.year, now.month, now.day,
                now.hour, now.minute, now.second, now.microsecond // 1000)
            if mode == 'ASCII':
                # 与界面显示一致：去掉 \r，并去掉帧尾 \n，保证一帧一行
                body = data.decode('utf-8', errors='replace').replace('\r', '').rstrip('\n')
            else:
                body = ' '.join('%02x' % b for b in data)
            line = '[%s] %s\r\n' % (ts, body)
            self._rotate(now)
            self.buf.append(line)

    def _flush_locked(self):
        if self.buf and self.fp:
            self.fp.writelines(self.buf)
            self.buf.clear()
            self.fp.flush()

    def flush(self):
        with self.lock:
            self._flush_locked()

    def close(self):
        with self.lock:
            self._flush_locked()
            if self.fp:
                self.fp.close()
                self.fp = None
                self.cur_hour = None


class LogManager:
    """统一管理所有写入器，后台定时 flush"""

    def __init__(self, log_dir=LOG_DIR):
        self.log_dir = log_dir
        self.writers = {}
        self.lock = threading.Lock()
        self.stop_evt = threading.Event()
        self.thread = threading.Thread(target=self._flush_loop, daemon=True)
        self.thread.start()

    def get(self, name):
        with self.lock:
            if name not in self.writers:
                self.writers[name] = HourlyLogWriter(name, self.log_dir)
            return self.writers[name]

    def _flush_loop(self):
        while not self.stop_evt.wait(FLUSH_INTERVAL):
            with self.lock:
                writers = list(self.writers.values())
            for w in writers:
                w.flush()

    def shutdown(self):
        self.stop_evt.set()
        with self.lock:
            for w in self.writers.values():
                w.close()
            self.writers.clear()


# ==================== 串口通道 ====================
class SerialChannel:
    """单路串口：参数由对应选项卡设置，独立线程读，日志名 = COM 号"""

    def __init__(self, slot, ui_q, log_mgr):
        self.slot = slot
        self.name = 'COM%d' % (slot + 1)   # 界面标签，实际日志名用端口名
        self.ui_q = ui_q
        self.log_mgr = log_mgr
        self.ser = None
        self.log = None
        self.port = None
        self.stop_evt = threading.Event()
        self.thread = None
        self.fmt_mode = 'ASCII'   # 日志写入格式，跟随界面“显示”下拉（ASCII/HEX）
        self.reconnecting = False  # 是否处于断线重连中
        self.params_desc = '%d %s%s%s' % (DEFAULT_BAUDRATE, DEFAULT_DATABITS,
                                          DEFAULT_PARITY, DEFAULT_STOPBITS)  # 供日志/状态显示
        self.baudrate = DEFAULT_BAUDRATE
        self.bytesize = DATABITS_MAP[DEFAULT_DATABITS]
        self.parity = PARITY_MAP[DEFAULT_PARITY]
        self.stopbits = STOPBITS_MAP[DEFAULT_STOPBITS]

    def set_fmt_mode(self, mode):
        self.fmt_mode = mode

    def set_serial_params(self, baudrate, bytesize, parity, stopbits, desc=None):
        """连接前由选项卡带入参数；自动重连会沿用同一套。"""
        self.baudrate = baudrate
        self.bytesize = bytesize
        self.parity = parity
        self.stopbits = stopbits
        self.params_desc = desc or str(baudrate)

    def is_running(self):
        return self.ser is not None and self.ser.is_open

    def _open_serial(self, port):
        """打开串口，返回 (serial对象, 错误信息)。start 与重连共用。"""
        try:
            s = serial.Serial(
                port=port,
                baudrate=self.baudrate,
                bytesize=self.bytesize,
                parity=self.parity,
                stopbits=self.stopbits,
                timeout=0.2,
                write_timeout=0.5,
            )
            return s, ''
        except Exception as e:
            return None, str(e)

    def start(self, port):
        if self.is_running():
            return False, '该通道已连接 %s' % self.port
        if serial is None:
            return False, '缺少 pyserial，请先 pip install pyserial'
        s, err = self._open_serial(port)
        if s is None:
            RUNTIME.error('打开 %s 失败: %s' % (port, err), exc=False)
            return False, '打开 %s 失败: %s' % (port, err)
        self.ser = s
        self.port = port
        self.log = self.log_mgr.get(port)
        self.stop_evt.clear()
        self.reconnecting = False
        self.thread = threading.Thread(target=self._read_loop, daemon=True)
        self.thread.start()
        RUNTIME.info('%s 已连接(%s)' % (port, self.params_desc))
        self.ui_q.put(('status', self.name, 'connected', port))
        self.ui_q.put(('sys', '%s 已连接（%s），日志 %s' % (port, self.params_desc, port)))
        return True, ''

    def stop(self):
        self.stop_evt.set()
        self.reconnecting = False
        s = self.ser
        self.ser = None
        if s:
            try:
                s.close()
                RUNTIME.info('%s 已断开' % self.port)
            except Exception:
                RUNTIME.error('%s 关闭串口失败' % self.port)
        self.ui_q.put(('status', self.name, 'disconnected', ''))

    def _emit(self, data, ts=None):
        """把一整行写日志并推给 UI。ts 为接收线程取到的真实时刻。"""
        if ts is None:
            ts = datetime.datetime.now()
        try:
            self.log.write('RX', data, ts, mode=self.fmt_mode)
        except Exception:
            RUNTIME.error('%s 写日志失败' % self.port)
        self.ui_q.put(('data', self.name, 'RX', data, ts))

    def _close_current(self):
        """关闭当前串口对象，吞掉关闭异常（拔线时 close 常报错）。"""
        s = self.ser
        self.ser = None
        if s:
            try:
                s.close()
            except Exception:
                pass

    def _reconnect(self):
        """断线后自动重连：间隔从 1s 退避到 5s，直到成功或用户主动停止。
        返回 True=已重连成功继续读，False=用户停止/程序退出。"""
        delay = RECONNECT_BASE
        attempt = 0
        self.reconnecting = True
        self.ui_q.put(('status', self.name, 'reconnecting', self.port))
        while not self.stop_evt.is_set():
            attempt += 1
            RUNTIME.warn('%s 连接断开，%.0fs 后第 %d 次重连' % (self.port, delay, attempt))
            if self.stop_evt.wait(delay):   # 用户主动断开/退出 → 立即唤醒退出
                self.reconnecting = False
                return False
            s, err = self._open_serial(self.port)
            if s is not None:
                self.ser = s
                self.reconnecting = False
                self.ui_q.put(('status', self.name, 'connected', self.port))
                self.ui_q.put(('sys', '%s 已自动重连成功（第 %d 次尝试）' % (self.port, attempt)))
                RUNTIME.info('%s 自动重连成功（第 %d 次尝试）' % (self.port, attempt))
                return True
            delay = min(delay * 1.5, RECONNECT_MAX)
        self.reconnecting = False
        return False

    def _read_loop(self):
        # 逐字节读，凑到一个 \r\n 就立即写一帧：每帧的时间戳 = 它真实到达的时刻。
        # 读取异常（拔线/设备被占用）后不再直接退出，而是进入带退避的自动重连。
        s = self.ser
        buf = bytearray()
        last_byte = time.monotonic()
        RUNTIME.info('%s 读取线程启动' % self.port)
        try:
            while not self.stop_evt.is_set():
                # --- 读取阶段：异常则关闭旧句柄并进入重连 ---
                try:
                    data = s.read(1)
                except Exception as e:
                    if self.stop_evt.is_set():   # 用户主动断开触发的异常，正常退出
                        break
                    RUNTIME.error('%s 串口读取异常(%s)，进入重连' % (
                        self.port, type(e).__name__), exc=e)
                    self._close_current()
                    if not self._reconnect():     # 重连期间被要求停止
                        break
                    s = self.ser                   # 重连成功，换新句柄继续读
                    buf.clear()
                    last_byte = time.monotonic()
                    continue

                # --- 正常数据处理 ---
                if data:
                    now = time.monotonic()
                    buf.extend(data)
                    last_byte = now
                    if buf.endswith(b'\r\n'):
                        self._emit(bytes(buf), datetime.datetime.now())
                        buf.clear()
                elif buf and time.monotonic() - last_byte >= 0.5:
                    # 兜底：无 \r\n 的裸数据停顿 0.5s 也输出，避免永远攒着不显示
                    self._emit(bytes(buf), datetime.datetime.now())
                    buf.clear()
            if buf:
                self._emit(bytes(buf), datetime.datetime.now())
        except Exception:
            RUNTIME.error('%s 读取线程异常退出' % self.port)
        RUNTIME.info('%s 读取线程结束' % self.port)
        self.ui_q.put(('status', self.name, 'disconnected', ''))

    def send(self, data):
        if not self.is_running():
            return False, '未连接'
        try:
            self.ser.write(data)
        except Exception as e:
            RUNTIME.error('%s 发送失败' % self.port)
            return False, str(e)
        now = datetime.datetime.now()
        try:
            self.log.write('TX', data, now, mode=self.fmt_mode)
        except Exception:
            RUNTIME.error('%s 写TX日志失败' % self.port)
        self.ui_q.put(('data', self.name, 'TX', data, now))
        return True, ''


# ==================== UI 组件 ====================
class ChannelView(ttk.Frame):
    """单个串口页：状态栏 + 显示区 + 发送区"""
    # ANSI SGR 16 色：0-7 标准色，8-15 亮色
    ANSI_COLORS = (
        '#000000', '#cd0000', '#00cd00', '#cdcd00',
        '#0000cd', '#cd00cd', '#00cdcd', '#e5e5e5',
        '#7f7f7f', '#ff0000', '#00ff00', '#ffff00',
        '#0000ff', '#ff00ff', '#00ffff', '#ffffff',
    )
    DISPLAY_FONT = ('Consolas', 10) if sys.platform == 'win32' else ('Courier New', 10)
    # 显示区获得焦点时的终端按键映射（Ctrl 组合交给原控制字符逻辑处理）
    TERMINAL_KEYS = {
        'Return': b'\r\n', 'KP_Enter': b'\r\n',
        'BackSpace': b'\x7f', 'Tab': b'\t', 'Escape': b'\x1b',
        'Up': b'\x1b[A', 'Down': b'\x1b[B',
        'Right': b'\x1b[C', 'Left': b'\x1b[D',
        'Home': b'\x1b[H', 'End': b'\x1b[F',
        'Insert': b'\x1b[2~', 'Delete': b'\x1b[3~',
        'Prior': b'\x1b[5~', 'Next': b'\x1b[6~',   # PageUp / PageDown
        'F1': b'\x1bOP', 'F2': b'\x1bOQ', 'F3': b'\x1bOR', 'F4': b'\x1bOS',
        'F5': b'\x1b[15~', 'F6': b'\x1b[17~', 'F7': b'\x1b[18~', 'F8': b'\x1b[19~',
        'F9': b'\x1b[20~', 'F10': b'\x1b[21~', 'F11': b'\x1b[23~', 'F12': b'\x1b[24~',
    }

    def __init__(self, parent, name, ui_q, send_cb, conn_cb, disc_cb, mode_cb=None):
        super().__init__(parent)
        self.name = name
        self.ui_q = ui_q
        self.send_cb = send_cb
        self.conn_cb = conn_cb
        self.disc_cb = disc_cb
        self.mode_cb = mode_cb  # 显示模式变化时通知串口通道，决定日志写入格式
        self.title_cb = None   # 由 App 设置，用于把页签标题改成真实 COM 口
        self.pending = []
        self.hex_mode = tk.StringVar(value='ASCII')
        self.status_var = tk.StringVar(value='未连接')
        self.port_var = tk.StringVar()
        # ANSI SGR 跨包解析状态
        self.ansi_buf = b''      # 未解析完的转义序列（如被拆成两包的 ESC[31m）
        self.ansi_state = dict(fg=None, bg=None, bold=False,
                               underline=False, reverse=False)

        # --- 顶部控制栏：状态 / 端口 / 串口参数 / 连接断开，全部一行（紧凑间距）---
        top = ttk.Frame(self)
        top.pack(fill='x', padx=3, pady=(3, 2))
        ttk.Label(top, text='状态:').pack(side='left')
        ttk.Label(top, textvariable=self.status_var, foreground='#888888',
                  width=6).pack(side='left', padx=(2, 0))
        ttk.Label(top, text='端口:').pack(side='left', padx=(6, 0))
        self.combo = ttk.Combobox(top, textvariable=self.port_var, state='readonly', width=12)
        self.combo.pack(side='left', padx=(2, 0))
        self.combo.bind('<<ComboboxSelected>>', lambda e: self._update_title())

        self.baud_var = tk.StringVar(value=str(DEFAULT_BAUDRATE))
        self.databits_var = tk.StringVar(value=DEFAULT_DATABITS)
        self.parity_var = tk.StringVar(value=DEFAULT_PARITY)
        self.stopbits_var = tk.StringVar(value=DEFAULT_STOPBITS)
        ttk.Label(top, text='波特率:').pack(side='left', padx=(6, 0))
        self.baud_combo = ttk.Combobox(top, textvariable=self.baud_var,
                                       values=BAUD_CHOICES, width=8)
        self.baud_combo.pack(side='left', padx=(2, 0))
        ttk.Label(top, text='数据位:').pack(side='left', padx=(6, 0))
        ttk.Combobox(top, textvariable=self.databits_var, values=DATABITS_CHOICES,
                     state='readonly', width=4).pack(side='left', padx=(2, 0))
        ttk.Label(top, text='校验:').pack(side='left', padx=(6, 0))
        ttk.Combobox(top, textvariable=self.parity_var, values=PARITY_CHOICES,
                     state='readonly', width=4).pack(side='left', padx=(2, 0))
        ttk.Label(top, text='停止位:').pack(side='left', padx=(6, 0))
        ttk.Combobox(top, textvariable=self.stopbits_var, values=STOPBITS_CHOICES,
                     state='readonly', width=5).pack(side='left', padx=(2, 0))
        ttk.Button(top, text='连接', command=self._on_connect, width=6).pack(side='left', padx=(8, 2))
        ttk.Button(top, text='断开', command=self._on_disconnect, width=6).pack(side='left', padx=2)
        self.refresh_ports()

        # --- 显示区 ---
        mid = ttk.Frame(self)
        mid.pack(fill='both', expand=True, padx=4, pady=2)
        self.display = scrolledtext.ScrolledText(
            mid, wrap='none', height=20,
            font=self.DISPLAY_FONT,
            background='#ffffff', foreground='#1e1e1e',
            insertbackground='#000000',
            takefocus=1, highlightthickness=1, highlightbackground='#cccccc'
        )
        self.display.pack(fill='both', expand=True)
        self._init_ansi_tags()
        self.display.configure(state='disabled')
        # 显示区即终端：点一下获得焦点，之后按键直发本通道串口
        self.display.bind('<Button-1>', lambda e: self.display.focus_set())
        self.display.bind('<FocusIn>', self._on_terminal_focus)
        self.display.bind('<FocusOut>', self._on_terminal_focus)
        self.display.bind('<KeyPress>', self._on_terminal_key)

        # --- 发送区 ---
        bot = ttk.Frame(self)
        bot.pack(fill='x', padx=4, pady=(2, 4))
        ttk.Label(bot, text='显示:').pack(side='left')
        mode_combo = ttk.Combobox(bot, textvariable=self.hex_mode, values=['HEX', 'ASCII'],
                                  state='readonly', width=7)
        mode_combo.pack(side='left', padx=(2, 8))
        mode_combo.bind('<<ComboboxSelected>>', self._on_mode_change)
        self.entry = ttk.Entry(bot)
        self.entry.pack(side='left', fill='x', expand=True)
        self.entry.bind('<Return>', lambda e: self._on_send())
        ttk.Button(bot, text='发送', command=self._on_send, width=7).pack(side='left', padx=(4, 2))
        ttk.Button(bot, text='清屏', command=self._clear, width=6).pack(side='left', padx=2)

        # 组合键直发：焦点在本页签内时 Ctrl+字母 → 控制字符经本通道串口发出
        self._bind_ctrl_send(self)

    def refresh_ports(self):
        if list_ports is None:
            self.combo['values'] = []
            return
        ports = [p.device for p in list_ports.comports()]
        self.combo['values'] = ports
        if ports and not self.port_var.get():
            self.port_var.set(ports[0])
        self._update_title()

    def _update_title(self):
        if self.title_cb:
            port = self.port_var.get()
            label = port if port else ('空闲' + self.name[3:])   # COM1 -> 空闲1
            self.title_cb(label)

    def serial_params(self):
        """读取本页签参数，返回 (baudrate, bytesize, parity, stopbits, desc)。"""
        raw = self.baud_var.get().strip()
        try:
            baud = int(raw)
            if baud <= 0:
                raise ValueError
        except ValueError:
            raise ValueError('波特率必须是正整数: %s' % raw)
        bits = self.databits_var.get()
        par = self.parity_var.get()
        stop = self.stopbits_var.get()
        if bits not in DATABITS_MAP or par not in PARITY_MAP or stop not in STOPBITS_MAP:
            raise ValueError('串口参数不完整')
        desc = '%d %s%s%s' % (baud, bits, par, stop)
        return baud, DATABITS_MAP[bits], PARITY_MAP[par], STOPBITS_MAP[stop], desc

    def _on_connect(self):
        if not self.conn_cb:
            return
        try:
            params = self.serial_params()
        except ValueError as e:
            messagebox.showwarning('参数错误', str(e), parent=self)
            return
        self.conn_cb(self.port_var.get(), params)

    def _on_disconnect(self):
        if self.disc_cb:
            self.disc_cb()

    def _bind_ctrl_send(self, widget):
        """递归给页签内所有控件绑定 Ctrl+字母直发（控件级绑定优先于类默认复制/粘贴）。"""
        try:
            widget.bind('<Control-KeyPress>', self._on_ctrl_key)
        except Exception:
            pass
        for child in widget.winfo_children():
            self._bind_ctrl_send(child)

    def _on_ctrl_key(self, event):
        """Ctrl+字母 → ASCII 控制字符（A=0x01…Z=0x1A），经本通道串口发出。"""
        # 用 keysym：Ctrl+C 时 char 是 \x03，keysym 才是 'c'
        key = (event.keysym or '').lower()
        if len(key) != 1 or not ('a' <= key <= 'z'):
            return   # 非 Ctrl+字母交回 Tk 默认处理
        code = ord(key) - ord('a') + 1
        ok, err = self.send_cb(bytes([code]))
        if not ok:
            messagebox.showwarning('发送失败', err, parent=self)
        return 'break'   # 吞掉事件，避免触发后续默认绑定

    def _on_terminal_focus(self, event=None):
        """焦点边框提示：蓝色=显示区已获得焦点，键盘直发中。"""
        try:
            focused = self.display.focus_get() is self.display
            self.display.configure(
                highlightbackground='#4a90d9' if focused else '#cccccc')
        except Exception:
            pass

    def _on_terminal_key(self, event):
        """显示区有焦点时任意按键直发本通道串口。
        不按 event.state 过滤：真实键盘常带 Mod1(8)/NumLock 位，
        用它判断 Alt 会误吞回车/TAB。Ctrl+字母交回独立的
        <Control-KeyPress> 绑定，控制字符(ord<0x20)在此自动跳过。"""
        key = event.keysym or ''
        if key in self.TERMINAL_KEYS:
            data = self.TERMINAL_KEYS[key]
        else:
            ch = event.char or ''
            if len(ch) != 1 or ord(ch) < 0x20:
                return   # 修饰键 / 控制字符（Ctrl+字母）/ 无字符功能键：不发送
            data = ch.encode('utf-8')
        ok, err = self.send_cb(data)
        if not ok:
            messagebox.showwarning('发送失败', err, parent=self)
        return 'break'   # 吞掉，避免 Text 自身处理（如 Tab 切焦点）

    def _on_send(self):
        raw = self.entry.get()
        if not raw:
            return
        try:
            data = bytes.fromhex(raw) if self.hex_mode.get() == 'HEX' else raw.encode('utf-8')
        except ValueError as e:
            messagebox.showerror('输入错误', 'HEX 格式错误: %s' % e, parent=self)
            return
        ok, err = self.send_cb(data)
        if ok:
            self.entry.delete(0, 'end')
        else:
            messagebox.showwarning('发送失败', err, parent=self)

    def _on_mode_change(self, event=None):
        self._ansi_reset()   # 切模式时清掉跨包残留，避免串色
        if self.mode_cb:
            self.mode_cb(self.hex_mode.get())

    def _clear(self):
        self.display.configure(state='normal')
        self.display.delete('1.0', 'end')
        self.display.configure(state='disabled')

    def set_status(self, state, info):
        # 端口已在旁边的下拉框显示，状态栏只留状态文字，避免重复
        if state == 'connected':
            self.status_var.set('已连接')
        elif state == 'reconnecting':
            self.status_var.set('重连中…')
        else:
            self.status_var.set('未连接')

    def _init_ansi_tags(self):
        """建立 ANSI 样式 tag：前景/背景/粗体/下划线各自独立，可叠加。"""
        font = self.DISPLAY_FONT
        self.display.tag_configure('ansi_bold', font=(font[0], font[1], 'bold'))
        self.display.tag_configure('ansi_underline', underline=1)
        for i, color in enumerate(self.ANSI_COLORS):
            self.display.tag_configure('ansi_fg%d' % i, foreground=color)
            self.display.tag_configure('ansi_bg%d' % i, background=color)

    def _ansi_reset(self):
        self.ansi_buf = b''
        self.ansi_state = dict(fg=None, bg=None, bold=False,
                               underline=False, reverse=False)

    @staticmethod
    def _style_tags(style):
        fg, bg, bold, underline = style
        tags = []
        if fg is not None:
            tags.append('ansi_fg%d' % fg)
        if bg is not None:
            tags.append('ansi_bg%d' % bg)
        if bold:
            tags.append('ansi_bold')
        if underline:
            tags.append('ansi_underline')
        return tuple(tags)

    def _flush_ansi_text(self, out, buf):
        if not buf:
            return
        text = buf.decode('utf-8', errors='replace').replace('\r', '')
        if not text:
            return
        st = self.ansi_state
        fg, bg = st['fg'], st['bg']
        if st['reverse']:
            fg, bg = bg, fg
        out.append((text, (fg, bg, st['bold'], st['underline'])))

    def _apply_sgr(self, params):
        nums = [int(p) for p in params.split(b';') if p.isdigit()]
        if not nums:
            nums = [0]
        st = self.ansi_state
        i = 0
        while i < len(nums):
            n = nums[i]
            if n == 0:
                st.update(fg=None, bg=None, bold=False,
                          underline=False, reverse=False)
            elif n == 1:
                st['bold'] = True
            elif n in (21, 22):
                st['bold'] = False
            elif n == 4:
                st['underline'] = True
            elif n == 24:
                st['underline'] = False
            elif n == 7:
                st['reverse'] = True
            elif n == 27:
                st['reverse'] = False
            elif 30 <= n <= 37:
                st['fg'] = n - 30
            elif 90 <= n <= 97:
                st['fg'] = n - 90 + 8
            elif 40 <= n <= 47:
                st['bg'] = n - 40
            elif 100 <= n <= 107:
                st['bg'] = n - 100 + 8
            elif n in (38, 48):
                # 扩展色（256 色 / RGB）：跳过参数，颜色忽略（本工具只用 16 色）
                if i + 1 < len(nums):
                    mode = nums[i + 1]
                    if mode == 5:
                        i += 2
                    elif mode == 2:
                        i += 4
                    else:
                        i += 1
                else:
                    i += 1
            i += 1

    def _parse_ansi(self, data):
        """字节级解析 ANSI SGR，返回 [(文本, (前景,背景,粗体,下划线)), ...]。
        未完成的转义序列留在 self.ansi_buf，下一包接着解析。"""
        raw = self.ansi_buf + data if self.ansi_buf else data
        self.ansi_buf = b''
        out = []
        buf = bytearray()
        state = 'text'      # text / esc / csi
        params = bytearray()
        for b in raw:
            if state == 'text':
                if b == 0x1b:
                    self._flush_ansi_text(out, buf)
                    buf = bytearray()
                    state = 'esc'
                else:
                    buf.append(b)
            elif state == 'esc':
                if b == 0x5b:               # '['
                    state = 'csi'
                    params = bytearray()
                else:
                    state = 'text'          # 非 CSI 转义序列，整段丢弃
            else:  # csi
                if 0x30 <= b <= 0x3f:       # 参数字节 0-9 ; : < = > ?
                    params.append(b)
                elif 0x40 <= b <= 0x7e:     # 最终字节
                    if b == 0x6d:           # 'm' = SGR
                        self._apply_sgr(bytes(params))
                    state = 'text'
                    params = bytearray()
                else:
                    state = 'text'
                    params = bytearray()
        if state == 'csi':
            self.ansi_buf = b'\x1b[' + bytes(params)
        elif state == 'esc':
            self.ansi_buf = b'\x1b'
        else:
            self._flush_ansi_text(out, buf)
        return out

    def queue_data(self, direction, data, when=None):
        now = when if when is not None else datetime.datetime.now()
        ts = now.strftime('%H:%M:%S.%f')[:-3]
        arrow = '<<' if direction == 'RX' else '>>'
        line = [('[%s] %s ' % (ts, arrow), None)]   # 时间戳前缀固定默认色
        if self.hex_mode.get() == 'HEX':
            line.append((' '.join('%02X' % b for b in data), None))
        else:
            line.extend(self._parse_ansi(data))
        self.pending.append(line)

    def flush_display(self):
        if not self.pending:
            return
        self.display.configure(state='normal')
        for line in self.pending:
            for text, style in line:
                if text:
                    self.display.insert('end', text,
                                        self._style_tags(style or (None, None, False, False)))
            self.display.insert('end', '\n')
        self.pending.clear()
        lines = int(self.display.index('end-1c').split('.')[0])
        if lines > MAX_DISPLAY_LINES:
            self.display.delete('1.0', '%d.0' % (lines - MAX_DISPLAY_LINES))
        self.display.configure(state='disabled')
        self.display.see('end')


# ==================== 自动更新（GitHub Releases） ====================
def _ver_key(s):
    """'v1.2' / '1.2.0' / 'V01.03' → 可比较整数元组；末尾 0 视为同版本。"""
    nums = [int(x) for x in re.findall(r'\d+', str(s or ''))]
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    return tuple(nums) if nums else (0,)


def check_update(timeout=15):
    """查询最新 Release。返回 dict(tag,url,size,notes,newer)；newer=远端版本>本地。"""
    req = urllib.request.Request(UPDATE_API, headers={
        'User-Agent': 'SerialDebugger/%s' % VERSION,
        'Accept': 'application/vnd.github+json',
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode('utf-8'))
    assets = data.get('assets') or []
    exes = [a for a in assets if str(a.get('name', '')).lower().endswith('.exe')]
    if not exes:
        raise ValueError('最新 Release 里没有 .exe 附件。')
    exes.sort(key=lambda a: ('serialdebugger' not in str(a.get('name', '')).lower(),
                             str(a.get('name', ''))))
    a = exes[0]
    tag = str(data.get('tag_name') or '')
    return dict(tag=tag, name=a.get('name', ''), url=a['browser_download_url'],
                size=int(a.get('size') or 0),
                notes=str(data.get('body') or '')[:400],
                newer=_ver_key(tag) > _ver_key(VERSION))


def _valid_exe(path, expect_size):
    """校验 PE(MZ 头) + 大小，防止镜像返回错误页被当成新版本。"""
    if not os.path.isfile(path):
        return False
    if expect_size and os.path.getsize(path) != expect_size:
        return False
    try:
        with open(path, 'rb') as f:
            return f.read(2) == b'MZ'
    except OSError:
        return False


def download_update(url, dest, progress=None, timeout=60, expect_size=0, status=None):
    """多源下载：国内镜像依次尝试，最后回退 GitHub 原地址。
    progress(done,total)；status(msg) 显示当前源。每源下到 .part 并校验，失败自动切换。"""
    tmp = dest + '.part'
    urls = [(m + url, m.rstrip('/')) for m in UPDATE_MIRRORS]
    urls.append((url, 'GitHub'))
    last_err = None
    for u, label in urls:
        if status:
            status('正在从 %s 下载…' % label)
        if progress:
            progress(0, expect_size)
        try:
            req = urllib.request.Request(u, headers={
                'User-Agent': 'SerialDebugger/%s' % VERSION})
            with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, 'wb') as f:
                total = int(r.headers.get('Content-Length') or 0) or expect_size
                done = 0
                while True:
                    chunk = r.read(64 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, total)
            if not _valid_exe(tmp, expect_size):
                raise ValueError('下载内容不是有效的 exe（镜像可能返回错误页或旧文件）')
            os.replace(tmp, dest)
            if status:
                status('下载完成（来源：%s）' % label)
            return done
        except Exception as e:
            last_err = e
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
    raise RuntimeError('所有下载源均失败，最后一次错误：%s' % last_err)


def _write_update_bat(exe_path, new_path, pid, version=None):
    """自替换脚本：等旧 exe 可独占 → 移为历史备份 → 新 exe 就位 → 重启 → 删自身。
    用 `move OLD->BAK` 成功与否判断进程真退出（运行中的 exe 无法 move）。
    失败写日志到 temp 并删自身，绝不 pause（本 bat 后台启动，pause 会永久挂起）。"""
    ver = version or VERSION
    tmpdir = tempfile.gettempdir()
    bat = os.path.join(tmpdir, '_serialdebugger_update_%d.bat' % pid)
    exe_dir = os.path.dirname(exe_path).replace('\\', '/')
    log = '%s/serialdebugger_update_error.log' % tmpdir.replace('\\', '/')
    lines = [
        '@echo off',
        'set "OLD=%s"' % exe_path,
        'set "NEW=%s"' % new_path,
        'set "BASE=%s/SerialDebugger.v%s.exe.bak"' % (exe_dir, ver),
        'set "LOG=%s"' % log,
        'set "BAK=%BASE%"',
        'if not exist "%BAK%" goto wait',
        'set /a N=0',
        ':next',
        'set /a N+=1',
        'set "BAK=%BASE%.%N%"',
        'if exist "%BAK%" if %N% LSS 99 goto next',
        ':wait',
        'set /a TRY=0',
        ':waitloop',
        'move /Y "%OLD%" "%BAK%" >nul 2>nul',
        'if not errorlevel 1 goto install',
        'set /a TRY+=1',
        'if %TRY% GTR 90 goto giveup',
        'ping -n 2 127.0.0.1 >nul',
        'goto waitloop',
        ':install',
        'move /Y "%NEW%" "%OLD%" >nul 2>nul',
        'if not errorlevel 1 goto done',
        'move /Y "%BAK%" "%OLD%" >nul 2>nul',
        'echo move NEW to OLD failed, rolled back at %DATE% %TIME% > "%LOG%"',
        'del "%~f0"',
        'exit /b 1',
        ':done',
        'start "" "%OLD%"',
        'del "%~f0"',
        'exit /b 0',
        ':giveup',
        'echo old exe still locked after timeout at %DATE% %TIME% > "%LOG%"',
        'del "%~f0"',
        'exit /b 1',
    ]
    with open(bat, 'w', encoding='ascii', newline='\r\n') as f:
        f.write('\r\n'.join(lines) + '\r\n')
    return bat


def apply_update(new_path):
    """启动自替换脚本并关闭当前进程。源码模式不支持，抛异常。"""
    if not getattr(sys, 'frozen', False):
        raise ValueError('源码运行模式不支持自动替换自身，请用打包后的 exe 更新。')
    exe = os.path.abspath(sys.executable)
    bat = _write_update_bat(exe, os.path.abspath(new_path), os.getpid(), VERSION)
    subprocess.Popen(['cmd', '/c', bat],
                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    return bat


# ==================== 主程序 ====================
class App:
    def __init__(self, root):
        self.root = root
        self.root.title('串口调试助手  |  多通道  |  参数按页签设置')
        self.root.geometry('1320x760')
        # 窗口标题栏图标（源码运行取脚本目录，打包后取 _MEIPASS）
        try:
            base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
            ico = os.path.join(base, 'serial_icon.ico')
            if os.path.exists(ico):
                self.root.iconbitmap(ico)
        except Exception:
            pass
        self.q = queue.Queue()
        self.log_mgr = LogManager(LOG_DIR)
        # 运行日志的异常/告警回显：走队列送到 UI 线程，避免跨线程操作 tkinter
        RUNTIME.sink = lambda text: self.q.put(('sys', '[运行日志] ' + text))
        self.serials = []   # 通道按需创建，无数量上限；槽位 = 列表下标
        self.views = {}
        self.tab_views = []   # 当前显示的页签（由「添加选项卡」手动控制）
        self.ports = []       # 最近一次扫描到的可用 COM 列表（供添加/下拉用）
        self.sys_lines = []
        self._updating = False
        self._build_ui()
        self.root.protocol('WM_DELETE_WINDOW', self._on_close)
        self.root.after(UI_POLL_MS, self._poll)

    def _build_ui(self):
        # 顶部全局栏
        bar = ttk.Frame(self.root)
        bar.pack(fill='x', padx=6, pady=6)
        ttk.Button(bar, text='刷新串口', command=self._refresh_all_ports, width=10).pack(side='left')
        self.info_var = tk.StringVar()
        ttk.Label(bar, textvariable=self.info_var).pack(side='left')
        if serial is None:
            ttk.Label(bar, text='[未安装 pyserial]', foreground='red').pack(side='left')
        # 右侧按钮：side='right' 先 pack 的更靠右，所以检查更新放第一个 → 最右。
        # 检查更新（最右，紧挨窗口边缘）
        self.btn_update = ttk.Button(bar, text='检查更新', command=self.on_update, width=10)
        self.btn_update.pack(side='right', padx=(2, 2))
        # 版本记录（紧挨检查更新左侧）
        ttk.Button(bar, text='版本记录', command=self.on_version_history, width=10).pack(
            side='right', padx=2)
        # 手动增删选项卡（页签的增减只由这两个按钮控制）
        ttk.Button(bar, text='删除选项卡', command=self._remove_tab, width=12).pack(side='right', padx=2)
        ttk.Button(bar, text='添加选项卡', command=self._add_tab, width=12).pack(side='right', padx=(4, 2))
        # 更新进度条：平时高度占位很小
        self.pb = ttk.Progressbar(self.root, orient='horizontal', mode='determinate', maximum=100)

        # 页签：启动为空，由「添加选项卡」逐个建立
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill='both', expand=True, padx=6, pady=(0, 6))
        self._refresh_ports()

        # 底部系统消息
        self.sys_text = scrolledtext.ScrolledText(
            self.root, height=4, wrap='none', font=('Consolas', 9), background='#f5f5f5')
        self.sys_text.pack(fill='x', padx=6, pady=(0, 6))
        self.sys_text.configure(state='disabled')

    def _serial_connect(self, ch, port, params):
        if not port:
            messagebox.showwarning('提示', '请先选择串口号', parent=self.root)
            return
        baud, bits, par, stop, desc = params
        ch.set_serial_params(baud, bits, par, stop, desc)
        ok, err = ch.start(port)
        if not ok:
            messagebox.showerror('连接失败', err, parent=self.root)

    def _refresh_ports(self):
        """只刷新可用 COM 列表与各页签下拉框，不自动增删页签。"""
        self.ports = [p.device for p in list_ports.comports()] if list_ports else []
        for v in self.tab_views:
            v.combo['values'] = self.ports
        self.info_var.set('  扫描到 %d 个串口  |  %d 个选项卡  |  参数按页签设置' %
                          (len(self.ports), len(self.tab_views)))

    def _add_tab(self):
        """手动添加一个选项卡，自动选一个未被其它页签占用的可用 COM。通道按需创建，无数量上限。"""
        used_ports = {v.port_var.get() for v in self.tab_views}
        free = [p for p in self.ports if p not in used_ports]
        if not free:
            messagebox.showwarning('添加选项卡',
                                   self.ports and '可用串口都已被选项卡占用' or '未扫描到可用串口',
                                   parent=self.root)
            return
        port = free[0]
        # 复用空闲槽位，没有则新建一个通道（槽位 = self.serials 下标）
        used_slots = {v.slot for v in self.tab_views}
        slot = next((i for i in range(len(self.serials)) if i not in used_slots), None)
        if slot is None:
            slot = len(self.serials)
            self.serials.append(SerialChannel(slot, self.q, self.log_mgr))
        ch = self.serials[slot]
        v = ChannelView(
            self.nb, ch.name, self.q,
            send_cb=lambda data, c=ch: c.send(data),
            conn_cb=lambda p, params, c=ch: self._serial_connect(c, p, params),
            disc_cb=lambda c=ch: c.stop(),
            mode_cb=lambda mode, c=ch: c.set_fmt_mode(mode),
        )
        v.slot = slot
        ch.set_fmt_mode(v.hex_mode.get())
        v.combo['values'] = self.ports
        v.port_var.set(port)
        self.nb.add(v, text=port)
        v.title_cb = lambda text, w=v: self.nb.tab(w, text=text)
        self.views[ch.name] = v
        self.tab_views.append(v)
        self.nb.select(v)
        self.info_var.set('  扫描到 %d 个串口  |  %d 个选项卡  |  参数按页签设置' %
                          (len(self.ports), len(self.tab_views)))
        RUNTIME.info('添加选项卡 %s（%s）' % (ch.name, port))

    def _remove_tab(self):
        """手动删除当前选中的选项卡：断开串口、移除页签。"""
        sel = self.nb.select()
        if not sel:
            messagebox.showinfo('提示', '当前没有选项卡可删除', parent=self.root)
            return
        view = next((v for v in self.tab_views if str(v) == str(sel)), None)
        if view is None:
            return
        port = view.port_var.get()
        slot = getattr(view, 'slot', -1)
        if slot < 0 or slot >= len(self.serials):
            return
        self.serials[slot].stop()
        self.nb.forget(view)
        self.views.pop(self.serials[slot].name, None)
        self.tab_views = [v for v in self.tab_views if v is not view]
        if self.tab_views:
            self.nb.select(self.tab_views[0])
        self.info_var.set('  扫描到 %d 个串口  |  %d 个选项卡  |  参数按页签设置' %
                          (len(self.ports), len(self.tab_views)))
        RUNTIME.info('删除选项卡 %s（%s）' % (self.serials[slot].name, port))

    def _refresh_all_ports(self):
        try:
            self._refresh_ports()
        except Exception:
            RUNTIME.error('刷新串口列表异常')

    def _poll(self):
        # 关键：无论处理过程出什么异常，都要重新调度下一次 _poll，
        # 否则 after 链断裂 → UI 彻底停止刷新（表现为卡死）。
        try:
            self._poll_once()
        except Exception:
            RUNTIME.error('UI 轮询异常（已跳过本轮，继续调度）')
        finally:
            self.root.after(UI_POLL_MS, self._poll)

    def _poll_once(self):
        dirty = set()
        sys_dirty = False
        qsize_before = self.q.qsize()
        for _ in range(500):
            try:
                msg = self.q.get_nowait()
            except queue.Empty:
                break
            kind = msg[0]
            if kind == 'data':
                _, name, direction, data, when = msg
                v = self.views.get(name)
                if v:
                    v.queue_data(direction, data, when)
                    dirty.add(name)
            elif kind == 'status':
                _, name, state, info = msg
                v = self.views.get(name)
                if v:
                    v.set_status(state, info)
            elif kind == 'sys':
                self.sys_lines.append('%s %s' % (
                    datetime.datetime.now().strftime('%H:%M:%S'), msg[1]))
                sys_dirty = True
            elif kind == 'update_ck':
                self._apply_update_ck(msg[1])
            elif kind == 'update_status':
                self._dl_source = msg[1]
                self.info_var.set(msg[1])
            elif kind == 'update_prog':
                done, total = msg[1], msg[2]
                self.pb.configure(maximum=max(1, total or 100))
                self.pb['value'] = done
                self.info_var.set('%s — %.1f / %.1f MB' % (
                    getattr(self, '_dl_source', ''), done / 1048576.0,
                    (total or done) / 1048576.0))
            elif kind == 'update_dl_done':
                self._apply_update_done(msg[1], msg[2])
            elif kind == 'update_err':
                self._apply_update_err(msg[1])
        # 队列积压告警（超过阈值说明 UI 处理跟不上接收速度）。限流：10 秒最多一条。
        if qsize_before > 2000:
            now_ts = time.monotonic()
            if now_ts - getattr(self, '_last_backlog_warn', 0) >= 10:
                self._last_backlog_warn = now_ts
                RUNTIME.warn('UI 队列积压 %d 条，UI 处理可能跟不上' % qsize_before)
        for name in dirty:
            v = self.views.get(name)
            if v:
                try:
                    v.flush_display()
                except Exception:
                    RUNTIME.error('%s 刷新显示异常' % name)
        if sys_dirty:
            self.sys_text.configure(state='normal')
            for line in self.sys_lines:
                self.sys_text.insert('end', line + '\n')
            self.sys_lines.clear()
            self.sys_text.configure(state='disabled')
            self.sys_text.see('end')

    # ---- 自动更新 ----
    def on_version_history(self):
        """弹窗显示版本记录。"""
        text = (
            'SerialDebugger 版本记录\n'
            '────────────────────────\n'
            'V1.0.0  当前版本\n'
            '  · 多串口同时监控，通道数量不限\n'
            '  · 串口参数按页签独立设置：波特率(最高3M)/数据位/\n'
            '    校验/停止位，默认 115200 8N1\n'
            '  · 顶部按钮手动添加/删除选项卡，刷新只更新串口列表\n'
            '  · 显示区终端式按键直发：回车/TAB/字母/方向键/F键，\n'
            '    Ctrl+字母发控制字符(0x01~0x1A)\n'
            '  · ASCII 模式自动解析 ANSI 颜色，HEX 模式显示原始字节\n'
            '  · 每通道每小时一个日志文件，ASCII/HEX 随显示模式\n'
            '  · 检查更新：GitHub Releases 多镜像下载 + 自替换重启\n'
        )
        messagebox.showinfo('版本记录', text, parent=self.root)

    def _pb_show(self, indeterminate=False):
        self.pb.stop()
        self.pb.configure(mode='indeterminate' if indeterminate else 'determinate', maximum=100)
        self.pb['value'] = 0
        if not self.pb.winfo_ismapped():
            self.pb.pack(fill='x', padx=6, pady=(0, 2), before=self.nb)
        if indeterminate:
            self.pb.start(12)

    def _pb_hide(self):
        self.pb.stop()
        self.pb.configure(mode='determinate', maximum=100)
        self.pb['value'] = 0
        if self.pb.winfo_ismapped():
            self.pb.pack_forget()

    def on_update(self):
        if getattr(self, '_updating', False):
            return
        self._updating = True
        self._dl_source = ''
        self.btn_update.configure(state='disabled')
        self.info_var.set('正在检查更新…（GitHub Releases，超时 15 秒）')
        self._pb_show(indeterminate=True)
        threading.Thread(target=self._update_worker, daemon=True).start()

    def _update_worker(self):
        try:
            info = check_update()
            self.q.put(('update_ck', info))
        except urllib.error.HTTPError as e:
            self.q.put(('update_err',
                        '检查失败：GitHub 返回 HTTP %s。若该仓库还没有 Release，先按发布步骤建一个。' % e.code))
        except Exception as e:
            self.q.put(('update_err', '检查更新失败：%s' % e))

    def _dl_worker(self, url, path, size=0):
        def cb(done, total):
            self.q.put(('update_prog', done, total))

        def st(msg):
            self.q.put(('update_status', msg))

        try:
            n = download_update(url, path, cb, expect_size=size, status=st)
            self.q.put(('update_dl_done', path, n))
        except Exception as e:
            self.q.put(('update_err', '下载失败：%s' % e))

    def _apply_update_ck(self, info):
        if not info['newer']:
            self._pb_hide()
            self._updating = False
            self.btn_update.configure(state='normal')
            self.info_var.set('已是最新版本 v%s（远端 %s）。' % (VERSION, info['tag']))
            return
        mb = '发现新版本 %s（当前 v%s），是否下载并更新？\n\n附件：%s（%.1f MB）' % (
            info['tag'], VERSION, info['name'], info['size'] / 1048576.0)
        if info['notes']:
            mb += '\n\n更新说明：\n%s' % info['notes']
        # 源码模式：下载可以，但无法自替换自身，提前明确告知
        if not getattr(sys, 'frozen', False):
            mb += '\n\n[注意] 当前为源码运行（run_serial.bat），下载后无法自动替换自身，需手动替换。'
        if not messagebox.askyesno('检查更新', mb, parent=self.root):
            self._pb_hide()
            self._updating = False
            self.btn_update.configure(state='normal')
            self.info_var.set('已取消更新。')
            return
        self._pb_show(indeterminate=False)
        self.info_var.set('正在下载 %s…' % info['name'])
        dest = os.path.join(APP_DIR, '%s.update.exe' % info['name'])
        threading.Thread(target=self._dl_worker,
                         args=(info['url'], dest, info['size']), daemon=True).start()

    def _apply_update_done(self, path, n):
        self._pb_hide()
        try:
            apply_update(path)
        except Exception as e:
            self._updating = False
            self.btn_update.configure(state='normal')
            messagebox.showinfo('更新包已下载',
                                '%s\n\n新程序已下载到：\n%s\n\n关闭当前程序后，用它替换 SerialDebugger.exe 即可。'
                                % (e, path), parent=self.root)
            self.info_var.set('下载完成，需手动替换（源码模式）。')
            return
        self.info_var.set('更新包已就绪，软件即将重启…')
        self.after(500, self.root.destroy)

    def _apply_update_err(self, msg):
        self._pb_hide()
        self._updating = False
        self.btn_update.configure(state='normal')
        self.info_var.set(msg)
        messagebox.showerror('检查更新', msg, parent=self.root)

    def _on_close(self):
        if not messagebox.askokcancel('退出', '退出将断开所有串口，日志已自动保存。继续？'):
            return
        RUNTIME.info('程序退出：断开所有串口')
        for ch in self.serials:
            try:
                ch.stop()
            except Exception:
                RUNTIME.error('退出时断开串口失败')
        try:
            self.log_mgr.shutdown()
        except Exception:
            RUNTIME.error('退出时关闭日志失败')
        RUNTIME.info('===== 程序退出 =====')
        RUNTIME.close()
        self.root.destroy()


if __name__ == '__main__':
    _install_excepthooks()
    ok, _mutex = _acquire_single_instance()
    if not ok:
        # 已有实例在跑：先记日志再提示，避免两个进程抢占同一串口
        RUNTIME.warn('检测到已有实例，本次启动已退出')
        RUNTIME.close()
        try:
            r = tk.Tk()
            r.withdraw()
            messagebox.showwarning('串口调试助手',
                                   '程序已经在运行中，请勿重复启动。')
            r.destroy()
        except Exception:
            pass
        sys.exit(0)
    RUNTIME.info('===== 程序启动 %s =====' % datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    try:
        root = tk.Tk()
        App(root)
        root.mainloop()
    except Exception:
        RUNTIME.error('主循环异常退出')
    finally:
        RUNTIME.close()
