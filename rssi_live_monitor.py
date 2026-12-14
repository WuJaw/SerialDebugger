# -*- coding: utf-8 -*-
"""
三端 RSSI 实时监视面板（每端按设备独立计算）
================================================================
固定读取日志目录（默认 logs/20261211），实时扫描按小时分目录的串口日志。
对 COM5 / COM19 / COM21 三端，**每端内部再按设备ID(byte0~3 共4字节)分组**，
每台设备各自维护最近 N 包的 RSSI 并独立算中位值。

界面：一个整体窗口，内含 3列2行 共 6 个卡片（每卡片内容尺寸与独立小窗一致）。
      每端两个卡片默认固定监视 55 20 03 57 和 53 01 16 51 两台设备。
      每个卡片显示：设备ID + 最近 N 包中位值 + 等级 + 信号条 + 最新时间。

日志行格式（兼容有无 "ble rcv:" 前缀）：
    [2026/12/11 10:00:00.065] ble rcv: 34 00 02 51 6A 00 00 00 00 BF

帧结构（10 字节）：
    byte0~3 = 设备 ID（4 字节）
    byte9   = RSSI，有符号补码 dBm = byte9 - 256

用法：
    python rssi_live_monitor.py                              # 启动 6 个置顶小窗（默认固定两台设备）
    python rssi_live_monitor.py --once                       # 终端打印一次三端各设备中位值
    python rssi_live_monitor.py --window 20                  # 每设备取最近 20 包
    python rssi_live_monitor.py --interval 300               # 刷新 300ms
    python rssi_live_monitor.py --labels "55 20 03 57" "53 01 16 51"  # 自定义固定设备(按窗序分配)
    python rssi_live_monitor.py --auto                       # 不固定，每端自动选信号最强的2台
    python rssi_live_monitor.py --no-topmost                 # 取消置顶
    python rssi_live_monitor.py --dir <目录> --com COM5 COM19 COM21

仅依赖标准库 + tkinter。
"""

import os
import re
import glob
import time
import argparse
import datetime
import collections

try:
    import tkinter as tk
except ImportError:
    tk = None

# ==================== 固定配置 ====================
DEFAULT_LOG_DIR = r"C:\Users\mi\Desktop\2026-12-07-10-06-00\2026-12-07-10-06-00\logs\20261211"
DEFAULT_COMS = ["COM5", "COM19", "COM21"]
DEFAULT_LABELS = [0x55200357, 0x53011651]   # 默认固定监视的两台设备（前4字节）
WINDOW_SIZE = 10          # 每台设备最近 N 包
REFRESH_MS = 500          # 刷新间隔(ms)
PER_COM = 2               # 每端窗口数（3端 x 2 = 6）

IDX_RSSI = 9

LINE_RE = re.compile(
    r'^\[([^\]]+)\]\s*(?:ble rcv:|ble recv:|RX|TX)?\s*((?:[0-9A-Fa-f]{2}\s+)*[0-9A-Fa-f]{2})\s*$'
)
COM_RE = re.compile(r'^(COM\d+)_', re.I)


def raw_to_dbm(raw):
    return raw - 256 if raw >= 128 else raw


def parse_line(line):
    """解析一行为 (设备ID32位, dbm, 时间文本)；失败返回 None。"""
    try:
        s = line.decode('utf-8', errors='replace').strip()
    except Exception:
        return None
    m = LINE_RE.match(s)
    if not m:
        return None
    try:
        raw = bytes.fromhex(m.group(2))
    except Exception:
        return None
    if len(raw) <= IDX_RSSI:
        return None
    tag = (raw[0] << 24) | (raw[1] << 16) | (raw[2] << 8) | raw[3]
    return tag, raw_to_dbm(raw[IDX_RSSI]), m.group(1)


def fmt_tag(tag):
    """32位设备ID -> '55 20 03 57'。"""
    return '%02X %02X %02X %02X' % ((tag >> 24) & 0xFF, (tag >> 16) & 0xFF,
                                    (tag >> 8) & 0xFF, tag & 0xFF)


def median_of(vals):
    n = len(vals)
    if n == 0:
        return None
    if n % 2:
        return float(vals[n // 2])
    return (vals[n // 2 - 1] + vals[n // 2]) / 2.0


def grade_of(dbm):
    if dbm is None:
        return '—', '#9aa0a6'
    if dbm >= -60:
        return '强', '#1a7f37'
    if dbm >= -75:
        return '良', '#1976d2'
    if dbm >= -90:
        return '中', '#e69100'
    return '弱', '#d32f2f'


def short_time(t):
    if not t:
        return '-'
    parts = t.split(' ')
    return parts[-1] if len(parts) > 1 else t


def parse_label(s):
    """接受 '55 20 03 57' / 0x55200357 / 55200357 / 0x57 形式。"""
    toks = s.strip().split()
    if len(toks) == 4:
        try:
            b = [int(t, 16) for t in toks]
            return (b[0] << 24) | (b[1] << 16) | (b[2] << 8) | b[3]
        except ValueError:
            return None
    s = s.strip().lower().replace(' ', '')
    try:
        return int(s, 16) if s.startswith('0x') else int(s, 10)
    except ValueError:
        return None


def scan_latest_files(root):
    """扫描日志根目录，返回 {COM名: 最新mtime日志文件}。"""
    found = {}
    for path in glob.glob(os.path.join(root, '*', 'COM*.log')):
        try:
            m = COM_RE.match(os.path.basename(path))
            if not m:
                continue
            com = m.group(1).upper()
            cur = found.get(com)
            if cur is None or os.path.getmtime(path) > os.path.getmtime(cur):
                found[com] = path
        except OSError:
            continue
    return found


class LiveChannel:
    """单端通道：增量跟随最新日志，按设备ID独立维护最近 N 包 RSSI。"""

    def __init__(self, com, window_size):
        self.com = com
        self.window_size = window_size
        self.by_tag = collections.defaultdict(lambda: collections.deque(maxlen=window_size))
        self.tag_time = {}
        self.path = None
        self.offset = 0
        self.tail = b''
        self.status = '等待数据'

    def reset(self):
        self.by_tag.clear()
        self.tag_time.clear()
        self.path = None
        self.offset = 0
        self.tail = b''
        self.status = '等待数据'

    def _feed(self, line):
        r = parse_line(line)
        if r is None:
            return
        tag, dbm, when = r
        self.by_tag[tag].append(dbm)
        self.tag_time[tag] = when

    def _load_initial_tail(self, path):
        size = os.path.getsize(path)
        with open(path, 'rb') as f:
            f.seek(max(0, size - 256 * 1024))
            data = f.read()
        for line in data.split(b'\n'):
            self._feed(line)
        self.offset = size
        self.tail = b''

    def poll(self, files):
        path = files.get(self.com)
        if not path:
            self.status = '无日志文件'
            return
        try:
            if path != self.path:
                self.path = path
                self._load_initial_tail(path)
            else:
                size = os.path.getsize(path)
                if size < self.offset:
                    self.by_tag.clear()
                    self.tag_time.clear()
                    self.offset = 0
                    self.tail = b''
                if size > self.offset:
                    with open(path, 'rb') as f:
                        f.seek(self.offset)
                        data = f.read()
                    self.offset = size
                    data = self.tail + data
                    lines = data.split(b'\n')
                    self.tail = lines.pop()
                    for line in lines:
                        self._feed(line)
            self.status = 'OK'
        except Exception as e:
            self.status = '错误: %s' % e

    def snapshot(self):
        """{设备ID: (中位dBm, 包数, 最后时间)}。"""
        out = {}
        for tag, dq in self.by_tag.items():
            if dq:
                out[tag] = (median_of(sorted(dq)), len(dq), self.tag_time.get(tag, ''))
        return out


# ==================== GUI：单个整体窗口，内含 6 个卡片（内容尺寸不变） ====================
class Card:
    WIN_W, WIN_H = 268, 150   # 每个卡片内容尺寸，与原独立小窗一致

    def __init__(self, parent, com, slot):
        self.com = com
        self.slot = slot
        self.tag = None

        # 外层固定尺寸卡片，内部内容与原来完全一致
        outer = tk.Frame(parent, width=self.WIN_W, height=self.WIN_H,
                         bd=1, relief='solid', bg='white')
        outer.pack_propagate(False)
        self.frame = outer

        f = tk.Frame(outer, padx=12, pady=9, bg='white')
        f.pack(fill='both', expand=True)

        self.title_lbl = tk.Label(f, text='%s · 窗%d' % (com, slot + 1),
                                  font=('Microsoft YaHei', 10, 'bold'),
                                  fg='#202124', bg='white', anchor='w')
        self.title_lbl.pack(anchor='w')

        row = tk.Frame(f, bg='white')
        row.pack(fill='x', pady=(4, 0))
        self.value_lbl = tk.Label(row, text='--.-', font=('Consolas', 27, 'bold'),
                                  fg='#9aa0a6', bg='white')
        self.value_lbl.pack(side='left')
        self.grade_lbl = tk.Label(row, text='', font=('Microsoft YaHei', 12, 'bold'),
                                  fg='#9aa0a6', bg='white')
        self.grade_lbl.pack(side='left', padx=(10, 0), pady=(10, 0))

        self.canvas = tk.Canvas(f, height=11, highlightthickness=0, bg='#eceff1')
        self.canvas.pack(fill='x', pady=(7, 4))
        self.bar = self.canvas.create_rectangle(0, 0, 0, 11, fill='#9aa0a6', outline='')

        self.info_lbl = tk.Label(f, text='', font=('Microsoft YaHei', 8),
                                 fg='#5f6368', bg='white', anchor='w')
        self.info_lbl.pack(anchor='w')

    def assign(self, snap, used, fixed_label):
        """决定本窗当前绑定的设备。"""
        if self.tag in snap:            # 原设备仍活跃，保持不变
            return
        if fixed_label is not None and fixed_label in snap:
            self.tag = fixed_label
            return
        # 否则取当前信号最强、且未被同端其它窗占用的设备
        ranked = sorted(snap.items(), key=lambda kv: -(kv[1][0] or -999))
        for tag, _ in ranked:
            if tag not in used:
                self.tag = tag
                return
        self.tag = None

    def render(self, snap, status, window_size):
        if self.tag is None or self.tag not in snap:
            self.title_lbl.config(text='%s · 窗%d' % (self.com, self.slot + 1))
            self.value_lbl.config(text='--.-', fg='#9aa0a6')
            self.grade_lbl.config(text='')
            self.info_lbl.config(text='无数据  %s' % status)
            self.canvas.coords(self.bar, 0, 0, 0, 11)
            return
        med, cnt, when = snap[self.tag]
        grade, color = grade_of(med)
        self.title_lbl.config(text='%s · %s' % (self.com, fmt_tag(self.tag)))
        self.value_lbl.config(text='%.1f' % med, fg=color)
        self.grade_lbl.config(text='dBm  %s' % grade, fg=color)
        pct = max(0.0, min(1.0, (med + 100.0) / 60.0))
        width = max(1, int(self.canvas.winfo_width() * pct))
        self.canvas.coords(self.bar, 0, 0, width, 11)
        self.canvas.itemconfig(self.bar, fill=color)
        self.info_lbl.config(text='%d/%d 包  最新 %s  %s' % (
            cnt, window_size, short_time(when), status))


class App:
    def __init__(self, root, log_dir, coms, window_size, interval_ms, per_com,
                 fixed_labels, topmost):
        self.root = root
        self.log_dir = log_dir
        self.interval_ms = interval_ms
        self.window_size = window_size
        self.per_com = per_com
        self.fixed_labels = fixed_labels
        self.topmost = topmost
        self.channels = {com: LiveChannel(com, window_size) for com in coms}
        self.cards = {}   # (com, slot) -> Card
        self.coms = coms

        root.title('三端 RSSI 实时监测（每端按设备独立计算）')
        root.configure(bg='#ffffff')
        root.attributes('-topmost', topmost)
        root.resizable(False, False)

        # 顶部标题栏 + 置顶开关 + 时钟
        header = tk.Frame(root, bg='#1a237e', padx=12, pady=8)
        header.pack(fill='x')
        tk.Label(header, text='三端 RSSI 实时监测 · 最近 %d 包中位值' % window_size,
                 font=('Microsoft YaHei', 12, 'bold'), fg='white', bg='#1a237e').pack(side='left')
        self.top_var = tk.BooleanVar(value=topmost)
        tk.Checkbutton(header, text='置顶', variable=self.top_var, command=self._toggle_top,
                       font=('Microsoft YaHei', 9), fg='white', bg='#1a237e',
                       activebackground='#1a237e', selectcolor='#1a237e').pack(side='right')
        self.clock_lbl = tk.Label(header, text='', font=('Consolas', 9),
                                  fg='#c5cae9', bg='#1a237e')
        self.clock_lbl.pack(side='right', padx=(0, 12))

        # 3列 x N行 卡片网格，卡片内容尺寸与独立小窗一致
        body = tk.Frame(root, bg='#e8eaed', padx=8, pady=8)
        body.pack(fill='both', expand=True)
        for ci, com in enumerate(coms):
            for si in range(per_com):
                card = Card(body, com, si)
                card.frame.grid(row=si, column=ci, padx=6, pady=6, sticky='nw')
                self.cards[(com, si)] = card

        root.update_idletasks()
        w, h = root.winfo_reqwidth(), root.winfo_reqheight()
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry('%dx%d+%d+%d' % (w, h, max(0, (sw - w) // 2), max(0, (sh - h) // 2 - 20)))

        self._tick()

    def _toggle_top(self):
        self.root.attributes('-topmost', bool(self.top_var.get()))

    def _tick(self):
        try:
            files = scan_latest_files(self.log_dir)
            for com in self.coms:
                ch = self.channels[com]
                ch.poll(files)
                snap = ch.snapshot()
                used = set()
                for si in range(self.per_com):
                    card = self.cards[(com, si)]
                    # 固定设备按「槽序」分配：每端窗1=设备A，窗2=设备B
                    fixed = self.fixed_labels[si] if si < len(self.fixed_labels) else None
                    card.assign(snap, used, fixed)
                    if card.tag is not None:
                        used.add(card.tag)
                    card.render(snap, ch.status, self.window_size)
            self.clock_lbl.config(text=datetime.datetime.now().strftime('%H:%M:%S'))
        except Exception as e:
            for card in self.cards.values():
                card.info_lbl.config(text='ERR %s' % e)
        finally:
            if self.root.winfo_exists():
                self.root.after(self.interval_ms, self._tick)


def once_report(log_dir, coms, window_size):
    files = scan_latest_files(log_dir)
    print('日志目录: %s' % log_dir)
    print('默认固定设备: %s' % ', '.join(fmt_tag(t) for t in DEFAULT_LABELS))
    for com in coms:
        ch = LiveChannel(com, window_size)
        ch.poll(files)
        snap = ch.snapshot()
        print('-' * 70)
        print('%s  文件=%s  设备数=%d  状态=%s' % (
            com, os.path.basename(ch.path) if ch.path else '-', len(snap), ch.status))
        print('%-14s %12s %6s %8s %s' % ('设备ID', '中位(dBm)', '等级', '窗口', '最后时间'))
        for tag, (med, cnt, when) in sorted(snap.items(), key=lambda kv: -(kv[1][0] or -999)):
            grade, _ = grade_of(med)
            mark = '  <== 固定' if tag in DEFAULT_LABELS else ''
            print('%-14s %12.1f %6s %8s %s%s' % (
                fmt_tag(tag), med, grade, '%d/%d' % (cnt, window_size), short_time(when), mark))
        if not snap:
            print('  (无数据)')


def build_argparser():
    ap = argparse.ArgumentParser(description='三端 RSSI 实时监视（每端按设备独立计算，6个置顶小窗）')
    ap.add_argument('--dir', default=DEFAULT_LOG_DIR, help='日志根目录')
    ap.add_argument('--com', nargs='+', default=DEFAULT_COMS, help='监视的串口列表')
    ap.add_argument('--window', type=int, default=WINDOW_SIZE, help='每设备取最近 N 包')
    ap.add_argument('--interval', type=int, default=REFRESH_MS, help='刷新间隔(ms)')
    ap.add_argument('--per-com', type=int, default=PER_COM, help='每端窗口数(默认2，共6窗)')
    ap.add_argument('--labels', nargs='+', type=parse_label, default=DEFAULT_LABELS,
                    help='固定设备(按窗序分配，每端相同)，如 "55 20 03 57"')
    ap.add_argument('--auto', action='store_true', help='不固定设备，每端自动选信号最强的2台')
    ap.add_argument('--no-topmost', action='store_true', help='取消置顶')
    ap.add_argument('--once', action='store_true', help='只在终端打印一次后退出')
    return ap


def main():
    args = build_argparser().parse_args()
    coms = [c.upper() for c in args.com]
    fixed = [] if args.auto else args.labels
    if args.once or tk is None:
        if tk is None and not args.once:
            print('tkinter 不可用，改为单次输出模式。')
        once_report(args.dir, coms, args.window)
        return
    root = tk.Tk()
    App(root, args.dir, coms, args.window, args.interval,
        args.per_com, fixed, not args.no_topmost)
    root.mainloop()


if __name__ == '__main__':
    main()
