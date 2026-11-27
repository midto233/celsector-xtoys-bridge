# -*- coding: utf-8 -*-
"""locate.py - 通用"按类名定位所有实例"，并打印关键字段。只读。

用法: python locate.py <pid> <ClassName> [ClassName...]
原理: 名字字符串 -> klass(+0x48 是名字指针) -> vtable(q(vtable)==klass) -> 实例(q(obj)==vtable)
"""
import sys
import time
import numpy as np
from ndscan import P


def q(p, a):
    d = p.read(a, 8) if a else None
    return None if not d or len(d) < 8 else int(np.frombuffer(d, '<u8')[0])


def cstr(p, a, n=80):
    if not a or not (0x10000 < a < 0x7FFFFFFFFFFF):
        return None
    d = p.read(a, n)
    if not d:
        return None
    z = d.find(b'\x00')
    if z >= 0:
        d = d[:z]
    try:
        s = d.decode('ascii')
    except Exception:
        return None
    return s if len(s) > 2 else None


def klass_name(p, obj):
    vt = q(p, obj)
    if not vt or not (0x10000 < vt < 0x7FFFFFFFFFFF):
        return None
    k = q(p, vt)
    return cstr(p, q(p, k + 0x48)) if k and 0x10000 < k < 0x7FFFFFFFFFFF else None


def find_bytes(p, pat):
    out = []
    for base, size in p.regions:
        off = 0
        while off < size:
            n = min(16 * 1024 * 1024, size - off)
            d = p.read(base + off, n)
            if d:
                i = d.find(pat)
                while i >= 0:
                    out.append(base + off + i)
                    i = d.find(pat, i + 1)
            off += n
    return out


def find_names(p, names):
    """一遍全内存扫，同时找多个类名串。

    `find_bytes` 是一个名字扫一遍：三个组件就是 3 遍全内存遍历，冷启动从
    39 秒涨到 60 秒以上。这里合并成 1 遍：每读一块，对每个名字各 find 一次
    （bytes.find 是 C 速度，多找几个名字的额外开销远小于多读一遍内存）。

    返回 {name: [字符串地址...]}。
    """
    pats = [(n, n.encode() + b'\x00') for n in names]
    res = {n: [] for n in names}
    for base, size in p.regions:
        off = 0
        while off < size:
            n = min(16 * 1024 * 1024, size - off)
            d = p.read(base + off, n)
            if d:
                for name, pat in pats:
                    i = d.find(pat)
                    while i >= 0:
                        res[name].append(base + off + i)
                        i = d.find(pat, i + 1)
            off += n
    return res


def slots_of(p, values):
    """返回所有"槽地址"，其 qword 值属于 values"""
    vs = sorted(set(values))
    if not vs:
        return []
    hits = []
    small = len(vs) <= 8
    for base, size in p.regions:
        off = 0
        while off < size:
            n = min(16 * 1024 * 1024, size - off)
            d = p.read(base + off, n)
            if d and len(d) >= 8:
                m = len(d) // 8 * 8
                a = np.frombuffer(d[:m], dtype='<u8')
                if small:
                    mask = a == np.uint64(vs[0])
                    for v in vs[1:]:
                        mask |= a == np.uint64(v)
                    idx = np.flatnonzero(mask)
                else:
                    idx = np.flatnonzero(np.isin(a, np.array(vs, dtype=np.uint64)))
                if idx.size:
                    hits.append(base + off + idx.astype(np.int64) * 8)
            off += n
    return [int(x) for x in (np.concatenate(hits) if hits else [])]


def locate(p, name, verbose=True):
    strs = find_bytes(p, name.encode() + b'\x00')
    if verbose:
        print('  [%s] 名字出现 %d 次' % (name, len(strs)))
    klasses = set()
    for s in strs:
        for slot in slots_of(p, [s]):
            k = slot - 0x48
            if q(p, k) and cstr(p, q(p, k + 0x48)) == name:
                klasses.add(k)
    if verbose:
        print('  [%s] klass: %s' % (name, ['0x%X' % k for k in klasses]))
    if not klasses:
        return []
    # vtable: 指向 klass 的那些槽，且它们自己看起来像 vtable
    vts = set()
    for slot in slots_of(p, list(klasses)):
        # slot 处存着 klass；vtable 就是 slot 所在的对象开头附近，
        # 但我们只认"对象 qword0 == 某个地址 X，且 q(X) == klass"
        vts.add(slot)
    cand = sorted(v for v in vts if not (v in klasses))
    inst = []
    if verbose:
        print('  [%s] 候选 vtable %d 个' % (name, len(cand)))
    for slot in slots_of(p, cand):
        if klass_name(p, slot) == name:
            inst.append(slot)
    return sorted(set(inst))


def locate_many(p, names, verbose=True, timing=None):
    """一次定位多个类：4 遍全内存扫描，返回 {name: [实例...]}

    v16.3：第 1 步（找类名串）从"每个名字各扫一遍"合并成 1 遍（见 find_names），
    总遍历次数 7 → 4。`timing`（list）会收到 [('名字', 秒), ('klass', 秒),
    ('vtable', 秒), ('实例', 秒)]，用来在日志里说清到底是哪一步慢。
    """
    t0 = time.time()
    strmap = find_names(p, names)
    allstr = []
    for name in names:
        allstr.extend(strmap[name])
    if timing is not None:
        timing.append(('名字', time.time() - t0))

    t0 = time.time()
    slots = slots_of(p, allstr)
    klasses = {n: set() for n in names}
    for slot in slots:
        k = slot - 0x48
        if not q(p, k):
            continue
        nm = cstr(p, q(p, k + 0x48))
        if nm in klasses:
            klasses[nm].add(k)
    if timing is not None:
        timing.append(('klass', time.time() - t0))
    if verbose:
        for n in names:
            print('  [%s] klass: %s' % (n, ['0x%X' % k for k in sorted(klasses[n])]))

    t0 = time.time()
    allk = [k for s in klasses.values() for k in s]
    vts = {n: set() for n in names}
    for slot in slots_of(p, allk):
        if slot in allk:
            continue
        for n in names:
            if q(p, slot) in klasses[n]:
                vts[n].add(slot)
    allv = [v for s in vts.values() for v in s]
    if timing is not None:
        timing.append(('vtable', time.time() - t0))
    if verbose:
        for n in names:
            print('  [%s] 候选 vtable %d' % (n, len(vts[n])))

    t0 = time.time()
    res = {n: [] for n in names}
    for slot in slots_of(p, allv):
        for n in names:
            if q(p, slot) in vts[n] and klass_name(p, slot) == n:
                res[n].append(slot)
    if timing is not None:
        timing.append(('实例', time.time() - t0))
    return {n: sorted(set(v)) for n, v in res.items()}


def show(p, obj):
    f = lambda o: p.f32(obj + o)
    print('    obj 0x%-13X +18=0x%-13s +28=0x%-13s +48=%s +54=%-9s +E0=%s +E4=%s' % (
        obj,
        '%X' % (q(p, obj + 0x18) or 0), '%X' % (q(p, obj + 0x28) or 0),
        klass_name(p, q(p, obj + 0x48)) if q(p, obj + 0x48) else '-',
        f(0x54), f(0xE0), f(0xE4)))


def main():
    pid = int(sys.argv[1])
    p = P(pid)
    for name in sys.argv[2:]:
        print('=== %s ===' % name)
        inst = locate(p, name)
        print('  实例 %d 个' % len(inst))
        for o in inst:
            show(p, o)


if __name__ == '__main__':
    main()
