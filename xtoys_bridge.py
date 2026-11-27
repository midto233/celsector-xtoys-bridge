# -*- coding: utf-8 -*-
"""xtoys_bridge.py —— 把 CelSector 的数值写到一个固定地址，给 XToys 读。

只读游戏内存；写入只有一处：CelSector.exe .data 节尾部的空白格子。
XToys 用 Module 方式按固定偏移读，零解引用，所以切枪 / 读档时读不到"半截"的链。

格子布局（CelSector.exe + 0x19E00，共 64 字节）：
  +0x00 float  stimulation   刺激度（组件 +0x54 直读）
  +0x04 float  corruption    腐化度（组件 +0x18 → FloatRef +0x10 → FloatSO +0x78）
  +0x08 float  stim_ct       刺激度走同一套 CT 链，用来交叉验证
  +0x0C float  保留位        固定 0.0
  +0x10 char[4] MAGIC        'XTOY'
  +0x14 uint32 心跳          每 30ms +1（约 33/秒）
  +0x18 float  ready         1.0 = 可用；0.0 = 扫描 / 重定位 / 失败
  +0x1C uint32 state         0=扫描中 1=可用 2=重定位中 3=失败
  +0x20 float  corr_valid    1.0 = +0x04 这一帧真读到的
  +0x24 float  ammo_valid    1.0 = 弹匣/备弹这一帧真读到的
  +0x28 float  弹匣          ShootingComponent+0x80→+0x18(Weapon)→+0xB8→+0x34
  +0x2C float  备弹          Weapon+0xC0→+0x10→+0x78（有的枪没有这条链）
  +0x30 float  spare_valid   1.0 = +0x2C 这一帧真读到的
  +0x34 float  is_automatic  1.0 = 自动武器 / 0.0 = 单发（Weapon +0x100）
  +0x38 float  rpm           射速（Weapon +0x28 → FloatRef +0x10 → FloatSO +0x78）
  +0x3C float  gun_valid     1.0 = +0x34 / +0x38 这一帧真读到的
  +0x40 ~ 0x7F 未使用

读不到就保留上次有效值，另用 *_valid 置 0 告诉网页"这一帧别判"；
绝不把读失败写成 0 —— 0 在网页侧是"弹匣空 / 腐化度归零"，会直接触发输出。

启动：先开游戏（进到能开枪的界面），再双击 启动桥接.bat。
运行中按 U 强制重扫全部组件（需稳定上报 ≥3 秒才生效）。
所有失败分支统一弹菜单：【R】重试  【Q】退出。
写屏走独立线程，拖选文字只暂停画面、不影响上报；松手约 0.7 秒自动复制选区。
降级开关：XTOYS_PLAIN=1 关 ANSI；XTOYS_NO_AUTOCOPY=1 关自动复制。
不写任何文件（不生成 __pycache__、不写日志）。

用法：
  python xtoys_bridge.py            # 自动找 CelSector.exe
  python xtoys_bridge.py <pid>

改动历史与每处设计的原因 → 版本说明.md
"""
import collections
import ctypes
import ctypes.wintypes as wt
import math
import os
import shutil
import struct
import sys
import threading
import time
import traceback
import unicodedata

# 别人电脑上不留垃圾：import ndscan/locate/chainfind 时不生成 __pycache__。
# 必须在下面那几行 from ndscan import ... 之前设。
sys.dont_write_bytecode = True

WIDTH_MIN, WIDTH_DFLT = 72, 100
LINE = WIDTH_DFLT          # 兼容旧代码（numpy 缺失时的提示线）

try:                                                      # v15.8：U 键用非阻塞轮询
    import msvcrt
except Exception:                                         # 非 Windows 理论上不会走到这里
    msvcrt = None
STDIN_TTY = bool(msvcrt) and bool(getattr(sys.stdin, 'isatty', lambda: False)())

try:                                                      # 依赖缺失不能只剩英文 traceback
    import numpy as np
except Exception as _e:
    print('=' * LINE)
    print('[错误] 缺少 numpy：%s' % _e)
    print('  解决：python -m pip install numpy，或换用自带 numpy 的运行包。')
    print('  按任意键退出。')
    try:
        import msvcrt
        msvcrt.getwch()
    except Exception:
        try:
            input()
        except Exception:
            pass
    sys.exit(1)

k32 = ctypes.WinDLL('kernel32', use_last_error=True)
k32.OpenProcess.restype = wt.HANDLE
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.WriteProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                   ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
k32.GetStdHandle.restype = wt.HANDLE
k32.GetConsoleMode.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
k32.SetConsoleMode.argtypes = [wt.HANDLE, wt.DWORD]
k32.SetConsoleTitleW.argtypes = [wt.LPCWSTR]

VERSION = 'v16.5'
TITLE_BASE = 'CelSector - XToys Bridge %s' % VERSION
MAGIC = 0x58544F59          # 'XTOY'
CELL_RVA = 0x19E00          # CelSector.exe .data 尾部空白
PROC = 'celsector.exe'
CHUNK = 16 * 1024 * 1024
SCAN_HINT = '约 20~35 秒'
FAST_HINT = '约 3~8 秒'

# v16.3：弹药链看门狗 —— 链断了不等于锚点死了，但断久了必须自己去找。
# 切枪本身要 0.2~0.6 秒（Weapon 正在重建），所以先给 2 秒宽限。
WP_GRACE_S = 2.0
WP_GRACE = int(WP_GRACE_S * 30)     # 帧（主循环 33ms 一帧）
WP_HARD_S = 7.0
WP_HARD = int(WP_HARD_S * 30)

# v15.8：失效判定去抖 —— 连续这么多次（×30ms）读不到类名才算真失效。
# 以前一次读失败就判死，日志里出现过"0x23EE88E3A80 → 0x23EE88E3A80"这种同地址"换地址"。
MISS_STABLE = 5            # 5 × 30ms ≈ 150ms

# v15.9：腐化度单独追 —— 窗口逐级放大（4MB → 16MB → 64MB），没找到就退避。
# v15.8 是每秒固定扫 ±64MB，找不回来的场景里会一直占着主循环。
CORR_CHASE_WINS = (0x400000, 0x1000000, 0x4000000)
CORR_CHASE_FIRST = 1.0     # 第一次追扫的间隔
CORR_CHASE_GROW = 2.0      # 每失败一次，间隔翻倍
CORR_CHASE_MAX = 8.0       # 间隔上限

# v15.9：U 键防连按
U_COOLDOWN = 3.0           # 就绪后稳定这么久，U 才算数
RELOC_FLAP_WIN = 30.0      # 抖动统计窗口
RELOC_FLAP_MAX = 3         # 窗口内连续"修好又立刻坏"到这么多次，就停下问人

STATE_SCAN, STATE_READY, STATE_RELOC, STATE_FAIL = 0, 1, 2, 3
STATE_TEXT = {STATE_SCAN: '扫描中', STATE_READY: '可用',
              STATE_RELOC: '重定位中', STATE_FAIL: '失败'}
FORCE_RELOC = os.environ.get('XTOYS_TEST_RELOC') == '1'   # 自检用，正常别开
FORCE_FAIL = os.environ.get('XTOYS_TEST_FAIL') == '1'     # 自检用，正常别开
FORCE_NOGAME = os.environ.get('XTOYS_TEST_NOGAME') == '1'  # 自检用：假装没找到游戏
USED_ARGV_PID = False         # 命令行指定的 pid 只用一次；重连时必须重新 find_pid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ndscan import P                                      # noqa: E402
from locate import locate_many, klass_name                # noqa: E402
from chainfind import module_ranges                       # noqa: E402

try:                                                      # 控制台编码兜底
    sys.stdout.reconfigure(errors='replace')
except Exception:
    pass


# ---------------------------------------------------------------------------
# 终端能力层：宽度探测 / VT 启用 / 显示列宽 / 单行刷新
# ---------------------------------------------------------------------------
PLAIN = os.environ.get('XTOYS_PLAIN') == '1'          # 强制纯文本（关 ANSI 与符号字形）
SEP = '|' if PLAIN else '│'
STD_OUTPUT_HANDLE = -11
ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
LOCK = threading.RLock()          # 所有写屏动作共用一把可重入锁
_last_w = 0                       # 上一帧 \r 行的显示列数（非 VT 擦行用）
TUI = False
WIDTH = WIDTH_DFLT
VTERM = False


def term_width():
    """控制台宽度。探测失败/重定向（columns 为 0）时用 100，并夹到 [72, 120]。"""
    try:
        cols = shutil.get_terminal_size(fallback=(0, 0)).columns
    except Exception:
        cols = 0
    if not cols or cols < 40:
        cols = WIDTH_DFLT
    return max(WIDTH_MIN, min(cols, 120))


def enable_vt():
    """打开 ENABLE_VIRTUAL_TERMINAL_PROCESSING；任何一步失败都降级，不抛异常。"""
    if PLAIN:
        return False
    try:
        h = k32.GetStdHandle(STD_OUTPUT_HANDLE)
        if not h or h in (-1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
            return False
        mode = wt.DWORD()
        if not k32.GetConsoleMode(h, ctypes.byref(mode)):
            return False                        # 不是控制台（管道/重定向）
        if mode.value & ENABLE_VIRTUAL_TERMINAL_PROCESSING:
            return True
        return bool(k32.SetConsoleMode(h, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING))
    except Exception:
        return False


def set_title(s):
    """改控制台标题 —— 非阻塞，控制台被选中/暂停时照样生效，用来提示"画面停了但还在上报"。"""
    try:
        k32.SetConsoleTitleW(s)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 选区联动：选中文字后自动"复制并继续"（与右键 / 回车走同一条 conhost 处理路径）
# ---------------------------------------------------------------------------
# 事实：控制台在"有选区"期间会挂起输出，清选区只能靠控制台自己收到一次真实按键
#       （Enter = 复制并清选区，Esc = 直接清）。
#       WriteConsoleInput 注入的记录只进输入缓冲区、绕过 conhost 的选区处理，所以没用；
#       必须 SendInput 走系统输入队列 —— 而它只会送给**前台窗口**，
#       因此必须先确认前台就是控制台窗口，否则这一下回车会打进游戏。
user32 = ctypes.WinDLL('user32', use_last_error=True)
user32.GetForegroundWindow.restype = wt.HWND
user32.SendInput.argtypes = [wt.UINT, ctypes.c_void_p, ctypes.c_int]
user32.SendInput.restype = wt.UINT
k32.GetConsoleWindow.restype = wt.HWND       # 这个在 kernel32 里，不在 user32

VK_RETURN, SCAN_RETURN = 0x0D, 0x1C
INPUT_KEYBOARD, KEYEVENTF_KEYUP = 0x0001, 0x0002
SEL_IN_PROGRESS, SEL_NOT_EMPTY, SEL_MOUSE_DOWN = 0x0001, 0x0002, 0x0008


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [('wVk', wt.WORD), ('wScan', wt.WORD), ('dwFlags', wt.DWORD),
                ('time', wt.DWORD), ('dwExtraInfo', ctypes.c_size_t)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [('ki', KEYBDINPUT), ('_pad', ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [('type', wt.DWORD), ('u', _INPUTUNION)]


class COORD(ctypes.Structure):
    _fields_ = [('X', ctypes.c_short), ('Y', ctypes.c_short)]


class SMALL_RECT(ctypes.Structure):
    _fields_ = [('Left', ctypes.c_short), ('Top', ctypes.c_short),
                ('Right', ctypes.c_short), ('Bottom', ctypes.c_short)]


class CONSOLE_SELECTION_INFO(ctypes.Structure):
    _fields_ = [('dwFlags', wt.DWORD), ('dwSelectionAnchor', COORD),
                ('srSelection', SMALL_RECT)]


k32.GetConsoleSelectionInfo.argtypes = [ctypes.POINTER(CONSOLE_SELECTION_INFO)]
k32.GetConsoleSelectionInfo.restype = wt.BOOL
k32.FlushConsoleInputBuffer.argtypes = [wt.HANDLE]
k32.FlushConsoleInputBuffer.restype = wt.BOOL
STD_INPUT_HANDLE = -10


def flush_input():
    """扔掉自动回车可能留下的残余输入记录。

    正常情况 conhost 已经在选区处理里把它吃掉了；万一选区恰好先被清掉，
    这条回车就会躺在输入队列里，等下一次失败菜单时冒出来当"无效按键"。
    """
    try:
        if MENU_ACTIVE:
            return
        h = k32.GetStdHandle(STD_INPUT_HANDLE)
        if h and h not in (-1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
            k32.FlushConsoleInputBuffer(h)
    except Exception:
        pass


def selection_state():
    """(有选区, 选区非空, 鼠标还按着)；拿不到（非控制台 / 老系统）返回 None"""
    info = CONSOLE_SELECTION_INFO()
    try:
        if not k32.GetConsoleSelectionInfo(ctypes.byref(info)):
            return None
    except Exception:
        return None
    f = int(info.dwFlags)
    return (bool(f & SEL_IN_PROGRESS), bool(f & SEL_NOT_EMPTY), bool(f & SEL_MOUSE_DOWN))


def console_in_front():
    """控制台的窗口句柄是不是当前前台窗口。不是就绝不能发按键。"""
    try:
        hwnd = int(k32.GetConsoleWindow() or 0)
        if not hwnd:                     # Windows Terminal / 无窗口控制台
            return False
        return int(user32.GetForegroundWindow() or 0) == hwnd
    except Exception:
        return False


def send_enter():
    """给前台的控制台窗口发一次真实回车：conhost 收到后 = 复制选区 + 清选区。"""
    if not console_in_front():
        return False
    down = INPUT(type=INPUT_KEYBOARD)
    down.u.ki = KEYBDINPUT(VK_RETURN, SCAN_RETURN, 0, 0, 0)
    up = INPUT(type=INPUT_KEYBOARD)
    up.u.ki = KEYBDINPUT(VK_RETURN, SCAN_RETURN, KEYEVENTF_KEYUP, 0, 0)
    arr = (INPUT * 2)(down, up)
    try:
        return user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(INPUT)) == 2
    except Exception:
        return False


def dw(s):
    """显示列数：全角/宽字符记 2 列，组合符记 0；'\u2502' 等歧义宽度按 1 列算。"""
    n = 0
    for ch in s:
        if unicodedata.combining(ch):
            continue
        n += 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1
    return n


def pad(s, width, align='<'):
    """按显示列补齐（中文键不能用 %-Ns 对齐）。"""
    s = s or ''
    gap = width - dw(s)
    if gap <= 0:
        return s
    if align == '>':
        return ' ' * gap + s
    return s + ' ' * gap


def fit(s, width):
    """超宽截断并补省略号，绝不折行（折行会毁掉 \\r 刷新）。"""
    if dw(s) <= width:
        return s
    out, n = '', 0
    for ch in s:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1)
        if n + w > width - 1:
            break
        out += ch
        n += w
    return out + '…'


class Out(object):
    """写屏搬到独立线程 —— 控制台一卡也不会拖住 30ms 上报循环。

    Windows 控制台在"拖选文字 / QuickEdit / Ctrl+S"状态下，任何 write 都会**永久阻塞**。
    v15.4 之前写屏和上报同线程，一卡就整个桥接停摆（格子心跳冻住、XToys 读旧值）。
    这里的入队接口只碰内存（微秒级），真正的 IO 由 writer 线程做。

    v15.6：卡顿期间如果 watch_selection() 自动把选区复制掉，writer 恢复时
    只打印一行"已复制"，不再刷一屏"停了几秒"。
    """

    MAXQ = 4000

    def __init__(self):
        self.cv = threading.Condition()
        self.q = collections.deque()
        self.dropped = 0
        self.copied = 0              # 待提示的"自动复制"次数（由 watch_selection 累加）
        self.written_at = time.time()
        self.busy_since = 0.0        # >0 = writer 正在写（可能正被控制台卡住）
        self.closed = False
        self.dead = False            # 管道断了，别再写
        self.th = None

    def mark_copy(self):
        """记一次自动复制，等 writer 恢复时统一提示（不在这里写屏，避免又卡）"""
        with self.cv:
            self.copied += 1

    # ---------------- 入队（只碰内存，不做 IO）----------------
    def text(self, s):
        if not s:
            return
        with self.cv:
            if self.q and self.q[-1][0] == 't':
                self.q[-1] = ('t', self.q[-1][1] + s)     # 合并相邻文本，少抢锁
            else:
                self.q.append(('t', s))
            self._trim()
            self.cv.notify()

    def row(self, s):
        with self.cv:
            if self.q and self.q[-1][0] == 'r':
                self.q[-1] = ('r', s)                     # 相邻行帧只留最后一帧
            else:
                self.q.append(('r', s))
            self._trim()
            self.cv.notify()

    def erase(self):
        with self.cv:
            if self.q and self.q[-1][0] == 'r':
                self.q.pop()                              # 行帧已被擦除取代
            self.q.append(('e',))
            self._trim()
            self.cv.notify()

    def _trim(self):
        while len(self.q) > self.MAXQ:                    # 卡顿期间别把内存吃光
            for i, op in enumerate(self.q):
                if op[0] == 't':
                    del self.q[i]
                    self.dropped += 1
                    break
            else:
                self.q.popleft()

    def is_stalled(self, limit=3.0):
        """writer 卡在控制台里超过 limit 秒"""
        b = self.busy_since
        return bool(b) and (time.time() - b) > limit

    # ---------------- writer 线程 ----------------
    def start(self):
        if self.th is None:
            self.th = threading.Thread(target=self._run, name='out', daemon=True)
            self.th.start()

    def alive(self):
        return self.th is not None and self.th.is_alive() and not self.dead

    def _run(self):
        while True:
            self.busy_since = 0.0            # 空闲即清掉"正在写"标记，避免标题卡在提示态
            with self.cv:
                while not self.q and not self.closed:
                    self.cv.wait(0.5)
                if self.closed and not self.q:
                    return
                ops = list(self.q)
                self.q.clear()
                dropped, self.dropped = self.dropped, 0
                copied, self.copied = self.copied, 0
            self.busy_since = time.time()
            last_row = None
            try:
                if dropped:
                    self._put('  （另外有 %d 行输出来不及显示，已丢弃）\n' % dropped)
                for op in ops:
                    if op[0] == 't':
                        self._put(op[1])
                    elif op[0] == 'e':
                        self._erase()
                    else:
                        self._show(op[1])
                        last_row = op[1]
                took = time.time() - self.busy_since
                # 这一批被控制台卡过：说一句话，再把数值行补回来。
                # 自动复制过 → 只提示一行"已复制"，不再刷"停了几秒"。
                if copied or took > 1.5:
                    self._erase()
                    if copied:
                        self._put('\n  （选中内容已复制到剪贴板，输出继续 —— 直接 Ctrl+V 即可）\n')
                    else:
                        self._put('\n  （控制台刚才停了 %.0f 秒 —— 多是在窗口里选中了文字；'
                                  '数值上报一直没停过。点一下控制台或按 Enter 即恢复）\n' % took)
                    if last_row:
                        self._show(last_row)
            except Exception:
                self.dead = True                 # 管道断开等：别再往里写
                return
            finally:
                self.written_at = time.time()
                self.busy_since = 0.0

    def _put(self, s):
        if self.dead:
            raise RuntimeError('output closed')
        sys.stdout.write(s)
        sys.stdout.flush()

    def _erase(self):
        global _last_w
        if not TUI:                              # 输出重定向：没有 \r 行
            _last_w = 0
            return
        if VTERM:
            self._put('\r\x1b[K')
        elif _last_w:
            self._put('\r' + ' ' * min(_last_w, WIDTH - 1) + '\r')
        else:
            self._put('\r')
        _last_w = 0

    def _show(self, t):
        global _last_w
        if not TUI:
            self._put(t.rstrip() + '\n')
            return
        self._erase()
        self._put(t)
        _last_w = dw(t)

    def close(self, timeout=1.5):
        """退出前尽量把队列写掉。返回 True = 已经写完；False = 控制台还卡着，别等它。

        卡住时把 dead 置真：writer 下次写会自己退出，不会再碰 stdout，
        调用方用 os._exit 直接结束进程，避免解释器收尾时和 daemon 线程抢 stdout 锁。
        """
        with self.cv:
            self.closed = True
            self.cv.notify()
        th = self.th
        if th is not None and th.is_alive():
            th.join(timeout)
            if th.is_alive():
                self.dead = True
                return False
        return True


OUT = Out()
OUT.start()

# ---------------------------------------------------------------------------
# 自动复制看门狗：控制台出现选区（= conhost 已暂停输出）→ 自动发回车复制并清选区
# ---------------------------------------------------------------------------
AUTOCOPY = os.environ.get('XTOYS_NO_AUTOCOPY') != '1'
COPY_GRACE = 0.6      # 选区稳定多久后才动手（留时间给用户调整选区、别打断拖选）
MENU_ACTIVE = False   # 失败菜单正在等按键：这时绝不能往控制台塞回车
_INJECTING = False
_INJECT_FAIL = 0
_WARNED_FAIL = False


def _inject_copy():
    """在独立线程里发回车 —— 万一 SendInput 被系统卡住，也不会拖住看门狗。

    发出去以后回读一次选区状态：选区真的没了才算成功（SendInput 只说明"输入被接受"，
    不代表控制台处理了）。失败就记一次，看门狗会退避重试；提醒只发一次，
    避免像 v15.5 那样刷一屏"停了几秒"。
    """
    global _INJECTING, _INJECT_FAIL, _WARNED_FAIL
    if _INJECTING:
        return
    _INJECTING = True

    def go():
        global _INJECTING, _INJECT_FAIL, _WARNED_FAIL
        ok = False
        try:
            if send_enter():
                time.sleep(0.25)
                st = selection_state()
                ok = not (st is not None and st[0])   # 选区没了 = 复制成功
        except Exception:
            ok = False
        finally:
            if ok:
                _INJECT_FAIL = 0
                flush_input()                    # 清掉残余回车，别留到失败菜单里变"无效按键"
                OUT.mark_copy()                  # 让 writer 恢复时打一行"已复制"
            else:
                _INJECT_FAIL += 1
                if _INJECT_FAIL >= 2 and not _WARNED_FAIL:
                    _WARNED_FAIL = True
                    OUT.text('\n  （自动清选区没成功 —— 会继续重试；也可以直接按回车或右键。'
                             '想关掉自动清就设 XTOYS_NO_AUTOCOPY=1）\n')
            _INJECTING = False

    threading.Thread(target=go, name='copy', daemon=True).start()


def watch_selection():
    """每 0.2 秒看一眼选区：松手后 0.6 秒自动复制并清掉 → 输出自己继续。

    conhost 的规则很干脆：只要有选区，输出就是暂停的。所以"有选区"本身已经等于
    "画面卡住了"，不必再等写屏超时 —— 等超时只会白白多慢一秒多。
    三条防护：还在拖（鼠标按着）不动、空选区（只是点了一下）不动、
    控制台不在前台不动（那一下回车会打进游戏）。
    """
    stable_at = 0.0
    last_at = 0.0
    while not (OUT.closed or OUT.dead):
        time.sleep(0.2)
        if not AUTOCOPY or MENU_ACTIVE:
            stable_at = 0.0
            continue
        st = selection_state()
        if st is None:                   # 拿不到选区状态（Windows Terminal / 管道）：不猜
            stable_at = 0.0
            continue
        inprog, notempty, mouse_down = st
        if not inprog or mouse_down or not notempty:
            stable_at = 0.0
            continue
        now = time.time()
        if not stable_at:
            stable_at = now
            continue
        if now - stable_at < COPY_GRACE:
            continue
        if now - last_at < 1.0:
            continue
        if _INJECT_FAIL >= 3 and now - last_at < 8.0:
            continue                     # 连续发不出去（权限 / 前台判定不过）：退避，别死循环
        if not console_in_front():
            continue                     # 控制台在后台：发出去会打进游戏，宁可等
        _inject_copy()
        last_at = now
        stable_at = 0.0
        time.sleep(0.3)


threading.Thread(target=watch_selection, name='sel', daemon=True).start()


def _w(s):
    """唯一写屏口：入队即返回，不等控制台。必须在 LOCK 内调用。"""
    OUT.text(s)


def erase_line():
    """抹掉当前的行。VT 用 ESC[K（与宽度无关），否则按实测宽度补空格且不写满。"""
    with LOCK:
        OUT.erase()


clearline = erase_line           # 旧名保留（主循环/异常分支仍在调用）


def row(text):
    """单行原地刷新（进度行、数值行唯一入口）。非 TUI 时退化成普通整行。"""
    with LOCK:
        OUT.row(fit(text, WIDTH - 1))

def blank(n=1):
    with LOCK:
        erase_line()
        _w('\n' * n)


def line_h(ch='-', width=None):
    with LOCK:
        erase_line()
        _w(ch * (width or WIDTH) + '\n')


def title(text, sub=''):
    """启动头：双线 + 标题 + 可选副标题 + 双线 + 空行。"""
    with LOCK:
        erase_line()
        _w('=' * WIDTH + '\n')
        _w('  ' + text + '\n')
        if sub:
            _w('\n')
            for ln in sub.split('\n'):
                _w('    ' + ln + '\n')
        _w('=' * WIDTH + '\n\n')


def section(name):
    """分组小标题：前面空一行，靠空行分组而不是框线。"""
    with LOCK:
        erase_line()
        _w('\n  ' + name + '\n')


def section_rule(name, sub=''):
    """带横线的区头：'  ── 数值  ·  每秒刷新 ──────────────'
    用在「数值」这种需要和上方说明、下方日志流分开的区块。"""
    head = '  ── ' + name
    if sub:
        head += '  ·  ' + sub
    head += ' '
    tail = WIDTH - 1 - dw(head)
    with LOCK:
        erase_line()
        _w('\n' + fit(head + '─' * max(0, tail), WIDTH - 1) + '\n')


def kv(key, val, kw=14, indent=4):
    with LOCK:
        erase_line()
        _w(' ' * indent + pad(key, kw) + '  ' + val + '\n')


def note(text, indent=4):
    with LOCK:
        erase_line()
        _w(' ' * indent + text + '\n')


def log(msg, mark=''):
    """带时间戳的整行输出。开打前先抹掉 \\r 行，保证不会和进度行/数值行粘连。"""
    head = '[%s] ' % time.strftime('%H:%M:%S')
    if mark:
        head += '[%s] ' % mark
    lines = (head + msg).split('\n')
    with LOCK:
        erase_line()
        for ln in lines:
            _w(ln + '\n')


def rule(mark, text):
    """块标题：空行 + 双线 + 状态行 + 双线 + 空行。"""
    with LOCK:
        erase_line()
        _w('\n' + '=' * WIDTH + '\n')
        _w('  [%s] %s\n' % (mark, text))
        _w('=' * WIDTH + '\n')


TUI = bool(getattr(sys.stdout, 'isatty', lambda: False)())
WIDTH = term_width()
VTERM = enable_vt()


def ask_retry(reason, details=None, retry_label='重新扫描'):
    """统一的失败选择菜单。返回 'R' 重试 / 'Q' 退出。真控制台单键，不用回车。"""
    global MENU_ACTIVE
    MENU_ACTIVE = True                    # 菜单在等按键：别让看门狗往输入队列里塞回车
    with LOCK:
        erase_line()
        _w('-' * WIDTH + '\n')
    log(reason, '失败')
    for line in (details or []):
        note(line)
    blank()
    note('请选择（直接按键，不用回车）：')
    note('  【 R 】 %s' % retry_label)
    note('  【 Q 】 退出桥接')
    with LOCK:
        _w('-' * WIDTH + '\n')

    try:                                       # 真控制台用单键；管道/IDE 退回 input()
        import msvcrt
        single_key = bool(sys.stdin.isatty()) and not os.environ.get('XTOYS_STDIN')
    except Exception:
        single_key = False
    try:
        while True:
            try:
                if single_key:
                    ch = msvcrt.getwch().upper()
                else:
                    ch = input('  请输入 R 或 Q（按回车）：').strip().upper()
            except (EOFError, KeyboardInterrupt):
                log('读不到键盘输入，按退出处理。', '失败')
                return 'Q'
            except Exception:
                log('键盘读取异常，按退出处理。', '失败')
                return 'Q'
            if ch == 'R':
                return 'R'
            if ch == 'Q':
                return 'Q'
            if ch in ('\x00', '\xe0'):         # 方向键前导字节，吃掉
                continue
            note('无效按键。请按 R（重试）或 Q（退出）。')
    finally:
        MENU_ACTIVE = False


def quit_msg():
    log('已按你的选择退出桥接。窗口现在可以关了。', '完成')


class Busy(object):
    """扫描期间的单行进度：每秒原地刷新，全程不换行，退出时才收尾换行"""

    FRAMES = '|/-\\'

    def __init__(self, label, hint=None):
        self.label = label
        self.hint = hint or SCAN_HINT
        self.t0 = time.time()
        self._stop = threading.Event()
        self._n = 0
        self.interval = 1.0 if TUI else 5.0     # 写文件时别每行刷一条
        self.th = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self.th.start()
        return self

    def __exit__(self, *a):
        self._stop.set()
        self.th.join(1.0)
        with LOCK:                              # 收尾：抹行 + 换行
            erase_line()
            _w('\n')

    def _draw(self):
        self._n += 1
        row('  [扫描中] %s  已用 %.0f 秒 / %s  %s'
            % (self.label, time.time() - self.t0, self.hint,
               self.FRAMES[self._n % len(self.FRAMES)]))

    def _run(self):
        self._draw()
        while not self._stop.wait(self.interval):
            self._draw()


def q(p, a):
    d = p.read(a, 8) if a else None
    return None if not d or len(d) < 8 else int(np.frombuffer(d, '<u8')[0])


def find_pid(name=PROC):
    if FORCE_NOGAME:                             # 自检用
        return None
    class PE32(ctypes.Structure):
        _fields_ = [('dwSize', wt.DWORD), ('cntUsage', wt.DWORD),
                    ('th32ProcessID', wt.DWORD), ('th32DefaultHeapID', ctypes.c_void_p),
                    ('th32ModuleID', wt.DWORD), ('cntThreads', wt.DWORD),
                    ('th32ParentProcessID', wt.DWORD), ('pcPriClassBase', ctypes.c_long),
                    ('dwFlags', wt.DWORD), ('szExeFile', ctypes.c_char * 260)]

    snap = k32.CreateToolhelp32Snapshot(2, 0)
    if not snap or snap == -1:
        return None
    e = PE32()
    e.dwSize = ctypes.sizeof(e)
    out = None
    ok = k32.Process32First(snap, ctypes.byref(e))
    while ok:
        if e.szExeFile.decode('mbcs', 'ignore').lower() == name:
            out = int(e.th32ProcessID)
            break
        ok = k32.Process32Next(snap, ctypes.byref(e))
    k32.CloseHandle(snap)
    return out


def ptr_hits(p, targets, lo=0, hi=1 << 47):
    """在 [lo, hi) 里找等于 targets 里任一值的 8 字节指针。

    v15.8 修：以前只跳过"完全不落区间"的 region，一个和窗口有重叠的大 region
    会被从头读到尾（4GB 堆 ⇒ 250 块 ⇒ 5 秒）。现在把读取范围裁到 [lo, hi) 内，
    窗口扫才真的是"秒级/百毫秒级"，chase_corr 才敢每 1 秒做一次。
    """
    ts = np.array(sorted(set(targets)), dtype=np.uint64)
    hits = []
    if not ts.size:
        return []
    for base, size in p.regions:
        a = max(base, lo)
        b = min(base + size, hi)
        if b - a < 8:
            continue
        off = a - base
        end = b - base
        while off < end:
            n = min(CHUNK, end - off)
            d = p.read(base + off, n)
            if d and len(d) >= 8:
                m = len(d) // 8 * 8
                a8 = np.frombuffer(d[:m], dtype='<u8')
                idx = np.flatnonzero(np.isin(a8, ts))
                if idx.size:
                    hits.extend(int(x) for x in (base + off + idx.astype(np.int64) * 8))
            off += n
    return hits


def native_alive(p, o):
    """Unity 托管对象的 +0x10 是 native 指针（m_CachedPtr）：对象被销毁后这里是 0。

    实测：活着的实例 +0x10 非 0；同一 vtable 下被回收/复用的槽位 +0x10=0 且字段是垃圾浮点。
    只当"加分项"用，不当硬条件 —— 万一某个版本布局不同，也不至于永远定位失败。
    """
    return bool(q(p, o + 0x10))


def pick_stim(p, inst, quiet=False):
    """在候选里挑刺激度实例。

    v15.8 起把"链是通的"当硬条件（以前只是加分）：实例正在销毁时 +0x54 还留着旧值、
    +0x18 那条链已经断了（日志里表现为 CT 对拍 86.552 / 0.000），这种半死实例
    以前能拿 5 分被选中，然后带着假数据跑 100 多秒。
    v15.9：后台追扫传 quiet=True，不刷候选清单。
    """
    alive, dead = [], []
    for o in inst:
        if not q(p, o):
            continue
        ref = klass_name(p, q(p, o + 0x18))
        if ref != 'FloatRef':
            continue                     # +0x18 链不通 = 半死实例，直接排除
        cur = ct_at(p, o, 0x18)
        if cur is None:
            continue                     # 链走到了但末级读不到，同样排除
        param2 = ct_at(p, o, 0x20)       # 第二个 Float 参数（实测两个组件都是 100.0）
        flag = klass_name(p, q(p, o + 0x48))
        score = 2                        # ref 已通过，算基础分
        if param2 is not None and abs(param2 - 100.0) < 0.01:
            score += 2
        if flag == 'BoolSO':
            score += 1
        if native_alive(p, o):
            score += 1
        (alive if native_alive(p, o) else dead).append((score, o, param2, ref, flag))
    best = alive or dead                 # 优先活着的；一个活的都没有才退回死槽位
    best.sort(reverse=True)
    if not quiet:
        for b in best:
            log('        Stim（刺激度）候选 0x%X  匹配分=%d  参数2=%s  引用类型=%s  标记类型=%s%s'
                % (b[1], b[0], b[2], b[3], b[4], '' if alive else '（+0x10=0，可能已销毁）'))
    return best[0][1] if best else 0


def pick_corr(p, inst, quiet=False):
    alive, dead = [], []
    for o in inst:
        if not q(p, o):
            continue
        ref = klass_name(p, q(p, o + 0x18))
        flag = klass_name(p, q(p, o + 0x28))
        if ref != 'FloatRef' or flag not in ('BoolSO', 'Attribute'):
            continue                     # 结构不对，直接排除
        if ct_at(p, o, 0x18) is None:
            continue                     # 半死实例（链断）
        (alive if native_alive(p, o) else dead).append(o)
    best = alive or dead            # 优先活着的；都没有才退回旧逻辑
    if not quiet:
        for o in best:
            log('        Corr（腐化度）候选 0x%X%s' % (o, '' if alive else '（+0x10=0，可能已销毁）'))
    return best[0] if best else 0


# ---------------------------------------------------------------------------
# 弹药（v16）：ShootingComponent +0x80 → +0x18 Weapon → +0xB8 FloatRef → +0x34
# ---------------------------------------------------------------------------
def shoot_weapon(p, sc):
    """从 ShootingComponent 找出当前装备的 Weapon 对象；读不到返回 0。

    实测（三次切枪）：SC 实例地址从头到尾不变，只有 `+0x80` 后面那个对象换了、
    进而 `+0x18` 指向新的 Weapon。所以**每帧重读**这条链就自然跟随切枪，
    不需要脚本为切枪做任何额外动作。
    """
    a = q(p, sc + 0x80) if sc else None
    return q(p, a + 0x18) if a else 0


def weapon_chain(p, sc):
    """一次读完弹药链：`+0x80` 持有者 → `+0x18` (Weapon) → `+0xB8` (FloatRef)。

    返回 (持有者, weapon, weapon类名, floatref)。v16.3 抽出来是为了：
      ① 一帧只读一遍 —— 原来 read_ammo / read_weapon / 自检各读一次，热路径上读三遍；
      ② 链断时能把 `+0x80 / +0x18` 的原始值打进日志和自检 —— 到底是"锚点死了"
         还是"这枪的链不一样"，看地址就能分清，不用再猜。
    """
    a = q(p, sc + 0x80) if sc else 0
    if not (a and 0x10000 < a < 0x7FFFFFFFFFFF):
        return a or 0, 0, None, 0
    wp = q(p, a + 0x18)
    if not (wp and 0x10000 < wp < 0x7FFFFFFFFFFF):
        return a, 0, None, 0
    kw = klass_name(p, wp)
    fr = q(p, wp + 0xB8) if kw == 'Weapon' else 0
    return a, wp, kw, fr


def read_ammo(p, sc, chain=None):
    """返回 (弹匣, 备弹)，读不到的项是 None（绝不是 0）。

    切枪那一瞬间 Weapon 正在销毁重建，这里会返回 None —— 调用方必须保留上次有效值，
    并把 ammo_valid 写 0。**绝不能把 None 落成 0**，否则网页会当成空仓触发输出。
    `chain` 可传入本帧已经读过的 weapon_chain()，省掉重复解链。
    """
    _a, wp, kw, fr = chain if chain else weapon_chain(p, sc)
    if kw != 'Weapon':
        return None, None
    mag = p.f32(fr + 0x34) if fr else None
    sp1 = q(p, wp + 0xC0)
    sp2 = q(p, sp1 + 0x10) if (sp1 and 0x10000 < sp1 < 0x7FFFFFFFFFFF) else None
    spare = p.f32(sp2 + 0x78) if (sp2 and 0x10000 < sp2 < 0x7FFFFFFFFFFF) else None
    # 注意这里必须写 if，不能写 `mag or None`：弹匣真的是 0 的时候不能被吞掉。
    if not (_finite(mag) and 0.0 <= mag <= 999.0):
        mag = None
    if not (_finite(spare) and 0.0 <= spare <= 9999.0):
        spare = None
    return mag, spare


def read_weapon(p, sc, chain=None):
    """返回 (是否自动, rpm)，读不到的项是 None（v16.1）。

    `+0x100` byte：自动武器 = 1、手枪 = 0（实测。别用 `+0x10C`，那个会反向翻转）
    `+0x28` → FloatRef `+0x10` → FloatSO `+0x78`：射速（手枪 400，自动 1200）

    这两个字段只用于"射速 → 射击频率"和"连发压渐强"，不参与开枪判定，
    所以读不到不是错误，交给 is_automatic / rpm 落 0 让网页回落到手枪基准。
    """
    _a, wp, kw, _fr = chain if chain else weapon_chain(p, sc)
    if kw != 'Weapon':
        return None, None
    b = p.read(wp + 0x100, 1)                 # P 类只有 read/u64/f32，没有 u8
    auto = (1 if b[0] else 0) if b else None
    fr = q(p, wp + 0x28)
    so = q(p, fr + 0x10) if (fr and 0x10000 < fr < 0x7FFFFFFFFFFF) else 0
    rpm = p.f32(so + 0x78) if (so and 0x10000 < so < 0x7FFFFFFFFFFF) else None
    if not (_finite(rpm) and 50.0 <= rpm <= 3000.0):
        rpm = None
    return auto, rpm


def ok_shoot(p, sc):
    """弹药锚点**还在不在**（v16）。
    不能因此判"锚点失效"去做 2 秒的全堆扫。弹药读不到是 read_ammo 的事，
    它返回 None，由 ammo_valid 告诉网页"这一帧不算"。
    """
    return bool(sc) and klass_name(p, sc) == 'ShootingComponent'


def pick_shoot(p, inst, quiet=False, strict=True):
    """在候选里挑真正的 ShootingComponent（v16）。

    三重校验（实测 8 个候选只有 1 个通过，其余是 RuntimeType 引用、已销毁槽位、
    `+0x80` 指向别的东西）：
      ① `+0x80 → +0x18` 的类名是 Weapon
      ② `Weapon +0xB8` 的类名是 FloatRef
      ③ `FloatRef +0x34` 的弹匣值在 0~999
    strict=True（初始扫描）三项必须全过；strict=False（重定位兜底）允许只过类名，
    因为可能正好卡在切枪那一瞬间 —— 宁可先挂上一个暂时读不到弹药的锚点，
    也不要为了"完美"再扫一遍全堆。
    """
    best = []
    for o in inst:
        if not q(p, o):
            continue
        wp = shoot_weapon(p, o)
        kw = klass_name(p, wp) if wp else None
        fr = q(p, wp + 0xB8) if (wp and kw == 'Weapon') else 0
        kf = klass_name(p, fr) if fr else None
        mag, spare = read_ammo(p, o)
        score = 0
        if kw == 'Weapon':
            score += 2
        if kf == 'FloatRef':
            score += 2
        if mag is not None:
            score += 2
        if spare is not None:
            score += 1
        if native_alive(p, o):
            score += 1
        best.append((score, o, kw, kf, mag))
    best.sort(reverse=True)
    if not quiet:
        for b in best:
            log('        Ammo（弹药）候选 0x%X  匹配分=%d  Weapon=%s  FloatRef=%s  弹匣=%s'
                % (b[1], b[0], b[2] or '-', b[3] or '-', num(b[4], 0, 1)))
    if not best:
        return 0
    top = best[0]
    # 严格模式（初始扫描）要武器链整条通；宽松模式（重定位 / 后台追）只要"看起来还活着"，
    # 因为切枪那一瞬间武器链一定是断的 —— 但分数 0（类名对、+0x10=0、链全无）是死槽位，不要。
    return top[1] if top[0] >= (6 if strict else 1) else 0


def ct_at(p, obj, off):
    """CT 同款三级链：组件 +off → FloatRef +0x10 → FloatSO +0x78。

    off=0x18 是当前值（刺激度/腐化度都用这条），off=0x20 是组件里第二个 Float 参数
    （两个组件实测都是 100.0，疑似上限/满值，但语义未被游戏界面证实）。
    任何一跳读不到都返回 None（以前返回 0.0，会把"读失败"伪装成"真的是 0"）。
    """
    a = q(p, obj + off) if obj else None
    b = q(p, a + 0x10) if a else None
    return p.f32(b + 0x78) if b else None


def ct_value(p, obj):
    """CT 表用的那条链（+0x18）"""
    return ct_at(p, obj, 0x18) if obj else None


def read_all(p, stim, corr):
    """3 项原始观测（可能含 None）：stim 直读 / corr CT 链 / stim CT 链

    v15.7 起不再读 Stim+0xE4：实测它已越出对象边界，落在相邻 UI 对象里，
    那个 100.0 不是刺激度上限，所以把"假 Max"整条去掉。
    """
    return (p.f32(stim + 0x54) if stim else None,
            ct_value(p, corr) if corr else None,
            ct_value(p, stim) if stim else None)


def ok_stim(p, obj):
    """这个实例现在**真的能用**吗（v15.9）。

    这是 v15.8 那个死循环的根：重定位结束后只用 `klass_name(...) == 'StimulationComponent'`
    判断成功，而"半死实例"（`+0x54` 有旧值、`+0x18` 链已断）类名一直是好的，
    于是被当成修好了 → 150ms 后又判失效 → 再重扫，永远出不来。
    现在和主循环的判定完全同一口径：类名对 + 直读有值 + CT 链读得到。
    """
    if not obj or klass_name(p, obj) != 'StimulationComponent':
        return False
    return _finite(p.f32(obj + 0x54)) and _finite(ct_value(p, obj))


def ok_corr(p, obj):
    """腐化度实例能不能用：类名对 + 三级链读得到（腐化度没有第二条路）。"""
    if not obj or klass_name(p, obj) != 'CorruptionComponent':
        return False
    return _finite(ct_value(p, obj))


def wait_ok_stim(p, obj, tries=4, gap=0.05):
    """ok_stim 的重试版（v15.9）。

    刚进关卡的瞬间，类名已经对但链还没初始化好很常见 —— 那种情况下不该立刻判"修坏了"
    去做 2~8 秒的全堆扫。给 200ms 复读几次：真·半死实例一直不过，瞬时抖动第二三次就过了。
    """
    for _ in range(tries):
        if ok_stim(p, obj):
            return True
        time.sleep(gap)
    return False


def wait_ok_corr(p, obj, tries=3, gap=0.05):
    for _ in range(tries):
        if ok_corr(p, obj):
            return True
        time.sleep(gap)
    return False


# ---------------------------------------------------------------------------
# 校验层：Stim 三条 / Corr 四条，都用同一套 Check 结构
# ---------------------------------------------------------------------------
Check = collections.namedtuple('Check', 'ok name detail')


def mark(ok):
    if PLAIN:
        return {True: 'OK', False: 'NG', None: '?'}[ok]
    return {True: '✓', False: '✗', None: '·'}[ok]


def num(v, width=8, prec=3):
    """读失败/NaN/Inf 一律显示 --，绝不显示 0.000 冒充真值"""
    if v is None or not math.isfinite(v):
        return '%*s' % (width, '--')
    return '%*.*f' % (width, prec, v)


def in_range(v, lo, hi):
    """None -> None（读不到）；NaN/Inf 或越界 -> False"""
    if v is None:
        return None
    if not math.isfinite(v):
        return False
    return lo <= v <= hi


def probe_stim(p, stim, obs=None):
    """刺激度：类名 + 值域"""
    if not stim:
        return [Check(None, 'Stim（刺激度）实例', '未定位')]
    s, _c, _st = read_all(p, stim, None) if obs is None else obs
    kn = klass_name(p, stim)
    return [Check(kn == 'StimulationComponent', 'Stim（刺激度）类名', kn or '读不到'),
            Check(in_range(s, 0.0, 100.0), 'Stim（刺激度）值域', num(s, 0, 3))]


def probe_corr(p, corr):
    """腐化度：类名 + 三级链通 + 值域 + 指纹（+0x48 = 34.0）

    腐化度没有第二条读法（CT 表只有一个 CORB 条目），所以做不了双路对拍；
    这四条是同一套框架里能搬过来的全部。
    """
    if not corr:
        return [Check(None, 'Corr（腐化度）实例', '未定位')]
    kn = klass_name(p, corr)
    a = q(p, corr + 0x18)
    ka = klass_name(p, a) if a else None
    b = q(p, a + 0x10) if a else None
    kb = klass_name(p, b) if b else None
    chain = (ka == 'FloatRef' and kb == 'FloatSO') if (ka or kb) else None
    v = p.f32(b + 0x78) if (b and chain) else None
    fp = p.f32(corr + 0x48)
    return [Check(kn == 'CorruptionComponent', 'Corr（腐化度）类名', kn or '读不到'),
            Check(chain, 'Corr（腐化度）链', '%s / %s' % (ka or '-', kb or '-')),
            Check(in_range(v, 0.0, 100.0), 'Corr（腐化度）值域', num(v, 0, 3)),
            Check(None if fp is None else abs(fp - 34.0) <= 0.5, 'Corr（腐化度）指纹 +0x48',
                  num(fp, 0, 1))]


def probe_ct(obs):
    """刺激度双路对拍：+0x54 直读 与 CT 链读数一致"""
    s, _c, st = obs
    if s is None or st is None:
        return [Check(None, 'CT 双路对拍（交叉校验）', '读不到')]
    ok = abs(s - st) <= max(0.01, 0.001 * abs(s))
    return [Check(ok, 'CT 双路对拍（交叉校验）', '%s / %s' % (num(s, 0, 3), num(st, 0, 3)))]


LINK = {'miss': 0, 'since': 0.0, 'a': 0, 'wp': 0, 'kw': None, 'hard': False}


def feed_link(chain):
    """每帧把弹药链的"断没断"记下来（v16.3）。

    为什么必须记：切枪后 SC 锚点可能已经死了，但旧对象内存没被复用时类名照样读得出来，
    `ok_shoot()` 会一直为真 —— 重定位链路一次都不会触发。所以要单独跟踪"链断了多久"。

    `hard` 是"这次断链已经升级过一次重定位"的标记：链恢复就清掉。
    没有它的话，同一个死锚点会每隔 7 秒把重定位再触发一次，白扫。
    """
    a, wp, kw, _fr = chain
    if kw == 'Weapon':
        if LINK['miss'] >= WP_GRACE:
            log('弹药链恢复（Weapon 读回来了）', '完成')
        LINK['miss'] = 0
        LINK['hard'] = False
        return
    if LINK['miss'] == 0:
        LINK['since'] = time.time()
    LINK['miss'] += 1
    LINK['a'], LINK['wp'], LINK['kw'] = a, wp, kw


def probe_ammo(p, sc):
    """弹药（v16）：锚点类名 + Weapon/FloatRef 两级链 + 弹匣值域。

    切枪那一瞬间链会短暂断一下（Weapon 正在重建），那不算异常 —— 这时弹药读不到，
    已经由 ammo_valid=0 告诉网页"这一帧别判"。所以这里"链断"只在锚点本身有问题时
    才算红，避免每秒刷一条假告警。

    v16.3：链断时把断了几秒 + `+0x80 / +0x18` 的原始地址一起打出来。
    截图里"切枪中（Weapon 重建），这一帧不判定"挂一整局就是因为看不到这些数字。
    """
    if not sc:
        return [Check(None, 'Ammo（弹药）锚点', '未定位')]
    kn = klass_name(p, sc)
    if kn != 'ShootingComponent':
        return [Check(False, 'Ammo（弹药）锚点', kn or '读不到')]
    a, wp, kw, fr = weapon_chain(p, sc)
    kf = klass_name(p, fr) if fr else None
    mag, spare = read_ammo(p, sc, (a, wp, kw, fr))
    if kw != 'Weapon':
        dur = (time.time() - LINK['since']) if LINK['miss'] else 0.0
        head = '切枪中' if dur < WP_GRACE_S else '链断'
        return [Check(True, 'Ammo（弹药）锚点', 'ShootingComponent'),
                Check(None, 'Ammo（弹药）链',
                      '%s %.1fs：+0x80=0x%X（klass=%s）→ +0x18=0x%X'
                      % (head, dur, a, kw or '-', wp)),
                Check(None, 'Ammo（弹药）值域', '--')]
    chain = True if kf == 'FloatRef' else False
    return [Check(True, 'Ammo（弹药）锚点', 'ShootingComponent'),
            Check(chain, 'Ammo（弹药）链', '%s / %s' % (kw, kf or '-')),
            Check(in_range(mag, 0.0, 999.0), 'Ammo（弹药）值域',
                  '%s%s' % (num(mag, 0, 1), '' if spare is None else '  备弹 %s' % num(spare, 0, 1)))]


def probe_all(p, stim, corr, obs, sc=0):
    return (probe_stim(p, stim, obs) + probe_corr(p, corr) + probe_ct(obs)
            + probe_ammo(p, sc))


def check_badge(checks):
    """数值行尾的浓缩状态：✓ 全绿 / ✗ N 项异常 / · N 项未知（明细在「自检」块里）"""
    bad = sum(1 for c in checks if c.ok is False)
    if bad:
        return '%s %d 项异常' % (mark(False), bad)
    unk = sum(1 for c in checks if c.ok is None)
    if unk:
        return '%s %d 项未知' % (mark(None), unk)
    return mark(True)


def value_row(state, obs, checks=None, mag=None, mag_ok=True):
    """底部唯一一行：数值原地刷新，字段带中文括号，行尾是自检徽章。

    窄窗口（<100 列）自动退回不带中文的短格式，免得中文括号把数值和徽章挤掉。
    读不到时显示 --（不是 0）—— 0 是个有意义的值，写 0 会骗人。
    """
    s, c, _st = obs
    if WIDTH >= 100:
        line = ('  [%s]  Stim（刺激度）%s  %s  Corr（腐化度）%s'
                % (state, num(s, 8, 3), SEP, num(c, 8, 3)))
        if mag is not None:
            line += '  %s  弹匣%s' % (SEP, num(mag, 5, 0) if mag_ok else '   --')
    else:
        line = ('  [%s]  Stim%s %s Corr%s'
                % (state, num(s, 9, 3), SEP, num(c, 9, 3)))
        if mag is not None:
            line += ' %s Ammo%s' % (SEP, num(mag, 4, 0) if mag_ok else '  --')
    if checks is not None:
        line += '  %s  %s' % (SEP, check_badge(checks))
    return line


def state_text(grid_state, corr, ammo=True, link=True):
    """数值行前缀（v15.8 / v16 / v16.3）：缺哪个就写哪个，不再一律假装"可用"。

    `link=False`（v16.3）= 弹药链断超过 WP_GRACE_S 秒，视觉上和"未定位"分开报，
    一眼能看出是"锚点没了"还是"锚点还在但武器链断了"。
    """
    if grid_state != STATE_READY:
        return STATE_TEXT[grid_state]
    miss = []
    if not corr:
        miss.append('半可用')
    if not ammo:
        miss.append('缺弹药')
    elif not link:
        miss.append('弹药失联')
    return '·'.join(miss) if miss else STATE_TEXT[grid_state]


NAME_W = 26          # 自检项名补齐宽度（最长项 = 'CT 双路对拍（交叉校验）'）

HINT = {'Stim（刺激度）类名': '可能选错了组件实例，或读档后实例已失效',
        'CT 双路对拍（交叉校验）': 'CT 链和直读对不上，Corr（腐化度）走同一条链，读数不可信',
        'Corr（腐化度）类名': '可能选错了组件实例，或读档后实例已失效',
        'Corr（腐化度）链': '腐化度那条 CT 链断了，Corr 读数不可信',
        'Corr（腐化度）值域': '腐化度读到了越界值（NaN 或超出 0~100）',
        'Corr（腐化度）指纹 +0x48': '指纹不是 34.0，可能选错了组件实例',
        'Ammo（弹药）锚点': 'ShootingComponent 锚点失效了，按 U 重新扫一次',
        'Ammo（弹药）链': '弹药链断了：看 +0x80 / +0x18 的原始地址，'
                       '锚点还在的话桥接会自动重找（2 秒起）',
        'Ammo（弹药）值域': '弹匣值超出 0~999，读到的是垃圾数据，这一帧被丢掉了'}


def print_ready_block(pid, cell, stim, corr, vt_s, vt_c, checks, dt=None, sc=0, vt_x=0):
    """就绪区块：连接 / 组件 / 自检 / 数值 四块，块间空行。

    「数值」是带横线的独立区，区头写清刷新频率和注意事项，下面只留一行数值
    （由主循环每秒原地刷新），行尾是浓缩自检徽章。
    """
    head = '桥接已就绪 —— 现在去 XToys 开脚本 / 刷新组件就行'
    if dt:
        head += '（定位用时 %.0f 秒）' % dt
    rule('可用' if corr else '半可用', head)
    note('拖选即复制（松手约 0.7 秒自动继续）  %s  手动 Enter / 右键  %s  按 U 强制重扫  %s  '
         '停止 Ctrl+C' % (SEP, SEP, SEP), indent=2)

    section('连接')
    kv('进程', '%s   pid %d' % (PROC, pid))
    kv('读取地址', 'CelSector.exe + 0x%X   →   0x%X' % (CELL_RVA, cell))

    section('组件')
    kv('Stim（刺激度）', '0x%X   直读 组件+0x54   vtable 0x%X' % (stim, vt_s))
    if corr:
        kv('Corr（腐化度）', '0x%X   CT 链 +0x18 → +0x10 → +0x78   vtable 0x%X'
           % (corr, vt_c or 0))
    else:
        kv('Corr（腐化度）', '未定位 —— 后台逐级扩大窗口找；按 U 可强制全扫')
        note('%s  腐化度还没出现：网页端已收到"腐化度无效"标志，'
             '这一段不会拿旧值触发高潮。刺激度不受影响。' % mark(None), indent=4)
    if sc:
        kv('Ammo（弹药）', '0x%X   +0x80 → Weapon → +0xB8 → +0x34   vtable 0x%X'
           % (sc, vt_x or 0))
    else:
        kv('Ammo（弹药）', '未定位 —— 开枪不会触发；按 U 重新扫')
        note('%s  桥接没找到 ShootingComponent：网页端会一直收到 ammo_valid=0，'
             '这一段**不会**开枪输出。按 U 重扫。' % mark(False), indent=4)

    section('自检')
    for c in checks:
        note('%s  %s  %s' % (mark(c.ok), pad(c.name, NAME_W), c.detail))

    section_rule('数值', '每秒刷新 · 窗口别关 · 按 U 重扫')



def _finite(v):
    return v is not None and math.isfinite(v)


class Cell(object):
    """格子里的数值缓存（v15.8）。

    v15.7 以前读失败统一落 0.0，网页侧 keepCorr() 分不清"没定位"和"真的是 0"：
    读档丢掉 Corr → 网页收到 0 → Corr 恢复成 0.37 时被判"上升"→ 误喷 3 秒高潮。
    现在失败的项**保留上次有效值**，另用 corr_valid 告诉网页"这一帧的数不可信"，
    由网页自己决定跳过判定，而不是拿 0 当真值。
    """

    def __init__(self):
        self.stim = 0.0
        self.corr = 0.0
        self.stim_ct = 0.0
        self.corr_valid = 0.0
        self.mag = 0.0
        self.spare = 0.0
        self.ammo_valid = 0.0
        self.spare_valid = 0.0
        # +0x34 起三格：自动武器 / 射速 / 武器字段有效
        self.auto = 0.0
        self.rpm = 0.0
        self.gun_valid = 0.0

    def feed(self, obs):
        """obs = (刺激度直读, 腐化度CT链, 刺激度CT链)，任意项可为 None / NaN。"""
        s, c, st = obs
        if _finite(s):
            self.stim = s
        if _finite(st):
            self.stim_ct = st
        if _finite(c):
            self.corr = c
            self.corr_valid = 1.0
        else:
            self.corr_valid = 0.0
        return self.values()

    def feed_ammo(self, mag, spare):
        """弹匣/备弹（v16）：读不到就保留上次有效值 + 把 valid 落 0。

        为什么不能落 0：网页把"弹匣 = 0"当成空仓，会直接喷一段空仓输出。
        切枪那一两秒正好读不到，落 0 就是每切一次枪白喷一次。
        """
        if mag is None:
            self.ammo_valid = 0.0
        else:
            self.mag = mag
            self.ammo_valid = 1.0
        if spare is None:
            self.spare_valid = 0.0
        else:
            self.spare = spare
            self.spare_valid = 1.0

    def values(self):
        return [self.stim, self.corr, self.stim_ct, 0.0]

    def ammo_cells(self):
        """格子里弹药那四格，**按格子里的顺序**：有效 / 弹匣 / 备弹 / 有效。

        顺序必须和 XToys 的 monitor 偏移对齐：+0x24 有效、+0x28 弹匣、+0x2C 备弹、+0x30 备弹有效。
        """
        return (self.ammo_valid, self.mag, self.spare, self.spare_valid)

    def feed_weapon(self, auto, rpm):
        """单发 / 连发 + 射速。

        只要这两个字段，**不要武器身份** —— 射击判定已经改成"弹匣数变了就出一枪"，
        不需要知道换没换枪。读不到的项保留旧值，由 gun_valid 告诉网页这一帧算不算。
        """
        if auto is not None:
            self.auto = 1.0 if auto else 0.0
        if rpm is not None:
            self.rpm = rpm
        self.gun_valid = 1.0 if (auto is not None and rpm is not None) else 0.0

    def gun_cells(self):
        """+0x34 起三个 float，**顺序必须和格子表一致**。

        +0x34 自动武器 / +0x38 射速 / +0x3C 武器字段有效
        """
        return (self.auto, self.rpm, self.gun_valid)



LAST_TIMING = []      # 上一次全量扫描各阶段的耗时（秒）


def rescan(p):
    """全量定位，带进度提示。返回 (stim, corr, sc, 用时)

    `timing` 把 名字 / klass / vtable / 实例 四步各自耗时记进 LAST_TIMING，
    冷启动慢时日志里能直接看出是哪一步，而不是只知道"很久"。
    """
    global LAST_TIMING
    t0 = time.time()
    if FORCE_FAIL:                       # 自检用：立刻返回失败，不等真扫描
        return 0, 0, 0, 0.0
    timing = []
    with Busy('全量扫描内存'):
        r = locate_many(p, ['StimulationComponent', 'CorruptionComponent',
                            'ShootingComponent'], verbose=False, timing=timing)
        stim = pick_stim(p, r['StimulationComponent'])
        corr = pick_corr(p, r['CorruptionComponent'])
        sc = pick_shoot(p, r['ShootingComponent'])      # 弹药锚点，strict
    LAST_TIMING = timing
    return stim, corr, sc, time.time() - t0


def timing_text():
    """'名字 9 / klass 12 / vtable 8 / 实例 5'，没有记录时返回空串。"""
    return ' / '.join('%s %.0f' % (k, v) for k, v in LAST_TIMING)


def safe_rescan(p):
    """扫描中游戏被关 / 内存读失败不应抛 traceback，转成"没找到"交给菜单。"""
    try:
        return rescan(p)
    except Exception as e:
        log('扫描过程读内存失败（游戏可能刚被关掉）：%s' % e, '失败')
        return 0, 0, 0, 0.0


def near_find(p, old, vtable, name, window=0x8000000):
    """读档后实例通常还在同一片堆里：只在附近找，秒级"""
    if not vtable or not old:
        return 0
    hits = [h for h in ptr_hits(p, [vtable], old - window, old + window)
            if klass_name(p, h) == name]
    if name == 'StimulationComponent':
        return pick_stim(p, hits)
    if name == 'ShootingComponent':
        # strict=False：重定位这一刻可能正好在切枪，武器链断一下不该让整次重定位失败
        return pick_shoot(p, hits, strict=False)
    return pick_corr(p, hits)


def chase_shoot(p, stim, sc_hint, vt_x, win):
    """弹药锚点没找到时的后台搜索（v16）。

    和 chase_corr 同款：只在锚点附近扫一段窗口（几十~一百多毫秒），扫不到就退避，
    绝不为它做全堆扫 —— 全堆扫要 2.5 秒，会把刺激度的上报一起冻住。
    真找不到就等下一次、或者用户按 U。
    """
    if not vt_x:
        return 0
    anchor = sc_hint or stim
    if not anchor:
        return 0
    hits = [h for h in ptr_hits(p, [vt_x], anchor - win, anchor + win)
            if klass_name(p, h) == 'ShootingComponent']
    return pick_shoot(p, hits, quiet=True, strict=False)


def chase_corr(p, stim, corr, vt_c, win):
    """只找腐化度，不惊动刺激度（v15.8 起，v15.9 加逐级窗口）。

    只扫一段 ±win 的窗口，win 由调用方逐级放大（4MB → 16MB → 64MB）：
    先在最可能的位置用最小代价试，找不到再扩大。这样"腐化度一直没建好"的场景里，
    绝大多数时间只是几十毫秒的窗口扫，不会把刺激度的上报卡住。
    也不在这里做全堆扫（那要 2 秒以上，会把刺激度一起冻住）——
    真找不到就等退避后的下一次，或者用户按 U 强制全扫。
    """
    if not vt_c:
        return 0
    anchor = corr or stim               # 有旧地址就用旧地址，没有就拿刺激度当锚点
    if not anchor:
        return 0
    hits = [h for h in ptr_hits(p, [vt_c], anchor - win, anchor + win)
            if klass_name(p, h) == 'CorruptionComponent']
    return pick_corr(p, hits, quiet=True)


def relocate_by_vtable(p, vt_s, vt_c, vt_x=0):
    """用缓存的 vtable 全堆扫一遍（实测 17 秒），比完整重扫（~72 秒）快 4 倍。

    读档后新实例可能离旧地址几 GB 远（本次实测漂了 8.4 GB），near_find 的
    ±128MB 窗口必然扑空；但类对象不随读档重建，vtable 一定还是同一个。
    返回 (stim, corr, sc)；vtable 本身失效（游戏重启）时全是 0，交给完整重扫。
    """
    vts = [v for v in (vt_s, vt_c, vt_x) if v]
    if not vts:
        return 0, 0, 0
    hits = ptr_hits(p, vts, 0, 1 << 47)
    stims = [h for h in hits if klass_name(p, h) == 'StimulationComponent']
    corrs = [h for h in hits if klass_name(p, h) == 'CorruptionComponent']
    shoots = [h for h in hits if klass_name(p, h) == 'ShootingComponent']
    return (pick_stim(p, stims), pick_corr(p, corrs),
            pick_shoot(p, shoots, strict=False))


def fast_relocate(p, vt_s, vt_c, vt_x=0):
    """vtable 快路径，带进度提示；读内存出错就当没找到。"""
    if FORCE_FAIL:
        return 0, 0, 0, 0.0
    t0 = time.time()
    try:
        with Busy('全堆扫描（vtable 快路径）'):
            stim, corr, sc = relocate_by_vtable(p, vt_s, vt_c, vt_x)
    except Exception as e:
        log('vtable 快路径读内存失败：%s' % e, '失败')
        return 0, 0, 0, 0.0
    return stim, corr, sc, time.time() - t0


class Grid(object):
    """负责往固定格子里写 values + 心跳 + 就绪状态 + 腐化度/弹药有效标志"""

    def __init__(self, h, cell):
        self.h = h
        self.cell = cell
        self.hb = 0
        self.got = ctypes.c_size_t(0)
        self.state = STATE_SCAN
        self.vals = [0.0, 0.0, 0.0, 0.0]
        self.corr_valid = 0.0
        self.ammo = (0.0, 0.0, 0.0, 0.0)     # ammo_valid / 弹匣 / 备弹 / spare_valid（格子顺序）
        self.gun = (0.0, 0.0, 0.0)           # +0x34 起三格：自动 / 射速 / 有效

    def put(self, state=None, vals=None, corr_valid=None, ammo=None, gun=None):
        if state is not None:
            self.state = state
        if vals is not None:
            self.vals = vals
        if corr_valid is not None:
            self.corr_valid = 1.0 if corr_valid else 0.0
        if ammo is not None:
            self.ammo = ammo
        if gun is not None:
            self.gun = gun
        ready = 1.0 if self.state == STATE_READY else 0.0
        # 非就绪时有效位一律写 0，但数值保留（网页那边不该拿旧值判定）
        ammo = self.ammo if ready else (0.0, self.ammo[1], self.ammo[2], 0.0)
        gun = self.gun if ready else (self.gun[0], self.gun[1], 0.0)
        raw = b''.join(ctypes.c_float(v) for v in self.vals)
        raw += MAGIC.to_bytes(4, 'little') + self.hb.to_bytes(4, 'little')
        raw += struct.pack('<f', ready) + int(self.state).to_bytes(4, 'little')
        raw += struct.pack('<f', self.corr_valid)                  # +0x20
        raw += b''.join(struct.pack('<f', v) for v in ammo)        # +0x24 起弹药四件套
        raw += b''.join(struct.pack('<f', v) for v in gun)         # +0x34 起自动 / 射速 / 有效
        k32.WriteProcessMemory(self.h, ctypes.c_void_p(self.cell), raw, len(raw),
                               ctypes.byref(self.got))
        self.hb = (self.hb + 1) & 0x7FFFFFFF


def drain_keys():
    """丢掉控制台输入队列里的残余按键（v15.9）。

    场景：重扫是同步阻塞的，扫描期间按的 U 全都躺在输入队列里；扫完回到主循环，
    1Hz 的按键检查会把它们逐个读出来 → 又扫一遍 → 再扫一遍。
    用户"等不耐烦连按十下"就变成了十次重扫。
    现在每次扫描前后都清一次队列，连按只生效一次。

    有选区时不清：那一下回车正被 conhost 的选区处理用着（自动复制），抢了会复制失败。
    """
    try:
        st = selection_state()
        if st is not None and st[0]:
            return
        h = k32.GetStdHandle(STD_INPUT_HANDLE)
        if h and h not in (-1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
            k32.FlushConsoleInputBuffer(h)
    except Exception:
        pass


def take_key():
    """非阻塞取一个按键（大写）；没有可读的 / 不该读时返回 None（v15.8）。

    只在真控制台、且失败菜单没在等键时读 —— 否则会和 ask_retry 的 getwch() 抢键。
    conhost 有选区时按键会被它先吃掉（QuickEdit），这是系统行为，恢复输出后再按一次。
    """
    if MENU_ACTIVE or not STDIN_TTY:
        return None
    try:
        while msvcrt.kbhit():
            ch = msvcrt.getwch()
            if ch in ('\x00', '\xe0'):      # 功能键/方向键：后面还有一个字节，一起吃掉
                if msvcrt.kbhit():
                    msvcrt.getwch()
                continue
            if ch < ' ':                    # 其余控制字符（Ctrl+C 等）忽略，交给系统处理
                continue
            return ch.upper()
    except Exception:
        return None
    return None



def any_key():
    """启动前检查失败时用：任意键退出，不留 R/Q 菜单

    由 bat 启动时（XTOYS_BAT=1）直接返回，交给 bat 的 pause 统一收尾，
    免得"按任意键"要按两次。
    """
    global MENU_ACTIVE
    if os.environ.get('XTOYS_BAT') == '1':
        return
    blank()
    note('（按任意键退出）')
    MENU_ACTIVE = True
    try:
        import msvcrt
        msvcrt.getwch()
    except Exception:
        try:
            input()
        except Exception:
            pass
    finally:
        MENU_ACTIVE = False


def precheck():
    """启动前的唯一一次检查：没开游戏就当场报错退出，不自动反复轮询。

    返回 pid；没找到返回 None（调用方直接退出）。
    """
    pid = find_pid()
    if pid:
        return pid
    with LOCK:
        erase_line()
        _w('-' * WIDTH + '\n')
    log('未检测到游戏，请打开游戏后重试。', '失败')
    blank()
    note('正确顺序：先启动 CelSector.exe，进到能开枪的界面，再双击 启动桥接.bat。')
    note('要找的进程：%s' % PROC)
    with LOCK:
        _w('-' * WIDTH + '\n')
    any_key()
    return None


def wait_for_game():
    """重连时用：游戏没开着就弹 R / Q 菜单，不再傻等 2 分钟。"""
    global USED_ARGV_PID
    if len(sys.argv) > 1 and not USED_ARGV_PID and not FORCE_NOGAME:
        USED_ARGV_PID = True
        return int(sys.argv[1])
    while True:
        pid = find_pid()
        if pid:
            return pid
        if ask_retry('游戏没开着（或进程还没起来）',
                     ['找不到 %s。' % PROC,
                      '先把游戏打开、进到能开枪的界面，再按 R 重新连接。'],
                     '游戏已打开，重新连接') == 'Q':
            quit_msg()
            return None


def connect():
    """找游戏 → 开进程 → 算固定格子。任何失败都弹菜单，Q 才返回 None。"""
    while True:
        pid = wait_for_game()
        if pid is None:
            return None
        log('目标进程 pid=%d' % pid, '完成')

        h = k32.OpenProcess(0x0400 | 0x0010 | 0x0020 | 0x0008, False, pid)
        if not h:
            err = ctypes.get_last_error()
            tip = ('游戏是管理员权限：右键本 bat → 以管理员身份运行，再按 R'
                   if err == 5 else '权限不足，试试右键以管理员身份运行')
            if ask_retry('打不开游戏进程（OpenProcess err=%d）' % err,
                         [tip, '游戏版本不对或进程已退出时也会这样。'],
                         '处理好后重新连接游戏') == 'Q':
                quit_msg()
                return None
            continue

        try:
            p = P(pid)
        except Exception as e:
            if ask_retry('读取游戏内存失败：%s' % e,
                         ['游戏可能刚好被关掉了。重开游戏后按 R。'],
                         '重新连接游戏') == 'Q':
                quit_msg()
                return None
            continue

        try:
            mods = [r for r in module_ranges(p) if r[2] == PROC]
        except Exception:
            mods = []
        if not mods:
            if ask_retry('没找到 CelSector.exe 模块',
                         ['游戏可能还在加载，或者进程刚被关掉。',
                          '进到能开枪的界面后按 R 重新连接。'],
                         '重新连接游戏') == 'Q':
                quit_msg()
                return None
            continue

        cell = mods[0][0] + CELL_RVA
        grid = Grid(h, cell)
        log('XToys 读这里（Module 方式）：CelSector.exe + 0x%X  =  绝对地址 0x%X'
            % (CELL_RVA, cell), '完成')
        return pid, h, p, cell, grid


def main():
    global WIDTH
    title('CelSector  ×  XToys Bridge   %s' % VERSION,
          '先启动游戏，再双击 启动桥接.bat\n'
          '运行中出错会给选择菜单：R = 重试，Q = 退出（单键，不用回车）')

    if not precheck():
        return 1

    conn = connect()
    if not conn:
        return 0
    pid, h, p, cell, grid = conn
    reconnect = False

    while True:                                # 会话循环：断线 / 重定位失败后回到这里
        if reconnect:
            conn = connect()
            if not conn:
                return 0
            pid, h, p, cell, grid = conn
            reconnect = False

        # ---- 初始扫描：失败给 R / Q，可反复重试 ----
        while True:
            grid.put(STATE_SCAN)
            log('开始扫描内存定位组件（%s），请等待~' % SCAN_HINT, '扫描中')
            stim, corr, sc, dt = safe_rescan(p)
            if stim:
                break
            grid.put(STATE_FAIL)               # 网页 state=3 / ready=0
            if ask_retry('扫描失败：游戏里还没有刺激度组件实例',
                         ['常见原因：还停在存档选择 / 主菜单 / 加载画面，或刚读档还没进关。',
                          '这不是脚本坏了。进游戏到能开枪的界面，再按 R 重扫。'],
                         '进入游戏后重新扫描') == 'Q':
                quit_msg()
                return 0
            cur = find_pid()
            if cur != pid:
                log('游戏进程变了（%s），重新连接游戏……'
                    % ('进程已退出' if not cur else 'pid %d → %d' % (pid, cur)), '加载中')
                conn = connect()
                if not conn:
                    return 0
                pid, h, p, cell, grid = conn

        vt_s = q(p, stim)
        vt_c = q(p, corr) if corr else 0
        vt_x = q(p, sc) if sc else 0
        if not sc:                                 # 弹药锚点没定位到要说清楚
            log('弹药锚点（ShootingComponent）没定位到 —— 开枪不会有输出；按 U 重扫', '警告')
        tt = timing_text()
        log('定位用时 %.0f 秒%s，开始上报数值' % (dt, '（%s）' % tt if tt else ''), '完成')
        obs = read_all(p, stim, corr)
        checks = probe_all(p, stim, corr, obs, sc)
        buf = Cell()                                  # 格子数值缓存（失败保留旧值）
        buf.feed(obs)
        chain0 = weapon_chain(p, sc) if sc else (0, 0, None, 0)
        buf.feed_ammo(*read_ammo(p, sc, chain0))
        buf.feed_weapon(*read_weapon(p, sc, chain0))
        feed_link(chain0)
        grid.put(STATE_READY, buf.values(), buf.corr_valid, buf.ammo_cells(),
                 buf.gun_cells())
        print_ready_block(pid, cell, stim, corr, vt_s, vt_c, checks, dt, sc, vt_x)
        row(value_row(state_text(grid.state, corr, bool(sc), LINK['miss'] <= WP_GRACE),
                      obs, checks, buf.mag, buf.ammo_valid > 0))   # 别让区头空着等 1 秒

        last = time.time()
        prev_flags = {c.name: c.ok for c in checks}   # 上一轮校验结果，只在翻转时打印
        first = True
        title_stalled = False                         # 标题是否已切到"画面已暂停"
        force_rescan = False                          # U 键 / 自检请求
        miss_s = miss_c = miss_x = 0                  # 连续"失效"次数（去抖）
        wp_miss = 0                                   # v16.3：弹药链连续断了几帧
        wp_try = 0.0                                  # v16.3：下次重找弹药锚点的时间
        chase_at = 0.0                                # 下次单独追腐化度的时间
        chase_gap = CORR_CHASE_FIRST                  # 追扫间隔（失败一次翻一倍，封顶 8s）
        chase_step = 0                                # 追扫窗口档位（4MB → 16MB → 64MB）
        had_corr = bool(corr)
        corr_hint = corr                              # 上次已知的腐化度地址（追它的锚点）
        had_sc = bool(sc)
        sc_hint = sc                                  # 上次已知的弹药锚点（追它的锚点）
        xchase_at = 0.0                               # 下次后台追弹药锚点的时间（v16）
        xchase_gap = CORR_CHASE_FIRST
        xchase_step = 0
        ready_at = time.time()                        # 上次"稳定就绪"的时刻（U 冷却 / 抖动统计用）
        flap = 0                                      # 连续"刚修好又失效"的次数（v15.9 熔断用）

        while True:                            # 持续上报循环
            now = time.time()
            obs = read_all(p, stim, corr)
            s_raw, c_raw, st_raw = obs
            chain = weapon_chain(p, sc) if sc else (0, 0, None, 0)     # v16.3：一帧只解一次
            feed_link(chain)
            mag, spare = read_ammo(p, sc, chain) if sc else (None, None)   # v16
            auto, rpm = read_weapon(p, sc, chain) if sc else (None, None)  # 自动 / 射速

            # ---- v16.3 弹药链看门狗 ----
            # 链断了不等于锚点死了（切枪要 0.2~0.6 秒重建 Weapon），所以先给 2 秒宽限；
            # 但断久了必须自己去找 —— 旧版就是这里没有出口，一直卡在"切枪中"。
            if sc:
                wp_miss = 0 if chain[2] == 'Weapon' else wp_miss + 1
                if wp_miss == WP_GRACE:
                    blank()
                    log('弹药链断了 %.0f 秒（Weapon 读不到）—— 后台重找弹药锚点' % WP_GRACE_S,
                        '警告')
                    log('        +0x80=0x%X（klass=%s）→ +0x18=0x%X'
                        % (chain[0], chain[2] or '-', chain[1]), '警告')
                elif wp_miss > WP_GRACE and now - wp_try >= 1.0:
                    wp_try = now
                    n = near_find(p, sc, vt_x, 'ShootingComponent')
                    if n and n != sc:
                        log('弹药锚点已换到 0x%X（旧锚点的武器链已断）' % n, '完成')
                        sc = sc_hint = n
                        vt_x = q(p, sc) or vt_x
                        wp_miss = 0
                if wp_miss >= WP_HARD and not LINK['hard']:
                    LINK['hard'] = True
                    miss_x = MISS_STABLE      # 交给既有重定位链路，别再抱着死锚点


            # 失效判定（v15.8）：① 类名读不到 ② 类名还在但 +0x18 链已断（半死实例）
            # 两种都要连续 MISS_STABLE 次才算真失效 —— 单次读失败很常见（对象正被 GC 重写）。
            dead_s = bool(stim) and (klass_name(p, stim) != 'StimulationComponent'
                                     or (s_raw is not None and st_raw is None))
            dead_c = bool(corr) and (klass_name(p, corr) != 'CorruptionComponent'
                                     or c_raw is None)
            # 弹药锚点只看类名：切枪那一下 Weapon 读不到是正常的，不能算锚点失效
            dead_x = bool(sc) and klass_name(p, sc) != 'ShootingComponent'
            miss_s = miss_s + 1 if dead_s else 0
            miss_c = miss_c + 1 if dead_c else 0
            # v16.3：武器链断着的时候不能把 miss_x 清零 —— 看门狗的升级信号就在 miss_x 里，
            # 清掉就白升级了（类名还读得出来时 dead_x 永远是 False）。
            miss_x = (miss_x + 1 if dead_x
                      else (miss_x if (sc and wp_miss >= WP_GRACE) else 0))

            if FORCE_RELOC and first:
                log('自检模式：强制当作刚读档，走一次完整重定位', '加载中')
                miss_s = miss_c = MISS_STABLE
                force_rescan = True
            first = False

            need_reloc = (force_rescan or miss_s >= MISS_STABLE
                          or (bool(corr) and miss_c >= MISS_STABLE)
                          or (bool(sc) and miss_x >= MISS_STABLE))
            if need_reloc:
                blank()
                auto_reloc = not force_rescan          # U 键 / 自检触发的，不算"抖动"
                # 只有腐化度掉了（刺激度还好）—— 这种最多只做窗口找，找不到就转"单独追"，
                # 不为它做全堆扫，也不计入抖动（否则腐化度在某个场景里反复销毁会把主循环拖死）。
                corr_only = (auto_reloc and miss_s < MISS_STABLE and miss_x < MISS_STABLE
                             and bool(corr) and miss_c >= MISS_STABLE)
                # v16：只有弹药锚点掉了（刺激度、腐化度都还好）
                ammo_only = (auto_reloc and not corr_only and miss_s < MISS_STABLE
                             and bool(sc) and miss_x >= MISS_STABLE)
                if force_rescan:
                    log('强制重扫：重新定位全部组件', '加载中')
                elif ammo_only:
                    log('弹药锚点失效（ShootingComponent），正在重定位……', '加载中')
                    log('这一段网页收到 ammo_valid=0，不会拿旧弹药值判定开枪', '加载中')
                else:
                    log('组件实例失效（读档 / 换场景 / 进出关卡），已暂停上报', '加载中')
                    log('网页数值会停在旧值，正在重定位……', '加载中')
                # v15.9：8 秒内又坏 = "刚修好又失效"。连续几次多半是组件在反复重建
                # （停在主菜单 / 关卡加载画面），再扫也是徒劳，交给下面的熔断去问人。
                # 只有"自己发现的失效"才计数：按 U 触发的、腐化度单独掉的、弹药单独掉的，都不动这个数。
                if auto_reloc and not corr_only and not ammo_only:
                    flap = flap + 1 if (time.time() - ready_at) < 8.0 else 0
                grid.put(STATE_RELOC)
                t1 = time.time()
                skip_near = bool(force_rescan)     # U 键 / 自检：跳过"附近找"，直接全堆
                force_rescan = False
                drain_keys()                       # 丢掉上一轮扫描期间连按的 U

                if not skip_near:                  # 先窗口找（秒级）
                    if miss_s >= MISS_STABLE:
                        n = near_find(p, stim, vt_s, 'StimulationComponent')
                        if n and n != stim:
                            log('刺激度实例换了地址（0x%X → 0x%X）' % (stim, n), '加载中')
                        if n:
                            stim = n
                    if miss_c >= MISS_STABLE and (corr or corr_hint):
                        n = near_find(p, corr or corr_hint, vt_c, 'CorruptionComponent')
                        if n and n != corr:
                            log('腐化度实例换了地址（0x%X → 0x%X）' % (corr or 0, n), '加载中')
                        if n:
                            corr = corr_hint = n
                    if miss_x >= MISS_STABLE and (sc or sc_hint):
                        n = near_find(p, sc or sc_hint, vt_x, 'ShootingComponent')
                        if n and n != sc:
                            log('弹药锚点换了地址（0x%X → 0x%X）' % (sc or 0, n), '加载中')
                        if n:
                            sc = sc_hint = n

                miss_s = miss_c = miss_x = 0
                # v15.9：成功与否按"真能用"判，不再只看类名 —— 半死实例（类名好、链已断）
                # 以前会被当成修好了，于是 150ms 后又失效、又重扫，形成"每 2 秒扫一次"的死循环。
                still_s = not wait_ok_stim(p, stim)
                still_c = bool(corr) and not wait_ok_corr(p, corr)
                still_x = bool(sc) and not ok_shoot(p, sc)     # 只认类名，切枪不算失效
                # 只是腐化度掉了：窗口找没找到就直接转"单独追"，不做全堆扫（省 2~8 秒）
                skip_escalate = corr_only and not still_s and not still_x
                if skip_escalate and still_c:
                    log('腐化度又丢了 —— 不整体重扫，改由后台逐级找', '警告')

                if auto_reloc and flap >= RELOC_FLAP_MAX:
                    # 抖动熔断：停下来问人，而不是无限循环（用户实测只能关了再开的那种）
                    grid.put(STATE_FAIL)
                    log('短时间内连续 %d 次"刚修好又失效" —— 组件在反复重建' % flap, '警告')
                    if ask_retry('组件反复失效：重定位后一两秒内又读不到',
                                 ['最常见原因：还停在主菜单 / 存档选择 / 关卡加载画面，'
                                  '组件刚建好就被销毁。',
                                  '进到能开枪的界面后按 R 完整重扫一次；不想等就按 Q 退出重开。'],
                                 '完整重扫一次') == 'Q':
                        quit_msg()
                        return 0
                    flap = 0
                    log('按你的选择做一次完整重扫（%s），请等待~' % SCAN_HINT, '加载中')
                    stim, corr, sc, _ = safe_rescan(p)
                    drain_keys()
                elif (skip_near or still_s or still_c or still_x) and not skip_escalate:
                    log('改用 vtable 快路径（%s），完成后会打印 [可用]，请等待~'
                        % FAST_HINT, '加载中')
                    s2, c2, x2, _ = fast_relocate(p, vt_s, vt_c, vt_x)
                    if s2 and ok_stim(p, s2):      # 只采用明确的改善，别拿"没找到"覆盖好地址
                        stim = s2
                    if c2 and ok_corr(p, c2):
                        corr = c2
                    if x2 and ok_shoot(p, x2):
                        sc = x2
                    if not wait_ok_stim(p, stim):  # vtable 也变了（游戏重启过）才完整重扫
                        log('vtable 快路径也没找到可用的刺激度，改为完整重扫（%s）'
                            % SCAN_HINT, '加载中')
                        stim, corr, sc, _ = safe_rescan(p)
                    drain_keys()

                if ok_stim(p, stim):
                    vt_s = q(p, stim) or vt_s
                    # 腐化度：快路径也没救回来就清 0（转"单独追"模式），
                    # 但地址留在 corr_hint 里当锚点 —— 否则死地址会每 150ms 触发一次重定位。
                    if corr:
                        if ok_corr(p, corr):
                            corr_hint = corr
                        else:
                            corr_hint = corr_hint or corr
                            corr = 0
                    vt_c = (q(p, corr) if corr else 0) or vt_c
                    # 弹药锚点同理：清 0 转"后台追"，地址留在 sc_hint 当锚点
                    if sc:
                        if ok_shoot(p, sc):
                            sc_hint = sc
                            vt_x = q(p, sc) or vt_x
                        else:
                            sc_hint = sc_hint or sc
                            sc = 0
                    obs = read_all(p, stim, corr)
                    checks = probe_all(p, stim, corr, obs, sc)
                    prev_flags = {c.name: c.ok for c in checks}
                    buf.feed(obs)
                    chain = weapon_chain(p, sc) if sc else (0, 0, None, 0)
                    buf.feed_ammo(*read_ammo(p, sc, chain))
                    buf.feed_weapon(*read_weapon(p, sc, chain))
                    feed_link(chain)
                    wp_miss = 0
                    last = ready_at = time.time()
                    chase_at = 0.0                 # 腐化度若还缺着，马上开始第一轮追扫
                    chase_gap = CORR_CHASE_FIRST
                    chase_step = 0
                    xchase_at = 0.0
                    xchase_gap = CORR_CHASE_FIRST
                    xchase_step = 0
                    grid.put(STATE_READY, buf.values(), buf.corr_valid, buf.ammo_cells(),
                             buf.gun_cells())
                    print_ready_block(pid, cell, stim, corr, vt_s, vt_c, checks,
                                      time.time() - t1, sc, vt_x)
                    row(value_row(state_text(grid.state, corr, bool(sc),
                                              LINK['miss'] <= WP_GRACE), obs, checks,
                                  buf.mag, buf.ammo_valid > 0))
                    had_corr = bool(corr)
                    if bool(sc) != had_sc:
                        had_sc = bool(sc)
                        log('弹药已接上（0x%X）' % sc if had_sc else '弹药锚点丢了', 
                            '完成' if had_sc else '警告')
                else:
                    grid.put(STATE_FAIL)       # 网页 state=3，不再拿旧值继续跑
                    if ask_retry('重定位失败：当前找不到刺激度组件实例',
                                 ['读档 / 换场景后组件可能还没建好，或游戏停在存档选择界面。',
                                  '网页数值停在旧值（state=3），不会继续拿错值跑。'],
                                 '立即重新定位') == 'Q':
                        quit_msg()
                        return 0
                    reconnect = True
                    break

            # ---- 腐化度缺失：单独追它，不惊动刺激度（v15.8，v15.9 逐级放大 + 退避）----
            # 窗口从 ±4MB 起步（几十毫秒），连续找不到才放大到 16MB / 64MB，
            # 间隔也跟着 1s → 2s → 4s → 8s 退避，避免"一直扫"把主循环占满。
            if not corr and stim:
                now = time.time()
                if now >= chase_at:
                    n = chase_corr(p, stim, corr_hint, vt_c, CORR_CHASE_WINS[chase_step])
                    if n:
                        corr = corr_hint = n
                        vt_c = q(p, corr) or vt_c
                        chase_step = 0
                        chase_gap = CORR_CHASE_FIRST
                    else:
                        chase_step = min(chase_step + 1, len(CORR_CHASE_WINS) - 1)
                        chase_gap = min(chase_gap * CORR_CHASE_GROW, CORR_CHASE_MAX)
                    chase_at = now + chase_gap
            if bool(corr) != had_corr:
                had_corr = bool(corr)
                if had_corr:
                    log('腐化度已接上（0x%X）' % corr, '完成')
                else:
                    log('腐化度丢失 —— 后台逐级扩大窗口找（按 U 可强制全扫）', '警告')

            # ---- 弹药锚点缺失：后台单独追（v16，和腐化度同款逐级放大 + 退避）----
            # 注意只做窗口找：全堆扫要 2.5 秒，会把刺激度一起冻住，留给 U 键或上面的重定位。
            if not sc and stim and vt_x:
                now = time.time()
                if now >= xchase_at:
                    n = chase_shoot(p, stim, sc_hint, vt_x, CORR_CHASE_WINS[xchase_step])
                    if n:
                        sc = sc_hint = n
                        xchase_step = 0
                        xchase_gap = CORR_CHASE_FIRST
                    else:
                        xchase_step = min(xchase_step + 1, len(CORR_CHASE_WINS) - 1)
                        xchase_gap = min(xchase_gap * CORR_CHASE_GROW, CORR_CHASE_MAX)
                    xchase_at = now + xchase_gap
            if bool(sc) != had_sc:
                had_sc = bool(sc)
                if had_sc:
                    log('弹药锚点已接上（0x%X）' % sc, '完成')
                else:
                    log('弹药锚点丢失 —— 后台逐级扩大窗口找（按 U 可强制全扫）', '警告')

            obs = read_all(p, stim, corr)
            chain = weapon_chain(p, sc) if sc else (0, 0, None, 0)
            feed_link(chain)
            mag, spare = read_ammo(p, sc, chain) if sc else (None, None)
            auto, rpm = read_weapon(p, sc, chain) if sc else (None, None)
            buf.feed(obs)
            buf.feed_ammo(mag, spare)
            buf.feed_weapon(auto, rpm)
            grid.put(STATE_READY, buf.values(), buf.corr_valid, buf.ammo_cells(),
                     buf.gun_cells())

            if time.time() - last > 1.0:       # 1 Hz：按键 / 刷新宽度 / 校验 / 断线检测
                last = time.time()
                WIDTH = term_width()

                key = take_key()
                if key == 'U':                  # 运行中按 U 强制重扫全部组件
                    # 只在"已经稳定上报 ≥3 秒"时才认 —— 扫描期间按的、连按堆在队列里的，
                    # 一律由 drain_keys() 丢掉，避免"按三下扫三次"。
                    if time.time() - ready_at >= U_COOLDOWN:
                        force_rescan = True
                        miss_s = miss_c = miss_x = 0
                        drain_keys()
                        continue                # 立刻回顶部走重定位，不必等下一轮 30ms

                checks = probe_all(p, stim, corr, obs, sc)
                flags = {c.name: c.ok for c in checks}
                for c in checks:               # 只在状态翻转时追加一条告警，不刷屏
                    if c.ok is False and prev_flags.get(c.name) is not False:
                        log('%s = %s —— %s'
                            % (c.name, c.detail, HINT.get(c.name, '请检查组件是否选对')), '警告')
                prev_flags = flags
                row(value_row(state_text(grid.state, corr, bool(sc),
                                         LINK['miss'] <= WP_GRACE), obs, checks,
                              buf.mag, buf.ammo_valid > 0))

                # 控制台被选中/暂停时画面会停，但上报没停 —— 用标题说清楚（写标题不会被卡）
                stalled = OUT.is_stalled()
                if stalled and not title_stalled:
                    title_stalled = True
                    set_title('CelSector Bridge %s  |  画面已暂停（选中文字），上报正常' % VERSION)
                elif not stalled and title_stalled:
                    title_stalled = False
                    set_title(TITLE_BASE)

                cur = find_pid()
                if cur != pid:
                    blank()
                    log('游戏进程%s，回到扫描流程……'
                        % ('已关闭' if not cur else '变了（pid %d → %d）' % (pid, cur)),
                        '加载中')
                    grid.put(STATE_RELOC)
                    reconnect = True
                    break

            time.sleep(0.03)


if __name__ == '__main__':
    while True:
        try:
            rc = main()
            break
        except KeyboardInterrupt:
            clearline()
            log('已停止（窗口可以关了）', '完成')
            rc = 0
            break
        except Exception as e:
            clearline()
            log('脚本内部异常：%s' % e, '异常')
            traceback.print_exc()
            if ask_retry('脚本内部异常，已中断上报',
                         ['把上面的内容截图反馈；按 R 会从头重启整个桥接。'],
                         '从头重启桥接') == 'Q':
                rc = 1
                break
    if OUT.close():                  # 队列写完了才安全 flush；卡着就放弃这段尾巴
        try:
            sys.stdout.flush()
        except Exception:
            pass
    os._exit(rc)                     # 不用 sys.exit：避免收尾时和 daemon 线程抢 stdout 锁
