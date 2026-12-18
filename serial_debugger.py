# -*- coding: utf-8 -*-
"""
串口调试助手
========================================
- 8 路串口同时监控，固定 115200 8N1
- 每个通道下拉选择 COM 口，独立线程收发
- 日志：每通道每小时一个文件，缓冲写入 + 每秒 flush
       路径 = logs/20261207/14/COM3_20261207_14.log（按日期/小时分目录）
       格式 = [YYYY/M/D HH:MM:SS.mmm] 内容；内容随显示模式：ASCII 写文本、HEX 写十六进制
- UI   ：tkinter（标准库），无网络/socket 代码

依赖：pip install pyserial
运行：python serial_debugger.py
"""

import os
import sys
import threading
import queue
import time
import datetime
import traceback
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk, messagebox, scrolledtext

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    serial = None
    list_ports = None

# ==================== 配置 ====================
VERSION = '1.0.0'

# 程序所在目录：打包后取 exe 所在目录，源码运行取脚本目录。
# 日志目录基于它做绝对路径，避免 cwd 不同导致日志写丢。
if getattr(sys, 'frozen', False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))

MAX_SERIAL_CH     = 8
SERIAL_BAUDRATE   = 115200
SERIAL_BYTESIZE   = serial.EIGHTBITS if serial else 8
SERIAL_PARITY     = serial.PARITY_NONE if serial else 'N'
SERIAL_STOPBITS   = serial.STOPBITS_ONE if serial else 1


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
    """单路串口：115200 8N1，独立线程读，日志名 = COM 号"""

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

    def set_fmt_mode(self, mode):
        self.fmt_mode = mode

    def is_running(self):
        return self.ser is not None and self.ser.is_open

    def _open_serial(self, port):
        """打开串口，返回 (serial对象, 错误信息)。start 与重连共用。"""
        try:
            s = serial.Serial(
                port=port,
                baudrate=SERIAL_BAUDRATE,
                bytesize=SERIAL_BYTESIZE,
                parity=SERIAL_PARITY,
                stopbits=SERIAL_STOPBITS,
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
        RUNTIME.info('%s 已连接(115200 8N1)' % port)
        self.ui_q.put(('status', self.name, 'connected', port))
        self.ui_q.put(('sys', '%s 已连接（115200 8N1），日志 %s' % (port, port)))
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

        # --- 顶部控制栏 ---
        top = ttk.Frame(self)
        top.pack(fill='x', padx=4, pady=(4, 2))
        ttk.Label(top, text='状态:', width=6).pack(side='left')
        ttk.Label(top, textvariable=self.status_var, foreground='#888888').pack(side='left')
        ttk.Label(top, text='  端口:', width=7).pack(side='left')
        self.combo = ttk.Combobox(top, textvariable=self.port_var, state='readonly', width=14)
        self.combo.pack(side='left')
        self.combo.bind('<<ComboboxSelected>>', lambda e: self._update_title())
        ttk.Button(top, text='连接', command=self._on_connect, width=7).pack(side='left', padx=(6, 2))
        ttk.Button(top, text='断开', command=self._on_disconnect, width=7).pack(side='left', padx=2)
        self.refresh_ports()

        # --- 显示区 ---
        mid = ttk.Frame(self)
        mid.pack(fill='both', expand=True, padx=4, pady=2)
        self.display = scrolledtext.ScrolledText(
            mid, wrap='none', height=20,
            font=('Consolas', 10) if sys.platform == 'win32' else ('Courier New', 10),
            background='#ffffff', foreground='#1e1e1e',
            insertbackground='#000000'
        )
        self.display.pack(fill='both', expand=True)
        self.display.configure(state='disabled')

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

    def _on_connect(self):
        if self.conn_cb:
            self.conn_cb(self.port_var.get())

    def _on_disconnect(self):
        if self.disc_cb:
            self.disc_cb()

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
        if self.mode_cb:
            self.mode_cb(self.hex_mode.get())

    def _clear(self):
        self.display.configure(state='normal')
        self.display.delete('1.0', 'end')
        self.display.configure(state='disabled')

    def set_status(self, state, info):
        if state == 'connected':
            self.status_var.set('已连接  %s' % info)
        elif state == 'reconnecting':
            self.status_var.set('重连中…  %s' % info)
        else:
            self.status_var.set('未连接')

    def queue_data(self, direction, data, when=None):
        if self.hex_mode.get() == 'HEX':
            s = ' '.join('%02X' % b for b in data)
        else:
            s = data.decode('utf-8', errors='replace').replace('\r', '')
        arrow = '<<' if direction == 'RX' else '>>'
        now = when if when is not None else datetime.datetime.now()
        ts = now.strftime('%H:%M:%S.%f')[:-3]
        self.pending.append('[%s] %s %s' % (ts, arrow, s))

    def flush_display(self):
        if not self.pending:
            return
        text = '\n'.join(self.pending) + '\n'
        self.pending.clear()
        self.display.configure(state='normal')
        self.display.insert('end', text)
        lines = int(self.display.index('end-1c').split('.')[0])
        if lines > MAX_DISPLAY_LINES:
            self.display.delete('1.0', '%d.0' % (lines - MAX_DISPLAY_LINES))
        self.display.configure(state='disabled')
        self.display.see('end')


# ==================== 主程序 ====================
class App:
    def __init__(self, root):
        self.root = root
        self.root.title('串口调试助手  |  COM x8  |  115200 8N1')
        self.root.geometry('1000x760')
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
        self.serials = [SerialChannel(i, self.q, self.log_mgr) for i in range(MAX_SERIAL_CH)]
        self.views = {}
        self.tab_views = []   # 当前显示的页签（按扫描顺序），空闲通道不建页签
        self.tab_close_btns = {}   # view -> 该页签标签右端的 × 按钮
        self.sys_lines = []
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

        # 页签：只显示真实扫描到的 COM 口，空闲通道不建页签
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill='both', expand=True, padx=6, pady=(0, 6))
        self.nb.bind('<Configure>', lambda e: self._layout_tab_close_btns())
        self._sync_ports()

        # 底部系统消息
        self.sys_text = scrolledtext.ScrolledText(
            self.root, height=4, wrap='none', font=('Consolas', 9), background='#f5f5f5')
        self.sys_text.pack(fill='x', padx=6, pady=(0, 6))
        self.sys_text.configure(state='disabled')

    def _serial_connect(self, ch, port):
        if not port:
            messagebox.showwarning('提示', '请先选择串口号', parent=self.root)
            return
        ok, err = ch.start(port)
        if not ok:
            messagebox.showerror('连接失败', err, parent=self.root)

    def _sync_ports(self):
        """按真实扫描结果增删页签：只显示存在的 COM 口，最多 8 个。

        页签与通道 slot 固定绑定：关闭中间页签后，其余页签仍连着原通道，
        不会错位。关闭只是移除页签，刷新会按真实扫描结果重新扫出。
        """
        ports = [p.device for p in list_ports.comports()] if list_ports else []
        ports = ports[:MAX_SERIAL_CH]

        alive = {v.slot: v for v in self.tab_views}
        wanted = set(ports)

        # 端口已消失的：停通道、移除页签
        for slot, v in list(alive.items()):
            if v.port_var.get() not in wanted:
                self.serials[slot].stop()
                self.nb.forget(v)
                self.views.pop(self.serials[slot].name, None)
                del alive[slot]

        new_views = []
        for port in ports:
            # 先按端口名复用已有页签，保住 slot 与数据流的绑定
            hit = [s for s, v in alive.items() if v.port_var.get() == port]
            if hit:
                slot = hit[0]
                v = alive.pop(slot)
            else:
                used = set(alive) | {vv.slot for vv in new_views}
                slot = next((i for i in range(MAX_SERIAL_CH) if i not in used), None)
                if slot is None:
                    break
                ch = self.serials[slot]
                v = ChannelView(
                    self.nb, ch.name, self.q,
                    send_cb=lambda data, c=ch: c.send(data),
                    conn_cb=lambda port, c=ch: self._serial_connect(c, port),
                    disc_cb=lambda c=ch: c.stop(),
                    mode_cb=lambda mode, c=ch: c.set_fmt_mode(mode),
                )
                v.slot = slot
                ch.set_fmt_mode(v.hex_mode.get())
                self.nb.add(v, text=port + '    ')   # 末尾留空给 × 按钮
                v.title_cb = lambda text, w=v: self.nb.tab(w, text=text + '    ')
                self.views[ch.name] = v
            v.combo['values'] = ports
            v.port_var.set(port)
            v._update_title()
            new_views.append(v)

        self.tab_views = new_views
        self.info_var.set('  扫描到 %d 个串口，115200 8N1' % len(ports))
        self.root.after_idle(self._layout_tab_close_btns)

    def _layout_tab_close_btns(self):
        """在每个页签标签右端放一个小 ×（ttk.Notebook 无原生关闭按钮）。"""
        for b in self.tab_close_btns.values():
            b.destroy()
        self.tab_close_btns.clear()

        font = tkfont.Font(font='TkDefaultFont')
        x = 2   # notebook 左侧内边距
        for v in self.tab_views:
            text = self.nb.tab(v, 'text')
            w = font.measure(text) + 14   # 标签宽 = 文本 + 左右 padding
            btn = tk.Button(
                self.nb, text='×', width=2, font=('Consolas', 9, 'bold'),
                foreground='#c62828', activeforeground='#ffffff',
                activebackground='#c62828', relief='flat', bd=0,
                command=lambda vv=v: self._close_tab(vv))
            btn.place(x=x + w - 17, y=3)
            btn.bind('<Enter>', lambda e, b=btn: b.configure(bg='#ffebee'))
            btn.bind('<Leave>', lambda e, b=btn: b.configure(bg='#f0f0f0'))
            self.tab_close_btns[v] = btn
            x += w

    def _close_tab(self, view):
        """关闭指定工作选项卡：断开串口、移除页签。刷新可重新扫出。"""
        if view not in self.tab_views:
            return
        port = view.port_var.get()
        slot = getattr(view, 'slot', -1)
        if slot < 0 or slot >= len(self.serials):
            return
        self.serials[slot].stop()
        self.tab_close_btns.pop(view, None)
        self.nb.forget(view)
        self.views.pop(self.serials[slot].name, None)
        self.tab_views = [v for v in self.tab_views if v is not view]
        if self.tab_views:
            self.nb.select(self.tab_views[0])
        self._layout_tab_close_btns()
        self.info_var.set('  已关闭 %s 选项卡，剩余 %d 个（刷新可重新扫出）' %
                          (port or self.serials[slot].name, len(self.tab_views)))

    def _refresh_all_ports(self):
        try:
            self._sync_ports()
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
