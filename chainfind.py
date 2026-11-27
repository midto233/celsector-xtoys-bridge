# -*- coding: utf-8 -*-
"""
chainfind.py —— 反向指针链搜索（带 Mono 类名校验）

与旧版 pscan 的区别：
  每找到一跳父指针，都用 vtable->klass->name 解析一次类名；
  解析不出类名的对象一律丢弃（上次的假链就是这类"碰巧对"的槽位）。

用法:
  python chainfind.py <pid> <目标字段地址> [最大层数] [每层最大候选数]
"""
import sys, struct, time
import numpy as np
import ctypes, ctypes.wintypes as wt
from ndscan import P, CHUNK

psapi = ctypes.WinDLL('psapi', use_last_error=True)


class MI(ctypes.Structure):
    _fields_ = [("lpBaseOfDll", ctypes.c_void_p), ("SizeOfImage", wt.DWORD),
                ("EntryPoint", ctypes.c_void_p)]


psapi.GetModuleInformation.argtypes = [wt.HANDLE, wt.HMODULE, ctypes.c_void_p, wt.DWORD]
psapi.GetModuleInformation.argtypes = [wt.HANDLE, wt.HMODULE, ctypes.c_void_p, wt.DWORD]
psapi.EnumProcessModulesEx.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD,
                                       ctypes.POINTER(wt.DWORD), wt.DWORD]
psapi.GetModuleFileNameExW.argtypes = [wt.HANDLE, wt.HMODULE, ctypes.c_wchar_p, wt.DWORD]


def module_ranges(p):
    out = []
    arr = (ctypes.c_void_p * 1024)()
    need = wt.DWORD()
    if not psapi.EnumProcessModulesEx(p.h, arr, ctypes.sizeof(arr), ctypes.byref(need), 3):
        return out
    n = need.value // ctypes.sizeof(ctypes.c_void_p)
    buf = ctypes.create_unicode_buffer(512)
    for i in range(n):
        hmod = arr[i]
        if not psapi.GetModuleFileNameExW(p.h, hmod, buf, 512):
            continue
        import os
        name = os.path.basename(buf.value).lower()
        mi = MI()
        if psapi.GetModuleInformation(p.h, hmod, ctypes.byref(mi), ctypes.sizeof(mi)):
            lo = int(mi.lpBaseOfDll or hmod)
            out.append((lo, lo + int(mi.SizeOfImage), name))
    return out


def which_mod(ranges, q):
    for lo, hi, n in ranges:
        if lo <= q < hi:
            return '%s+0x%X' % (n, q - lo)
    return None


def cstr(p, a, n=64):
    if not a or not (0x10000 < a < 0x7FFFFFFFFFFF):
        return None
    d = p.read(a, n)
    if not d:
        return None
    z = d.find(b'\x00')
    if z != -1:
        d = d[:z]
    if len(d) < 3:
        return None
    try:
        s = d.decode('ascii')
    except Exception:
        return None
    return s if all(32 <= ord(c) < 127 for c in s) else None



BLACK = ('Single', 'Double', 'Int32', 'Int64', 'Boolean', 'Byte', 'Char',
         'String', 'Object', 'IntPtr', 'UInt32', 'UInt64',
         'ConcreteClass_')


EXACT_BAD = {'Single', 'Double', 'Int32', 'Int64', 'UInt32', 'UInt64', 'Int16',
             'UInt16', 'Byte', 'SByte', 'Boolean', 'Char', 'String', 'Object',
             'IntPtr', 'UIntPtr', 'Decimal', 'Enum', 'ValueType', 'Array'}
BAD_SUFFIX = ('ConcreteClass_',)


def is_real_class(name):
    """排除装箱基元与匿名类名，保留数组/泛型（组件常常挂在数组里）"""
    if not name:
        return False
    base = name[:-2] if name.endswith('[]') else name
    if base in EXACT_BAD:
        return False
    for b in BAD_SUFFIX:
        if b in name:
            return False
    return True


def _q(p, a):
    d = p.read(a, 8)
    return None if not d or len(d) < 8 else struct.unpack('<Q', d)[0]


def klass_name(p, obj, cache={}):
    """obj 的 qword0 当 vtable -> vtable[0] 当 klass -> klass+0x48 是类名"""
    vt = _q(p, obj)
    if not vt or not (0x10000 < vt < 0x7FFFFFFFFFFF):
        return None
    if vt in cache:
        return cache[vt]
    k = _q(p, vt)
    name = None
    if k and 0x10000 < k < 0x7FFFFFFFFFFF:
        name = cstr(p, _q(p, k + 0x48))
    cache[vt] = name
    return name


def range_scan(p, intervals):
    """一次扫全内存，返回所有值落在任一 [lo,hi] 区间的 (槽地址, 值)"""
    starts = np.array([i[0] for i in intervals], dtype=np.uint64)
    ends = np.array([i[1] for i in intervals], dtype=np.uint64)
    order = np.argsort(starts)
    starts, ends = starts[order], ends[order]
    hits_a, hits_v = [], []
    t0 = time.time()
    for base, size in p.regions:
        off = 0
        while off < size:
            k = min(CHUNK, size - off)
            d = p.read(base + off, k)
            if d and len(d) >= 8:
                m = len(d) // 8 * 8
                q = np.frombuffer(d[:m], dtype='<u8')
                idx = np.searchsorted(starts, q, side='right') - 1
                ok = idx >= 0
                if ok.any():
                    cand = np.flatnonzero(ok)
                    good = q[cand] <= ends[idx[cand]]
                    if good.any():
                        pos = cand[good]
                        hits_a.append(base + off + pos.astype(np.int64) * 8)
                        hits_v.append(q[pos])
            off += k
    a = np.concatenate(hits_a) if hits_a else np.zeros(0, np.int64)
    v = np.concatenate(hits_v) if hits_v else np.zeros(0, np.uint64)
    return a, v, time.time() - t0


def dfs(edges, start, target, maxlen):
    """从静态根出发做有界 BFS，找到通往目标的偏移序列"""
    from collections import deque
    q = deque([(start, [])])
    seen = {start}
    while q:
        cur, path = q.popleft()
        if cur == target:
            return path
        if len(path) >= maxlen:
            continue
        for d, nx in edges.get(cur, ()):
            if nx in seen:
                continue
            seen.add(nx)
            q.append((nx, path + [d]))
    return None


def main(pid, target, depth=5, cap=400, maxoff=0x800):
    p = P(pid)
    R = module_ranges(p)
    print('模块 %d 个，目标字段 0x%X' % (len(R), target))

    targets = [target]
    seen = set()
    edges = {}          # slot -> [(d, 目标地址)]
    for lv in range(1, depth + 1):
        intervals = sorted((t - maxoff, t) for t in targets)
        merged = []
        for lo, hi in intervals:
            if merged and lo <= merged[-1][1] + 8:
                merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
            else:
                merged.append((lo, hi))
        a, v, dt = range_scan(p, merged)
        tset = np.array(sorted(set(targets)), dtype=np.uint64)
        print('  L%d: 目标 %d 个 -> 命中 %d 槽 (%.1fs)' % (lv, len(targets), a.size, dt))

        statics, nxt = [], []
        for i in range(a.size):
            slot, ptr = int(a[i]), int(v[i])
            if ptr >= 0x10000:
                j = np.searchsorted(tset, ptr, side='left')
                if j < tset.size:
                    t = int(tset[j])
                    d = t - ptr
                    if 0 <= d <= maxoff and d % 4 == 0:
                        edges.setdefault(slot, []).append((d, t))
                        m = which_mod(R, slot)
                        if m:
                            statics.append((slot, ptr, d, m))
                            continue
                        nm = klass_name(p, ptr)
                        if is_real_class(nm):
                            key = (slot, ptr, d)
                            if key not in seen:
                                seen.add(key)
                                nxt.append((slot, ptr, d, nm))

        if statics:
            print('\n>>> 静态根命中 %d 个:' % len(statics))
            out = []
            for slot, ptr, off, m in statics[:20]:
                chain = dfs(edges, slot, target, 12)
                if chain is not None:
                    out.append((m, chain))
                    print('     %-28s offsets = [%s]' % (m, ', '.join('%X' % d for d in chain)))
                else:
                    print('     %-28s (链未到达目标，跳过)' % m)
            return out, p

        byname = {}
        for slot, ptr, off, nm in nxt:
            byname.setdefault(nm, []).append((slot, ptr, off, nm))
        caps = []
        for nm, lst in byname.items():
            caps.extend(lst[:6])
        caps.sort(key=lambda x: x[0])
        print('      有效父对象 %d 个，类名: %s' % (len(caps),
              ', '.join(sorted(set(x[3] for x in caps))[:12])))
        if not caps:
            print('  无可用父对象，停止')
            return [], p
        targets = [c[0] for c in caps[:cap]]
    return [], p


if __name__ == '__main__':
    pid = int(sys.argv[1])
    tgt = int(sys.argv[2], 16)
    depth = int(sys.argv[3]) if len(sys.argv) > 3 else 5
    cap = int(sys.argv[4]) if len(sys.argv) > 4 else 400
    main(pid, tgt, depth, cap)
