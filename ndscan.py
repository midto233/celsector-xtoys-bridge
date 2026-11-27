# -*- coding: utf-8 -*-
"""ndscan.py - numpy 全堆差分扫描器（只读 ReadProcessMemory，不写不注入）

用法:
  python ndscan.py <pid> snap   <tag> <lo> <hi>     全堆扫描，保存值在 [lo,hi] 的地址+数值
  python ndscan.py <pid> probe  <tag>               读取 <tag> 里每个地址的当前值，另存
  python ndscan.py <pid> keep   <src> <out> <cond>...  按条件筛出子集
  python ndscan.py <pid> stats  <tag>
  python ndscan.py <pid> dump   <tag> [n] [back] [len]
  python ndscan.py <pid> near   <tag> <n>

cond:
  mid     当前值在"半满"区间 (15~85 或 0.15~0.85)
  high    当前值在"接近满"区间 (80~101 或 0.80~1.01)
  zero    当前值 <= 0.02
  low     当前值 <= 3
  changed 与 snap 时相比有变化
  rise    比 snap 时上升超过 0.5
  drop    比 snap 时下降超过 0.5
  same    与 snap 时相比没变
"""
import ctypes
import ctypes.wintypes as wt
import os
import sys
import time

import numpy as np

k32 = ctypes.WinDLL('kernel32', use_last_error=True)
k32.OpenProcess.restype = wt.HANDLE
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
k32.VirtualQueryEx.restype = ctypes.c_size_t


class MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_ulonglong), ("AllocationBase", ctypes.c_ulonglong),
                ("AllocationProtect", wt.DWORD), ("__a1", wt.DWORD),
                ("RegionSize", ctypes.c_ulonglong), ("State", wt.DWORD),
                ("Protect", wt.DWORD), ("Type", wt.DWORD), ("__a2", wt.DWORD)]


CHUNK = 16 * 1024 * 1024
DATA = os.path.dirname(os.path.abspath(__file__))


class P(object):
    def __init__(self, pid):
        self.pid = pid
        self.h = k32.OpenProcess(0x0400 | 0x0010, False, pid)  # QUERY_INFO | VM_READ
        if not self.h:
            raise OSError('OpenProcess failed, err=%d' % ctypes.get_last_error())
        self.regions = self._enum()
        self.total = sum(s for _, s in self.regions)
        self._buf = ctypes.create_string_buffer(CHUNK)
        self._got = ctypes.c_size_t(0)

    def _enum(self):
        out = []
        mbi = MBI()
        addr = 0
        while k32.VirtualQueryEx(self.h, ctypes.c_void_p(addr),
                                 ctypes.byref(mbi), ctypes.sizeof(mbi)):
            b, s = mbi.BaseAddress, mbi.RegionSize
            if s == 0:
                break
            prot = mbi.Protect & 0xFF
            if (mbi.State == 0x1000 and prot not in (0x00, 0x01)
                    and not (mbi.Protect & 0x100)):
                out.append((b, s))
            addr = b + s
        return out

    def read(self, addr, n):
        if n > CHUNK:
            raise ValueError('read too big')
        if not k32.ReadProcessMemory(self.h, ctypes.c_void_p(addr), self._buf, n,
                                     ctypes.byref(self._got)):
            return None
        got = self._got.value
        if not got:
            return b''
        # 注意：这里必须只复制 got 字节。以前写的是 self._buf.raw[:got]，
        # 会先把整个 16MB 缓冲区复制一遍（实测 6ms/次，把 30ms 循环拖到 10Hz）。
        return ctypes.string_at(self._buf, got)

    def u64(self, addr):
        d = self.read(addr, 8)
        return None if not d or len(d) < 8 else int(np.frombuffer(d, dtype='<u8')[0])

    def f32(self, addr):
        d = self.read(addr, 4)
        return None if not d or len(d) < 4 else float(np.frombuffer(d, dtype='<f4')[0])


def fpath(name):
    return os.path.join(DATA, '_nd_%s.npz' % name)


def save(name, **kw):
    np.savez(fpath(name), **kw)


def load(name):
    return np.load(fpath(name))


def scan(p, lo, hi, tag=''):
    addrs, vals = [], []
    t0 = time.time()
    done = 0
    for base, size in p.regions:
        off = 0
        while off < size:
            n = min(CHUNK, size - off)
            d = p.read(base + off, n)
            if d and len(d) >= 4:
                m = len(d) // 4 * 4
                a = np.frombuffer(d[:m], dtype='<f4')
                idx = np.flatnonzero((a >= lo) & (a <= hi))
                if idx.size:
                    addrs.append(base + off + idx.astype(np.int64) * 4)
                    vals.append(a[idx].astype(np.float32))
            off += n
            done += n
            if tag:
                print('   %.0f%%  %.1fs  %d 个' % (100.0 * done / p.total,
                                                  time.time() - t0, sum(x.size for x in addrs)),
                      end='\r', flush=True)
            if d is None:
                pass
    if tag:
        print(' ' * 70, end='\r')
    if not addrs:
        return np.zeros(0, np.int64), np.zeros(0, np.float32)
    return np.concatenate(addrs), np.concatenate(vals)


def values_at(p, addrs):
    """按区域批量取值，比逐地址 ReadProcessMemory 快几十倍"""
    res = np.full(addrs.size, np.nan, dtype=np.float32)
    if addrs.size == 0:
        return res
    order = np.argsort(addrs, kind='stable')
    sa = addrs[order]
    for base, size in p.regions:
        lo_i = int(np.searchsorted(sa, base, 'left'))
        hi_i = int(np.searchsorted(sa, base + size, 'right'))
        if hi_i <= lo_i:
            continue
        offs = ((sa[lo_i:hi_i] - base) // 4).astype(np.int64)
        off = 0
        while off < size:
            n = min(CHUNK, size - off)
            k0 = int(np.searchsorted(offs, off // 4, 'left'))
            k1 = int(np.searchsorted(offs, (off + n) // 4, 'right'))
            if k1 > k0:
                d = p.read(base + off, n)
                if d:
                    m = len(d) // 4 * 4
                    a = np.frombuffer(d[:m], dtype='<f4')
                    idx = offs[k0:k1] - off // 4
                    ok = idx < a.size
                    v = np.full(idx.size, np.nan, dtype=np.float32)
                    v[ok] = a[idx[ok]]
                    res[order[lo_i + k0:lo_i + k1]] = v
            off += n
    return res


CONDS = {
    'mid': lambda v, b: ((v >= 15) & (v <= 85)) | ((v >= 0.15) & (v <= 0.85)),
    'high': lambda v, b: ((v >= 80) & (v <= 101)) | ((v >= 0.80) & (v <= 1.01)),
    'zero': lambda v, b: (v <= 0.02) & (v >= -0.02),
    'low': lambda v, b: (v <= 3) & (v >= -3),
    'nz': lambda v, b: v > 0.02,
    'changed': lambda v, b: np.abs(v - b) > 1e-4,
    'rise': lambda v, b: (v - b) > 0.5,
    'drop': lambda v, b: (b - v) > 0.5,
    'rise_s': lambda v, b: (v - b) > 0.12,
    'drop_s': lambda v, b: (b - v) > 0.12,
    'same': lambda v, b: np.abs(v - b) <= 1e-6,
    'small': lambda v, b: (v >= 0.15) & (v <= 1.01),
    'big': lambda v, b: (v >= 15) & (v <= 101),
    'b16': lambda v, b: (((b >= 8) & (b <= 30)) | ((b >= 0.08) & (b <= 0.30))),
    'bmid': lambda v, b: (((b >= 30) & (b <= 72)) | ((b >= 0.30) & (b <= 0.72))),
    'bhigh': lambda v, b: (((b >= 72) & (b <= 101)) | ((b >= 0.72) & (b <= 1.01))),
    'bnz': lambda v, b: b > 0.02,
}


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return
    pid = int(sys.argv[1])
    cmd = sys.argv[2]
    p = P(pid)

    if cmd == 'snap':
        tag, lo, hi = sys.argv[3], float(sys.argv[4]), float(sys.argv[5])
        print('扫描 [%.2f, %.2f]，可读 %.0f MB' % (lo, hi, p.total / 1048576.0))
        t0 = time.time()
        a, v = scan(p, lo, hi, tag)
        print('命中 %d 个地址，耗时 %.1fs' % (a.size, time.time() - t0))
        save(tag, addrs=a, vals=v)
        print('已存 ->', fpath(tag))

    elif cmd == 'probe':
        tag = sys.argv[3]
        d = load(tag)
        a = d['addrs']
        t0 = time.time()
        v = values_at(p, a)
        print('读取 %d 个地址，耗时 %.1fs' % (a.size, time.time() - t0))
        nan = int(np.isnan(v).sum())
        print('  读到 %d，读不到 %d' % (a.size - nan, nan))
        save(tag + '.probe', vals=v)
        ok = v[~np.isnan(v)]
        if ok.size:
            print('  当前值分布: min=%.4f p1=%.4f p50=%.4f p99=%.4f max=%.4f'
                  % (ok.min(), np.percentile(ok, 1), np.percentile(ok, 50),
                     np.percentile(ok, 99), ok.max()))

    elif cmd == 'mk':
        # 把 src 的地址 + 最近一次 probe 的值 定格成新快照 out
        src, out = sys.argv[3], sys.argv[4]
        d = load(src)
        v = load(src + '.probe')['vals']
        save(out, addrs=d['addrs'], vals=v)
        print('已定格 %s -> %s (%d 个)' % (src, fpath(out), v.size))

    elif cmd == 'keep':
        src, out = sys.argv[3], sys.argv[4]
        conds = sys.argv[5:]
        d = load(src)
        a, b = d['addrs'], d['vals']
        pr = load(src + '.probe')
        v = pr['vals']
        mask = ~np.isnan(v)
        print('源 %d 个，可读 %d 个' % (a.size, int(mask.sum())))
        for c in conds:
            f = CONDS[c]
            mask &= f(np.nan_to_num(v, nan=1e30), b)
            print('   + %-8s -> %d' % (c, int(mask.sum())))
        save(out, addrs=a[mask], vals=v[mask], prev=b[mask])
        print('已存 %s (%d 个)' % (fpath(out), int(mask.sum())))
        sel = nil = 0
        nz = v[mask]
        if nz.size:
            print('  保留值范围 %.4f .. %.4f' % (np.nanmin(nz), np.nanmax(nz)))

    elif cmd == 'range':
        # 直接按 src 自身的值筛区间，不需要 probe
        src, out, lo, hi = sys.argv[3], sys.argv[4], float(sys.argv[5]), float(sys.argv[6])
        d = load(src)
        a, v = d['addrs'], d['vals']
        m = (v >= lo) & (v <= hi)
        save(out, addrs=a[m], vals=v[m], prev=v[m])
        print('%-10s [%.4g, %.4g] -> %d 个' % (src, lo, hi, int(m.sum())))

    elif cmd == 'trace':
        # 按页粒度高频采样候选，跟录整条曲线
        tag = sys.argv[3]
        dur = float(sys.argv[4]) if len(sys.argv) > 4 else 12.0
        dt = float(sys.argv[5]) if len(sys.argv) > 5 else 0.25
        d = load(tag)
        a = d['addrs']
        if a.size > 400000:
            print('候选 %d 个太多，先 range 砍到 40 万以内' % a.size)
            return
        pg = a & ~0xFFF
        uniq, inv = np.unique(pg, return_inverse=True)
        offs = ((a - pg) // 4).astype(np.int64)
        print('候选 %d 个，分布在 %d 个页面上，开始跟录 %.1fs / 每 %.2fs'
              % (a.size, uniq.size, dur, dt))
        cols = []
        t0 = time.time()
        while time.time() - t0 < dur:
            vals = np.full(a.size, np.nan, np.float32)
            for k in range(uniq.size):
                raw = p.read(int(uniq[k]), 4096)
                if not raw or len(raw) < 4096:
                    continue
                arr = np.frombuffer(raw, dtype='<f4')
                sel = np.flatnonzero(inv == k)
                vals[sel] = arr[offs[sel]]
            cols.append(vals)
            time.sleep(dt)
        T = np.stack(cols, axis=1)
        save(tag + '.trace', addrs=a, T=T)
        span = np.nanmax(T, axis=1) - np.nanmin(T, axis=1)
        with np.errstate(invalid='ignore'):
            mx = np.nanmax(T, axis=1)
            mn = np.nanmin(T, axis=1)
        order = np.argsort(-np.nan_to_num(span, nan=0))[:15]
        print('\n变化最大的 %d 个：' % min(15, a.size))
        for i in order:
            seq = T[i]
            s = ' '.join('%.2f' % x if not np.isnan(x) else '-' for x in seq[:14])
            print('   0x%-14X  span=%-9.3f | %s' % (int(a[i]), span[i], s))
        print('\n已存 ->', fpath(tag + '.trace'))

    elif cmd == 'stats':
        tag = sys.argv[3]
        d = load(tag)
        print('%s: %d 个地址' % (tag, d['addrs'].size))
        if 'vals' in d:
            v = d['vals']
            print('  vals: min=%.4f max=%.4f mean=%.4f' % (v.min(), v.max(), v.mean()))
        if os.path.exists(fpath(tag + '.probe')):
            pv = load(tag + '.probe')['vals']
            ok = pv[~np.isnan(pv)]
            print('  probe: %d 读到, min=%.4f max=%.4f' % (ok.size, ok.min(), ok.max()))

    elif cmd == 'dump':
        tag = sys.argv[3]
        n = int(sys.argv[4]) if len(sys.argv) > 4 else 40
        d = load(tag)
        a, v = d['addrs'], d['vals']
        order = np.argsort(a)
        a, v = a[order], v[order]
        has_prev = 'prev' in d
        pv = d['prev'][order] if has_prev else np.full(a.size, np.nan, dtype=np.float32)
        print('%s: %d 个候选，打印前 %d' % (tag, a.size, min(n, a.size)))
        for i in range(min(n, a.size)):
            print('   0x%-14X  now=%-12.5f prev=%-12.5f'
                  % (int(a[i]), float(v[i]), float(pv[i])))

    elif cmd == 'near':
        tag = sys.argv[3]
        n = int(sys.argv[4]) if len(sys.argv) > 4 else 20
        d = load(tag)
        a = d['addrs']
        order = np.argsort(a)
        a = a[order]
        print('%s: %d 个候选，取前 %d 个看周边结构' % (tag, a.size, min(n, a.size)))
        for i in range(min(n, a.size)):
            tgt = int(a[i])
            raw = p.read(tgt - 0x30, 0x70)
            nums = []
            if raw:
                arr = np.frombuffer(raw[:len(raw) // 4 * 4], dtype='<f4')
                for k in range(0, arr.size, 2):
                    x = float(arr[k])
                    if abs(x) < 1e6:
                        nums.append('%+.0f:%.3g' % (k * 4 - 0x30, x))
            print('   0x%-14X = %-10.4f | %s' % (tgt, p.f32(tgt), ' '.join(nums[:10])))

    else:
        print(__doc__)


if __name__ == '__main__':
    main()
