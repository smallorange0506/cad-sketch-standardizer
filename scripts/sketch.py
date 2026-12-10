#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sketch.py -- 草图(手绘/照片/扫描)预处理，把"不标准的草图"变成可量化的几何。

三个能力:
  inspect 输出草图基本信息(尺寸、对比度、墨量)，判断能否自动矢量化
  grid    给草图叠加坐标网格 + 像素标尺，便于读出各特征点的像素坐标
  trace   自动矢量化：骨架化 -> 拆分支 -> 拟合 -> 生成结构化 spec 初稿

用法:
  python3 sketch.py inspect --image sketch.jpg
  python3 sketch.py grid  --image sketch.jpg --out out --cell 50
  python3 sketch.py trace --image sketch.jpg --out out --width 700
"""
from __future__ import annotations

import argparse
import json
import math
import copy
import os
import sys
from typing import List, Tuple

import numpy as np


# ---------------------------------------------------------------- 骨架化

def thin_zhang_suen(binary: np.ndarray, max_iter: int = 80) -> np.ndarray:
    """Zhang-Suen 细化，把粗线条压成单像素骨架（无需 opencv-contrib）。"""
    img = (binary > 0).astype(np.uint8)
    for _ in range(max_iter):
        changed = False
        for step in (0, 1):
            p = np.pad(img, 1, mode="constant")
            P2 = p[:-2, 1:-1]; P3 = p[:-2, 2:]; P4 = p[1:-1, 2:]; P5 = p[2:, 2:]
            P6 = p[2:, 1:-1]; P7 = p[2:, :-2]; P8 = p[1:-1, :-2]; P9 = p[:-2, :-2]
            B = (P2 + P3 + P4 + P5 + P6 + P7 + P8 + P9)
            seq = [P2, P3, P4, P5, P6, P7, P8, P9, P2]
            A = sum(((seq[i] == 0) & (seq[i + 1] == 1)).astype(np.uint8) for i in range(8))
            if step == 0:
                cond = ((P2 * P4 * P6) == 0) & ((P4 * P6 * P8) == 0)
            else:
                cond = ((P2 * P4 * P8) == 0) & ((P2 * P6 * P8) == 0)
            mask = (img == 1) & (B >= 2) & (B <= 6) & (A == 1) & cond
            if mask.any():
                img[mask] = 0
                changed = True
        if not changed:
            break
    return img


# ---------------------------------------------------------------- 图遍历

def _neighbors(y: int, x: int):
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dy == 0 and dx == 0:
                continue
            yield y + dy, x + dx


def _degree(skel: np.ndarray, y: int, x: int) -> int:
    h, w = skel.shape
    c = 0
    for ny, nx in _neighbors(y, x):
        if 0 <= ny < h and 0 <= nx < w and skel[ny, nx]:
            c += 1
    return c


def skeleton_paths(skel: np.ndarray, min_len: int = 12) -> List[List[Tuple[int, int]]]:
    """把骨架拆成若干简单路径（按节点度>2 的交叉点断开）。"""
    h, w = skel.shape
    pts = set(map(tuple, np.argwhere(skel)))          # (y, x)
    deg = {p: _degree(skel, p[0], p[1]) for p in pts}
    nodes = {p for p in pts if deg[p] != 2}            # 端点与交叉点
    visited_edges = set()
    paths: List[List[Tuple[int, int]]] = []

    def walk(start, first):
        path = [start, first]
        visited_edges.add(frozenset((start, first)))
        prev, cur = start, first
        while cur not in nodes:
            nxt = None
            for cand in _neighbors(cur[0], cur[1]):
                if cand in pts and cand != prev and frozenset((cur, cand)) not in visited_edges:
                    nxt = cand
                    break
            if nxt is None:
                break
            visited_edges.add(frozenset((cur, nxt)))
            path.append(nxt)
            prev, cur = cur, nxt
        return path

    for n in nodes:
        for nb in _neighbors(n[0], n[1]):
            if nb in pts and frozenset((n, nb)) not in visited_edges:
                paths.append(walk(n, nb))

    # 纯闭环（没有节点）
    covered = {p for path in paths for p in path}
    rest = pts - covered
    while rest:
        s = next(iter(rest))
        loop = [s]
        prev, cur = None, s
        while True:
            nxt = None
            for cand in _neighbors(cur[0], cur[1]):
                if cand in pts and cand != prev and cand not in loop:
                    nxt = cand
                    break
            if nxt is None:
                break
            loop.append(nxt)
            prev, cur = cur, nxt
            if nxt == s:
                break
        rest -= set(loop)
        if len(loop) >= min_len:
            paths.append(loop)

    return [p for p in paths if len(p) >= min_len]


# ---------------------------------------------------------------- 拟合

def rdp(points: List[Tuple[float, float]], eps: float) -> List[Tuple[float, float]]:
    """Ramer-Douglas-Peucker 折线简化。"""
    if len(points) < 3:
        return list(points)
    p0, p1 = np.array(points[0]), np.array(points[-1])
    d = p1 - p0
    L = np.hypot(*d)
    if L < 1e-9:
        dists = [np.hypot(*(np.array(p) - p0)) for p in points]
    else:
        n = np.array([-d[1], d[0]]) / L
        dists = [abs(float(np.dot(np.array(p) - p0, n))) for p in points]
    idx = int(np.argmax(dists))
    if dists[idx] > eps:
        left = rdp(points[:idx + 1], eps)
        right = rdp(points[idx:], eps)
        return left[:-1] + right
    return [points[0], points[-1]]


def fit_circle(pts: np.ndarray):
    """最小二乘拟合圆，返回 (cx, cy, r, 残差比)。"""
    x, y = pts[:, 0], pts[:, 1]
    A = np.c_[2 * x, 2 * y, np.ones(len(x))]
    b = x ** 2 + y ** 2
    try:
        sol, *_ = np.linalg.lstsq(A, b, rcond=None)
    except np.linalg.LinAlgError:
        return None
    cx, cy = sol[0], sol[1]
    r = math.sqrt(max(sol[2] + cx ** 2 + cy ** 2, 1e-12))
    resid = np.abs(np.hypot(x - cx, y - cy) - r) / max(r, 1e-9)
    return float(cx), float(cy), float(r), float(resid.mean())


def straightness(pts: np.ndarray) -> float:
    """0..1，1 表示完全笔直（用首末点连线的最大偏离相对长度衡量）。"""
    if len(pts) < 3:
        return 1.0
    p0, p1 = pts[0], pts[-1]
    d = p1 - p0
    L = np.hypot(*d)
    if L < 1e-9:
        return 0.0
    n = np.array([-d[1], d[0]]) / L
    devs = np.abs((pts - p0) @ n)
    return float(max(0.0, 1.0 - devs.max() / L * 4.0))


def classify_path(path, H, eps, circ_tol, line_tol):
    """把像素路径分类为 line / circle / polyline，坐标翻转到 Y 向上的模型系。"""
    arr = np.array([[x, H - y] for y, x in path], dtype=float)
    closed = len(arr) > 8 and np.hypot(*(arr[0] - arr[-1])) < 6.0

    # 圆形：闭合 + 拟合残差小 + 周长闭合
    if closed:
        fc = fit_circle(arr)
        if fc and fc[3] < circ_tol:
            cx, cy, r, _ = fc
            return {"type": "circle",
                    "center": [round(cx, 2), round(cy, 2)],
                    "radius": round(r, 2)}, "circle"

    simp = rdp([tuple(p) for p in arr], eps)
    if len(simp) == 2 or straightness(arr) > 0.985:
        return {"type": "line",
                "start": [round(simp[0][0], 2), round(simp[0][1], 2)],
                "end": [round(simp[-1][0], 2), round(simp[-1][1], 2)]}, "line"

    # 闭合且顶点少 -> 矩形/多边形
    return {"type": "polyline",
            "points": [[round(p[0], 2), round(p[1], 2)] for p in simp],
            "closed": bool(closed)}, "polygon"


def merge_collinear(entities: List[dict], tol_deg: float = 2.0) -> List[dict]:
    """合并共线的碎片直线（骨架化会把一条线断成几段）。"""
    lines = [e for e in entities if e["type"] == "line"]
    others = [e for e in entities if e["type"] != "line"]
    used = [False] * len(lines)
    out: List[dict] = []

    def ang(e):
        dx = e["end"][0] - e["start"][0]
        dy = e["end"][1] - e["start"][1]
        return math.degrees(math.atan2(dy, dx)) % 180.0

    def gap(a, b) -> float:
        ends_a = [np.array(a["start"]), np.array(a["end"])]
        ends_b = [np.array(b["start"]), np.array(b["end"])]
        best = 1e18
        for i, ea in enumerate(ends_a):
            for j, eb in enumerate(ends_b):
                d = float(np.hypot(*(ea - eb)))
                if d < best:
                    best = d
        return best

    for i in range(len(lines)):
        if used[i]:
            continue
        base = dict(lines[i])
        used[i] = True
        changed = True
        while changed:
            changed = False
            for j in range(len(lines)):
                if used[j]:
                    continue
                da = abs(ang(base) - ang(lines[j]))
                da = min(da, 180.0 - da)
                if da <= tol_deg and gap(base, lines[j]) < 8.0:
                    pts = [base["start"], base["end"], lines[j]["start"], lines[j]["end"]]
                    far = max(((p, q) for p in pts for q in pts),
                              key=lambda pq: math.hypot(pq[0][0] - pq[1][0],
                                                        pq[0][1] - pq[1][1]))
                    base["start"], base["end"] = list(far[0]), list(far[1])
                    used[j] = True
                    changed = True
        out.append(base)
    return out + others


# ---------------------------------------------------------------- 圆检测与清理

# HoughCircles 的耗时约与「半径搜索范围层数 × 图像面积」成正比，
# 在原图上直接搜 16..384px 单次要几十秒，五轮迭代更会卡到分钟级。
# 这里把半径区间切成若干几何递增的档位，每档单独降采样到
# 「该档最大半径 <= _HOUGH_RADIUS_BUDGET」，逐档检测后再换算回原图坐标。
# 分档而不是整体降采样，是为了不让小圆被压到几个像素（会直接漏检）。
_HOUGH_RADIUS_BUDGET = 80
_HOUGH_RADIUS_START = 8.0


def _radius_bands(min_r: float, max_r: float):
    """把 [min_r, max_r] 切成几何递增的半径档，每档比值 <= 3。"""
    bands = []
    lo = max(1.0, float(min_r))
    hi = max(lo + 1.0, float(max_r))
    while lo < hi:
        nxt = min(hi, lo * 3.0)
        bands.append((lo, nxt))
        lo = nxt
    return bands or [(min_r, max_r)]


def _hough_band(gray, min_r, max_r, param2):
    """单档 Hough 检测：按该档半径降采样，返回原图坐标下的候选圆。"""
    import cv2
    ds = 1.0
    if max_r > _HOUGH_RADIUS_BUDGET:
        ds = _HOUGH_RADIUS_BUDGET / float(max_r)
    src = gray
    if ds < 1.0:
        src = cv2.resize(gray, None, fx=ds, fy=ds, interpolation=cv2.INTER_AREA)
    s_min = max(3.0, min_r * ds)
    s_max = max(s_min + 1.0, max_r * ds)
    # 投票阈值随尺寸缩放：缩小后圆周采样点变少，阈值需同步下调
    s_p2 = max(10.0, param2 * ds)
    blur = cv2.GaussianBlur(src, (5, 5), 1.2)
    res = cv2.HoughCircles(
        blur, cv2.HOUGH_GRADIENT, dp=1.2,
        minDist=max(6.0, s_min * 0.5), param1=140, param2=s_p2,
        minRadius=int(round(s_min)), maxRadius=int(round(s_max)),
    )
    if res is None:
        return []
    inv = 1.0 / ds
    return [(float(x) * inv, float(y) * inv, float(r) * inv) for x, y, r in res[0]]


def _hough_once(gray, min_r, max_r, param2):
    """全半径范围圆检测：分档检测并去重合并。

    降采样只影响候选生成，候选之后都会在原始分辨率上经
    refine_circle / ring_profile / _ring_sectors 复核，精度由此保证。
    """
    out = []
    for (lo, hi) in _radius_bands(min_r, max_r):
        out.extend(_hough_band(gray, lo, hi, param2))
    return _dedupe_circles(out)


def _dedupe_circles(circles):
    """按「同圆心 + 近似同半径」去重相邻档位重复检出的同一个圆。

    候选动辄上千个，这里用网格分桶只比较邻近桶，避免 O(n^2) 的两两比较
    （纯 Python 全量比对在上千候选时会跑掉几十秒）。
    """
    cell = max(8.0, float(_HOUGH_RADIUS_BUDGET))
    grid = {}
    kept = []
    for (x, y, r) in circles:
        gx, gy = int(x // cell), int(y // cell)
        dup = False
        for ix in (gx - 1, gx, gx + 1):
            for iy in (gy - 1, gy, gy + 1):
                for (kx, ky, kr) in grid.get((ix, iy), ()):
                    big = r if r > kr else kr
                    if abs(r - kr) <= max(2.0, 0.12 * big) and \
                            math.hypot(x - kx, y - ky) <= max(4.0, 0.25 * big):
                        dup = True
                        break
                if dup:
                    break
            if dup:
                break
        if not dup:
            kept.append((x, y, r))
            grid.setdefault((gx, gy), []).append((x, y, r))
    return kept


def _ring_cover(binw, x, y, r, n=90):
    Hh, Ww = binw.shape
    ang = np.linspace(0, 2 * np.pi, n, endpoint=False)
    px = np.clip((x + r * np.cos(ang)).astype(int), 0, Ww - 1)
    py = np.clip((y + r * np.sin(ang)).astype(int), 0, Hh - 1)
    return float((binw[py, px] > 0).mean())


def _ring_sectors(binw, x, y, r, sectors: int = 8, per: int = 12):
    """按扇区统计圆周覆盖率。

    只有中心线穿过、没有真实圆的情况下，墨迹会集中在少数几个角度区间，
    平均覆盖率可能仍很高；要求「多数扇区都连续有墨迹」才能排除这类假圆。
    """
    Hh, Ww = binw.shape
    hits = []
    for s in range(sectors):
        a0 = 2 * math.pi * s / sectors
        ang = a0 + np.linspace(0, 2 * math.pi / sectors, per, endpoint=False)
        px = np.clip((x + r * np.cos(ang)).astype(int), 0, Ww - 1)
        py = np.clip((y + r * np.sin(ang)).astype(int), 0, Hh - 1)
        hits.append(float((binw[py, px] > 0).mean()))
    strong = sum(1 for h in hits if h >= 0.55)
    return strong / float(sectors), min(hits)


def ring_profile(binw, x, y, r, n=120):
    """返回 (覆盖率, 最大角度缺口°)，角度缺口用于判定圆环是否连续。"""
    Hh, Ww = binw.shape
    ang = np.linspace(0, 2 * np.pi, n, endpoint=False)
    px = np.clip((x + r * np.cos(ang)).astype(int), 0, Ww - 1)
    py = np.clip((y + r * np.sin(ang)).astype(int), 0, Hh - 1)
    hit = (binw[py, px] > 0).astype(np.int8)
    cov = float(hit.mean())
    if cov <= 0:
        return 0.0, 360.0
    # 环形展开后找最长连续未命中段（向量化：前缀和差值）
    ext = np.r_[hit, hit]
    miss = 1 - ext
    if not miss.any():
        return 1.0, 0.0
    idx = np.where(miss == 0)[0]
    if len(idx) == 0:
        return 0.0, 360.0
    # 用命中点之间的最大间隔
    pos = np.r_[np.where(hit > 0)[0]]
    if len(pos) == 0:
        return 0.0, 360.0
    gaps = np.diff(np.r_[pos, pos[0] + n])
    best_gap = int(min(gaps.max() - 1, n))
    return cov, 360.0 * best_gap / n


def refine_circle(ink, x, y, r, span: float = 0.22, center_span: float = 6.0):
    """圆心 + 半径联合微调，挑圆周贴合最好的一档。

    Hough 的手绘圆圆心常有 10~25px 偏差，只扫半径会把"偏心"当成"圆不对"，
    因此在圆心附近做粗网格搜索，再精修半径。
    """
    best = None
    for dx in (0.0, -center_span * 0.5, center_span * 0.5):
        for dy in (0.0, -center_span * 0.5, center_span * 0.5):
            cx, cy = x + dx, y + dy
            lo = max(6.0, r * (1 - span))
            hi = r * (1 + span)
            for rr in np.linspace(lo, hi, 11):
                cov, gap = ring_profile(ink, cx, cy, rr)
                score = cov - gap / 900.0
                if best is None or score > best[0]:
                    best = (score, cx, cy, float(rr), cov, gap)
    if best is None:
        return x, y, r, 0.0, 360.0
    _, cx, cy, rr, cov, gap = best
    return cx, cy, rr, cov, gap


def ring_profile_batch(binw, circles, n: int = 120):
    """ring_profile 的批量向量化版本。

    detect_circles 每轮要对上千个候选打分，逐个调用 ring_profile 会因为
    每次都重建角度数组 / 做 numpy 小切片而拖慢整体（实测占 1/3 时间）。
    这里把所有候选的圆周采样点一次性算出，用 flat index 查表。
    """
    circles = list(circles)
    if not circles:
        return []
    Hh, Ww = binw.shape
    ang = np.linspace(0, 2 * np.pi, n, endpoint=False)
    cos_a = np.cos(ang)[None, :]
    sin_a = np.sin(ang)[None, :]
    xs = np.array([c[0] for c in circles], dtype=np.float64)[:, None]
    ys = np.array([c[1] for c in circles], dtype=np.float64)[:, None]
    rs = np.array([c[2] for c in circles], dtype=np.float64)[:, None]
    px = np.clip((xs + rs * cos_a).astype(np.int32), 0, Ww - 1)
    py = np.clip((ys + rs * sin_a).astype(np.int32), 0, Hh - 1)
    flat = binw.ravel()
    hit = (flat[py * Ww + px] > 0).astype(np.int8)

    out = []
    for i in range(len(circles)):
        h = hit[i]
        cov = float(h.mean())
        if cov <= 0:
            out.append((0.0, 360.0))
            continue
        pos = np.where(h > 0)[0]
        if len(pos) == 0:
            out.append((0.0, 360.0))
            continue
        if len(pos) == n:
            out.append((1.0, 0.0))
            continue
        gaps = np.diff(np.r_[pos, pos[0] + n])
        out.append((cov, 360.0 * min(int(gaps.max() - 1), n) / n))
    return out






def interior_density(ink, x, y, r, shrink: float = 0.72):
    """圆内（缩到 0.72r 避开圆壁）的墨迹占比。

    真实的圆/孔内部几乎空白（除中心线外）应 <0.12；被十字中心线穿过的位置
    会形成"横竖两条墨迹"的伪圆，其内部密度也不高，因此还要看笔画是否只有两条。
    """
    Hh, Ww = ink.shape
    rr = max(2, int(r * shrink))
    x0, x1 = max(0, int(x) - rr), min(Ww, int(x) + rr + 1)
    y0, y1 = max(0, int(y) - rr), min(Hh, int(y) + rr + 1)
    if x1 <= x0 or y1 <= y0:
        return 1.0
    patch = ink[y0:y1, x0:x1] > 0
    yy, xx = np.mgrid[y0:y1, x0:x1]
    mask = (xx - x) ** 2 + (yy - y) ** 2 <= rr * rr
    if mask.sum() == 0:
        return 1.0
    return float(patch[mask].mean())


def centerline_ratio(ink, x, y, r, tol_frac: float = 0.10):
    """估计圆内墨迹落在"水平/垂直中线带"上的比例。

    伪圆（十字中心线交点处凑出的圆）的墨迹几乎全部落在两条中线上；
    真实圆内部只有中心线穿过，但圆壁本身在别的角度，因此比值明显更低。
    """
    Hh, Ww = ink.shape
    rr = max(3, int(r * 0.8))
    x0, x1 = max(0, int(x) - rr), min(Ww, int(x) + rr + 1)
    y0, y1 = max(0, int(y) - rr), min(Hh, int(y) + rr + 1)
    patch = (ink[y0:y1, x0:x1] > 0)
    if patch.size == 0:
        return 1.0
    yy, xx = np.mgrid[y0:y1, x0:x1]
    inside = (xx - x) ** 2 + (yy - y) ** 2 <= rr * rr
    if inside.sum() == 0:
        return 1.0
    band = max(2.0, r * tol_frac)
    on_cross = (np.abs(yy - y) <= band) | (np.abs(xx - x) <= band)
    ink_in = patch & inside
    total = ink_in.sum()
    if total == 0:
        return 1.0
    return float((ink_in & on_cross).sum()) / float(total)


def line_ink_ratio(ink, x1, y1, x2, y2, n=60) -> float:
    """沿直线采样，返回落在墨迹上的比例。

    HoughLinesP 会把纸纹噪点串成长假线；真实的线沿途应几乎处处有墨迹。
    """
    Hh, Ww = ink.shape
    ts = np.linspace(0.0, 1.0, n)
    px = np.clip((x1 + (x2 - x1) * ts).astype(int), 0, Ww - 1)
    py = np.clip((y1 + (y2 - y1) * ts).astype(int), 0, Hh - 1)
    return float((ink[py, px] > 0).mean())


def detect_lines_hough(gray, min_len: float, max_gap: float = 12.0,
                       thresh: int = 55, min_votes: float = 0.42,
                       min_cover: float = 0.82, binary=None, circles=None):
    """概率 Hough 直线检测 + 方向聚类合并。

    骨架路径法在交叉点和抖动处会碎成大量小段；Hough 直接在墨迹上取长段，
    对粗手绘线稳定得多。合并时要求方向一致且间距近。
    binary 可传入已遮掉圆环的二值图，避免圆弧弦被当成直线。
    """
    import cv2
    blur = cv2.GaussianBlur(gray, (3, 3), 0)
    if binary is None:
        binimg = cv2.adaptiveThreshold(blur, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                       cv2.THRESH_BINARY_INV, 41, 8)
    else:
        binimg = binary.copy()
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    binimg = cv2.morphologyEx(binimg, cv2.MORPH_OPEN, k)
    binimg = cv2.morphologyEx(binimg, cv2.MORPH_CLOSE, k)
    # 加粗后做覆盖率校验，容忍手绘线的粗细不一致
    ink = cv2.dilate(binimg, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7)))

    segs = cv2.HoughLinesP(binimg, 1, np.pi / 360.0, threshold=thresh,
                           minLineLength=int(min_len), maxLineGap=int(max_gap))
    if segs is None:
        return []
    segs = [tuple(map(float, s)) for s in np.asarray(segs).reshape(-1, 4)]
    segs = [s for s in segs if line_ink_ratio(ink, *s) >= min_cover]
    if not segs:
        return []

    def ang_of(s):
        return math.degrees(math.atan2(s[3] - s[1], s[2] - s[0])) % 180.0

    def dist_pt_seg(px, py, s):
        x1, y1, x2, y2 = s
        dx, dy = x2 - x1, y2 - y1
        L = math.hypot(dx, dy)
        if L < 1e-9:
            return math.hypot(px - x1, py - y1)
        return abs((px - x1) * dy - (py - y1) * dx) / L

    segs.sort(key=lambda s: -math.hypot(s[2] - s[0], s[3] - s[1]))
    groups: List[List[float]] = []
    for s in segs:
        placed = False
        for g in groups:
            da = abs(ang_of(g) - ang_of(s))
            da = min(da, 180.0 - da)
            if da > 4.0:
                continue
            same_line = (dist_pt_seg(s[0], s[1], g) < 7.0 and
                         dist_pt_seg(s[2], s[3], g) < 7.0)
            near = min(
                math.hypot(s[0] - g[0], s[1] - g[1]),
                math.hypot(s[0] - g[2], s[1] - g[3]),
                math.hypot(s[2] - g[0], s[3] - g[1]),
                math.hypot(s[2] - g[2], s[3] - g[3]),
            ) < max_gap * 2.5
            if same_line and near:
                pts = [(g[0], g[1]), (g[2], g[3]), (s[0], s[1]), (s[2], s[3])]
                far = max(((p, q) for p in pts for q in pts),
                          key=lambda pq: math.hypot(pq[0][0] - pq[1][0],
                                                    pq[0][1] - pq[1][1]))
                groups[groups.index(g)] = [far[0][0], far[0][1], far[1][0], far[1][1]]
                placed = True
                break
        if not placed:
            groups.append([s[0], s[1], s[2], s[3]])

    out = []
    for x1, y1, x2, y2 in groups:
        if math.hypot(x2 - x1, y2 - y1) >= min_len:
            out.append((x1, y1, x2, y2))
    return out


def detect_polygons(gray, min_area_frac: float = 0.002, approx_frac: float = 0.012):
    """检测闭合轮廓并近似成多边形（外框/型腔这类，Hough 直线无法表达"闭合"关系）。"""
    import cv2
    blur = cv2.GaussianBlur(gray, (3, 3), 0)
    binimg = cv2.adaptiveThreshold(blur, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                   cv2.THRESH_BINARY_INV, 41, 8)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    binimg = cv2.morphologyEx(binimg, cv2.MORPH_CLOSE, k, iterations=2)
    cnts, _ = cv2.findContours(binimg, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    Hh, Ww = gray.shape
    min_area = Hh * Ww * min_area_frac
    polys = []
    for c in cnts:
        area = cv2.contourArea(c)
        if area < min_area:
            continue
        per = cv2.arcLength(c, True)
        ap = cv2.approxPolyDP(c, approx_frac * per, True)
        if not (3 <= len(ap) <= 12):
            continue
        if not cv2.isContourConvex(ap) and len(ap) > 8:
            continue
        polys.append([(float(p[0][0]), float(p[0][1])) for p in ap])
    return polys


def dist_pt_segment(px, py, x1, y1, x2, y2) -> float:
    dx, dy = x2 - x1, y2 - y1
    L = math.hypot(dx, dy)
    if L < 1e-9:
        return math.hypot(px - x1, py - y1)
    return abs((px - x1) * dy - (py - y1) * dx) / L


def drop_near_polygon(entities: List[dict], polys: List[dict], tol: float = 9.0) -> List[dict]:
    """去掉与已识别闭合轮廓边重合的直线（粗线条会被 Hough 在两侧各检出一条）。"""
    edges = []
    for p in polys:
        if p["type"] != "polyline" or not p.get("closed"):
            continue
        pts = p["points"]
        for i in range(len(pts) - 1):
            edges.append((pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1]))
    if not edges:
        return entities

    out = []
    for e in entities:
        if e["type"] != "line":
            out.append(e)
            continue
        mx = (e["start"][0] + e["end"][0]) / 2.0
        my = (e["start"][1] + e["end"][1]) / 2.0
        on_edge = False
        for (x1, y1, x2, y2) in edges:
            if max(dist_pt_segment(e["start"][0], e["start"][1], x1, y1, x2, y2),
                   dist_pt_segment(e["end"][0], e["end"][1], x1, y1, x2, y2),
                   dist_pt_segment(mx, my, x1, y1, x2, y2)) <= tol:
                on_edge = True
                break
        if not on_edge:
            out.append(e)
    return out


def merge_parallel(entities: List[dict], tol_deg: float = 5.0, max_off: float = 10.0):
    """合并几乎平行、近乎共线但被粗线宽撑开的重复直线。"""
    lines = [e for e in entities if e["type"] == "line"]
    others = [e for e in entities if e["type"] != "line"]
    used = [False] * len(lines)
    out = []
    for i in range(len(lines)):
        if used[i]:
            continue
        base = dict(lines[i])
        used[i] = True
        changed = True
        while changed:
            changed = False
            for j in range(len(lines)):
                if used[j]:
                    continue
                a, b = lines[j], base
                da = abs(math.degrees(math.atan2(a["end"][1] - a["start"][1],
                                                a["end"][0] - a["start"][0])) % 180.0
                         - math.degrees(math.atan2(b["end"][1] - b["start"][1],
                                                   b["end"][0] - b["start"][0])) % 180.0)
                da = min(da, 180.0 - da)
                if da > tol_deg:
                    continue
                off = max(dist_pt_segment(a["start"][0], a["start"][1],
                                          b["start"][0], b["start"][1], b["end"][0], b["end"][1]),
                          dist_pt_segment(a["end"][0], a["end"][1],
                                          b["start"][0], b["start"][1], b["end"][0], b["end"][1]))
                if off > max_off:
                    continue
                pts = [b["start"], b["end"], a["start"], a["end"]]
                far = max(((p, q) for p in pts for q in pts),
                          key=lambda pq: math.hypot(pq[0][0] - pq[1][0], pq[0][1] - pq[1][1]))
                base["start"], base["end"] = list(far[0]), list(far[1])
                used[j] = True
                changed = True
        out.append(base)
    return out + others


def detect_circles(gray: np.ndarray, min_r: float, max_r: float, param2: float = 34,
                   max_rounds: int = 5):
    """圆检测：迭代遮罩 + 圆周覆盖率校验。

    两个必须处理的现实问题：
    1) 同心圆（凸台外圆 + 内孔）圆心重合，Hough 的 minDist 会互相抑制 → 每检出
       一个圆就把它的圆环带从图上抹掉，再检测下一轮。
    2) 粗手绘线 / 角落会让裸 Hough 大量误检 → 要求圆周上 ≥82% 采样点落在墨迹上。
    """
    import cv2
    blur = cv2.GaussianBlur(gray, (5, 5), 1.2)
    cover_map = cv2.adaptiveThreshold(blur, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                      cv2.THRESH_BINARY_INV, 41, 8)
    cover_map = cv2.dilate(cover_map,
                           cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))

    work = gray.copy()
    found = []
    for round_i in range(max_rounds):
        pool = []
        for p2 in (param2, param2 * 0.78, param2 * 0.60):
            pool.extend(_hough_once(work, min_r, max_r, p2))
        # 先用原半径做廉价筛查，只对得分最高的少量候选做圆心+半径精修
        # 批量向量化打分（逐候选调用 ring_profile 在上千候选时会成为瓶颈）
        pre = []
        for (x, y, r), (cov, gap) in zip(pool, ring_profile_batch(cover_map, pool)):
            if cov >= 0.75:
                pre.append((cov - gap / 900.0, x, y, r))
        pre.sort(key=lambda t: -t[0])
        scored = []
        for (_, x, y, r) in pre[:8]:
            x, y, r, cov, gap = refine_circle(cover_map, x, y, r)
            if cov < 0.93 or gap > 30.0:
                continue
            strong, worst = _ring_sectors(cover_map, x, y, r)
            if strong < 0.99 or worst < 0.62:
                continue
            scored.append((cov - gap / 900.0, x, y, r))
        if not scored:
            break
        scored.sort(key=lambda t: (-t[0], -t[3]))
        _, x, y, r = scored[0]
        def _dup_of_found(x, y, r):
            for (kx, ky, kr) in found:
                dc = math.hypot(x - kx, y - ky)
                if abs(r - kr) < 0.35 * max(r, kr) and dc < 0.30 * max(r, kr):
                    return True          # 同一个圆
                # 与更大的圆"近似同心但中心偏得多"的，多半是中心线凑出来的伪圆
                big = max(r, kr)
                if dc < 0.55 * big and min(r, kr) < 0.80 * big and dc > 0.14 * big:
                    return True
            return False
        duplicate = _dup_of_found(x, y, r)
        if not duplicate:
            found.append((x, y, r))
        cv2.circle(work, (int(round(x)), int(round(y))), int(round(r)), 255,
                   max(5, int(round(r * 0.30))))
        if round_i == 0 and not found:
            break
    return found



def mask_circles(binary: np.ndarray, circles, widen: float = 0.30) -> np.ndarray:
    """把已识别的圆环带从二值图里抹掉，避免圆壁再次被细化成碎线。"""
    import cv2
    out = binary.copy()
    for (x, y, r) in circles:
        th = int(max(5, round(r * widen)))
        cv2.circle(out, (int(round(x)), int(round(y))), int(round(r)), 0, th)
    return out


def path_length_px(path) -> float:
    return sum(math.hypot(path[i + 1][1] - path[i][1],
                          path[i + 1][0] - path[i][0]) for i in range(len(path) - 1))


def prune_spurs(skel: np.ndarray, paths, spur_len: float):
    """丢掉「一端是自由端点、另一端挂在交叉点上、且很短」的毛刺路径。"""
    kept = []
    for path in paths:
        d0 = _degree(skel, path[0][0], path[0][1])
        d1 = _degree(skel, path[-1][0], path[-1][1])
        ends = sorted([d0, d1])
        dangling = (ends[0] == 1 and ends[1] >= 3)
        if dangling and path_length_px(path) < spur_len:
            continue
        kept.append(path)
    return kept


def snap_quads_to_rect(entities: List[dict], tol_deg: float = 12.0,
                       tol_ratio: float = 0.06) -> List[dict]:
    """把"四条边都接近水平/垂直"的闭合四边形吸附成标准 rect。

    手绘外框往往是个歪斜四边形，直接出图很难看；只要各边偏角在容差内、
    对角点也大致成直角，就按轴对齐包围盒重算成 rect（带中心与宽高）。
    """
    out = []
    for e in entities:
        if not (e.get("type") == "polyline" and e.get("closed")):
            out.append(e)
            continue
        pts = e.get("points") or []
        if len(pts) != 4:
            out.append(e)
            continue
        bad = False
        for i in range(4):
            x1, y1 = pts[i]
            x2, y2 = pts[(i + 1) % 4]
            ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180.0
            dev = min(ang, 180.0 - ang, abs(ang - 90.0))
            if dev > tol_deg:
                bad = True
                break
        if bad:
            out.append(e)
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        w = max(xs) - min(xs)
        h = max(ys) - min(ys)
        if w <= 0 or h <= 0:
            out.append(e)
            continue
        # 四边形面积应接近其包围盒，歪太多就不当矩形
        area_q = 0.0
        for i in range(4):
            x1, y1 = pts[i]
            x2, y2 = pts[(i + 1) % 4]
            area_q += x1 * y2 - x2 * y1
        area_q = abs(area_q) / 2.0
        if area_q < (1.0 - tol_ratio * 4) * w * h:
            out.append(e)
            continue
        out.append({"type": "rect",
                    "corner1": [round(min(xs), 2), round(min(ys), 2)],
                    "corner2": [round(max(xs), 2), round(max(ys), 2)],
                    "fillet": e.get("fillet", 0),
                    "_from_polyline": e.get("id") or ""})
    return out


def dedupe_rect(entities: List[dict], tol: float = 12.0) -> List[dict]:
    """粗细笔迹会内外各识别一层矩形；尺寸差值在 tol 内视为同一个，保留大的。"""
    rects = [e for e in entities if e.get("type") == "rect"]
    others = [e for e in entities if e.get("type") != "rect"]
    def wh(r):
        x1, y1 = r["corner1"]; x2, y2 = r["corner2"]
        return (abs(x2 - x1), abs(y2 - y1),
                (x1 + x2) / 2.0, (y1 + y2) / 2.0)

    kept: List[dict] = []
    for r in sorted(rects, key=lambda z: -(wh(z)[0] * wh(z)[1])):
        w1, h1, cx1, cy1 = wh(r)
        dup = False
        for k in kept:
            w2, h2, cx2, cy2 = wh(k)
            if (math.hypot(cx1 - cx2, cy1 - cy2) < tol
                    and abs(w1 - w2) < tol * 2
                    and abs(h1 - h2) < tol * 2):
                dup = True
                break
        if not dup:
            kept.append(r)
    return others + kept


def snap_ortho(entities: List[dict], tol_deg: float = 1.6) -> List[dict]:
    """近似水平/垂直的直线吸附到正交，抵消手绘倾斜。"""
    for e in entities:
        if e["type"] != "line":
            continue
        dx = e["end"][0] - e["start"][0]
        dy = e["end"][1] - e["start"][1]
        if math.hypot(dx, dy) < 1e-6:
            continue
        a = math.degrees(math.atan2(dy, dx))
        if abs(a) <= tol_deg or abs(abs(a) - 180.0) <= tol_deg:
            y = round((e["start"][1] + e["end"][1]) / 2.0, 2)
            e["start"][1] = e["end"][1] = y
        elif abs(abs(a) - 90.0) <= tol_deg:
            x = round((e["start"][0] + e["end"][0]) / 2.0, 2)
            e["start"][0] = e["end"][0] = x
    return entities


def arc_fit(path, H, circ_tol: float, min_span: float = 0.45):
    """对一条骨架路径尝试圆拟合，返回弧片段(圆心/半径/角度跨度)。

    手绘圆常被中心线在交叉点切断，单条路径只是弧段；此处保留弧信息，
    之后按"同圆心同半径"聚类，累计跨度够大就还原成整圆。
    """
    if len(path) < 14:
        return None
    arr = np.array([[x, H - y] for y, x in path], dtype=float)
    fc = fit_circle(arr)
    if not fc:
        return None
    cx, cy, r, resid = fc
    if resid > circ_tol or r < 8:
        return None
    # 首末点不能离圆心太近（否则是毛刺而非弧）
    if abs(math.hypot(arr[0][0] - cx, arr[0][1] - cy) - r) > r * 0.35:
        return None
    ang = np.degrees(np.arctan2(arr[:, 1] - cy, arr[:, 0] - cx))
    ang = np.sort(ang % 360.0)
    gaps = np.diff(np.r_[ang, ang[0] + 360.0])
    span = math.radians(360.0 - gaps.max())
    if span < min_span:
        return None
    return {"center": [float(cx), float(cy)], "radius": float(r),
            "span": float(span), "resid": float(resid), "n": int(len(arr))}


def merge_arcs(arcs: List[dict], need: float = 0.86):
    """把同圆心同半径的弧片段聚合成整圆；不足一圈的留在 arc 列表里。"""
    used = [False] * len(arcs)
    circles, leftover = [], []
    for i, a in enumerate(arcs):
        if used[i]:
            continue
        group = [i]
        used[i] = True
        changed = True
        while changed:
            changed = False
            ref = arcs[group[0]]
            for j, b in enumerate(arcs):
                if used[j]:
                    continue
                dc = math.hypot(a["center"][0] - b["center"][0],
                                a["center"][1] - b["center"][1])
                dr = abs(a["radius"] - b["radius"])
                if dc < max(4.0, 0.18 * a["radius"]) and dr < max(3.0, 0.22 * a["radius"]):
                    group.append(j)
                    used[j] = True
                    changed = True
        span = sum(arcs[k]["span"] for k in group)
        if span >= need * 2 * math.pi:
            rs = [arcs[k]["radius"] for k in group]
            cxs = [arcs[k]["center"][0] for k in group]
            cys = [arcs[k]["center"][1] for k in group]
            circles.append({"type": "circle",
                            "center": [round(sum(cxs) / len(cxs), 2),
                                       round(sum(cys) / len(cys), 2)],
                            "radius": round(sum(rs) / len(rs), 2),
                            "note": "弧片段合并"})
        else:
            leftover.extend(arcs[k] for k in group)
    return circles, leftover


def drop_isolated(entities: List[dict], min_len: float, touch: float = 10.0) -> List[dict]:
    """剔除既短又悬空、不与任何其它图元相连的碎段（骨架毛刺残留）。"""
    def endpoints(e):
        if e["type"] == "line":
            return [e["start"], e["end"]]
        if e["type"] == "polyline":
            return [e["points"][0], e["points"][-1]]
        return []

    keep = []
    for i, e in enumerate(entities):
        if e["type"] != "line":
            keep.append(e)
            continue
        L = math.hypot(e["end"][0] - e["start"][0], e["end"][1] - e["start"][1])
        if L >= min_len:
            keep.append(e)
            continue
        ep = endpoints(e)
        attached = False
        for j, o in enumerate(entities):
            if i == j:
                continue
            for a in ep:
                for b in endpoints(o):
                    if math.hypot(a[0] - b[0], a[1] - b[1]) <= touch:
                        attached = True
                        break
                if attached:
                    break
            if attached:
                break
        if attached:
            keep.append(e)
    return keep


def dedupe_entities(entities: List[dict], tol: float = 2.0) -> List[dict]:
    """去掉重复/几乎重合的图元（同心同半径圆、同位置重复直线）。"""
    out: List[dict] = []
    for e in entities:
        dup = False
        for o in out:
            if e["type"] != o["type"]:
                continue
            if e["type"] == "circle":
                if (math.hypot(e["center"][0] - o["center"][0],
                               e["center"][1] - o["center"][1]) < tol
                        and abs(e["radius"] - o["radius"]) < tol):
                    dup = True
                    break
            elif e["type"] == "line":
                a = [e["start"], e["end"]]
                b = [o["start"], o["end"]]
                d1 = math.hypot(a[0][0] - b[0][0], a[0][1] - b[0][1]) + \
                    math.hypot(a[1][0] - b[1][0], a[1][1] - b[1][1])
                d2 = math.hypot(a[0][0] - b[1][0], a[0][1] - b[1][1]) + \
                    math.hypot(a[1][0] - b[0][0], a[1][1] - b[0][1])
                if min(d1, d2) < tol * 2:
                    dup = True
                    break
            elif e["type"] == "polyline":
                ep = e.get("points") or []
                op = o.get("points") or []
                if len(ep) and len(ep) == len(op):
                    ce = (sum(p[0] for p in ep) / len(ep),
                          sum(p[1] for p in ep) / len(ep))
                    co = (sum(p[0] for p in op) / len(op),
                          sum(p[1] for p in op) / len(op))
                    se = max(p[0] for p in ep) - min(p[0] for p in ep)
                    so = max(p[0] for p in op) - min(p[0] for p in op)
                    if (math.hypot(ce[0] - co[0], ce[1] - co[1]) < tol * 4
                            and abs(se - so) < tol * 4):
                        dup = True
                        break
        if not dup:
            out.append(e)
    return out


# ---------------------------------------------------------------- 子命令

def _load_gray(path: str):
    from PIL import Image, ImageOps
    im = Image.open(path)
    im = ImageOps.exif_transpose(im).convert("L")
    return im


def cmd_inspect(args) -> int:
    im = _load_gray(args.image)
    a = np.asarray(im, dtype=np.uint8)
    p2, p98 = np.percentile(a, (2, 98))
    thr = (float(p2) + float(p98)) / 2
    info = {
        "ok": True,
        "image": args.image,
        "size": {"width": im.width, "height": im.height},
        "ink_range": [float(p2), float(p98)],
        "contrast": float(p98 - p2),
        "ink_ratio": float((a < thr).mean()),
        "verdict": ("适合自动矢量化" if (p98 - p2) > 90 and im.width >= 400
                    else "对比度或分辨率偏低，建议用 grid 读点 + 人工定义"),
        "next": "trace 出初稿；若识别不足，用 grid 图读关键点后手写 spec",
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_grid(args) -> int:
    from PIL import ImageDraw, ImageFont
    im = _load_gray(args.image).convert("RGB")
    W, H = im.size
    cell = max(10, int(args.cell))
    d = ImageDraw.Draw(im)
    try:
        font = ImageFont.truetype("/usr/local/share/fonts/tabbit/NotoSansSC-Regular.ttf", 13)
    except Exception:
        font = ImageFont.load_default()

    for x in range(0, W, cell):
        major = (x // cell) % 5 == 0
        d.line([(x, 0), (x, H)], fill=(255, 120, 120) if major else (255, 205, 205))
        if major:
            d.text((x + 2, 2), str(x), fill=(200, 0, 0), font=font)
    for y in range(0, H, cell):
        major = (y // cell) % 5 == 0
        d.line([(0, y), (W, y)], fill=(120, 120, 255) if major else (205, 205, 255))
        if major:
            d.text((2, y + 1), str(y), fill=(0, 0, 200), font=font)

    os.makedirs(args.out, exist_ok=True)
    out = os.path.join(args.out, "sketch_grid.png")
    im.save(out)
    print(json.dumps({
        "ok": True, "grid_image": out, "size": {"width": W, "height": H},
        "cell_px": cell,
        "usage": "在网格图读出关键点 (px,py)；像素坐标翻 Y 后可直接写进 spec，"
                 "或用 --width 标定整体尺寸。",
    }, ensure_ascii=False, indent=2))
    return 0


def draw_trace_overlay(image_path: str, entities, H: int, out_path: str):
    """把识别出的图元以红色回贴到原草图，肉眼核对识别是否到位。"""
    from PIL import Image, ImageOps, ImageDraw
    im = ImageOps.exif_transpose(Image.open(image_path)).convert("RGB")
    d = ImageDraw.Draw(im)
    for e in entities:
        if e["type"] == "line":
            d.line([(e["start"][0], H - e["start"][1]),
                    (e["end"][0], H - e["end"][1])], fill=(230, 0, 0), width=3)
        elif e["type"] == "circle":
            cx, cy = e["center"]; r = e["radius"]
            d.ellipse([cx - r, H - cy - r, cx + r, H - cy + r], outline=(0, 140, 255), width=3)
        elif e["type"] == "polyline":
            pts = [(p[0], H - p[1]) for p in e["points"]]
            if e.get("closed") and len(pts) > 2:
                pts = pts + [pts[0]]
            d.line(pts, fill=(0, 150, 0), width=3)
        elif e["type"] == "rect":
            x1, y1 = e["corner1"]; x2, y2 = e["corner2"]
            d.rectangle([min(x1, x2), H - max(y1, y2),
                         max(x1, x2), H - min(y1, y2)],
                        outline=(160, 0, 200), width=3)
    im.save(out_path)
    return out_path


def cmd_trace(args) -> int:
    import cv2
    from PIL import Image, ImageOps

    im = Image.open(args.image)
    im = ImageOps.exif_transpose(im).convert("L")
    a = np.asarray(im, dtype=np.uint8)
    H, W = a.shape

    blur = cv2.GaussianBlur(a, (3, 3), 0)
    binimg = cv2.adaptiveThreshold(blur, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                  cv2.THRESH_BINARY_INV, 41, 8)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    binimg = cv2.morphologyEx(binimg, cv2.MORPH_OPEN, k)
    binimg = cv2.morphologyEx(binimg, cv2.MORPH_CLOSE, k)

    diag = math.hypot(W, H)
    raw: List[dict] = []

    # 1) 圆：Hough + 覆盖率/扇区/内部纯度校验（同心圆迭代遮罩）
    circle_geoms = []
    circle_px = []
    if not args.no_circle:
        for (x, y, r) in detect_circles(a, min_r=max(6.0, diag * 0.012),
                                        max_r=diag * 0.30, param2=args.hough_p2):
            circle_px.append((x, y, r))
            circle_geoms.append({"type": "circle",
                                 "center": [round(x, 2), round(H - y, 2)],
                                 "radius": round(r, 2),
                                 "note": "圆检测"})

    # 2) 闭环轮廓：外框/型腔
    poly_geoms = []
    if not args.no_polygon:
        for poly in detect_polygons(a, min_area_frac=args.poly_area,
                                    approx_frac=args.poly_approx):
            pts = [[round(px, 2), round(H - py, 2)] for px, py in poly]
            # 与已识别圆明显重叠的轮廓多半是圆的外接多边形，跳过
            cx = sum(p[0] for p in pts) / len(pts)
            cy = sum(p[1] for p in pts) / len(pts)
            if any(math.hypot(cx - c["center"][0], cy - c["center"][1]) < c["radius"]
                   and len(pts) > 5 for c in circle_geoms):
                continue
            poly_geoms.append({"type": "polyline", "points": pts, "closed": True,
                               "note": "轮廓近似"})

    # 3) 直线：概率 Hough
    # 注意：不要整体遮掉圆环——中心线通常穿过圆心，遮圆会把中心线一起杀掉。
    # 圆弧弦的剔除交给后面的「合并后墨迹覆盖率」过滤 + near_circle 判断。
    for (x1, y1, x2, y2) in detect_lines_hough(a, min_len=args.min_len,
                                              max_gap=args.line_gap,
                                              thresh=args.line_thresh,
                                              binary=binimg):
        raw.append({"type": "line",
                    "start": [round(x1, 2), round(H - y1, 2)],
                    "end": [round(x2, 2), round(H - y2, 2)]})

    raw = drop_isolated(raw, min_len=args.min_len * 1.2)
    merged = merge_collinear(raw, tol_deg=args.merge_deg)
    merged = merge_parallel(merged, tol_deg=5.0, max_off=10.0)

    # 合并后必须再过一遍墨迹覆盖率：merge_collinear/merge_parallel 会把
    # 互不相连的短段拼成跨图长线，这些拼出的假线沿途墨迹很稀。
    # 这里用「未遮圆」的墨迹图，因为中心线通常整条穿过圆内，遮了会误杀。
    import cv2 as _cv2
    _ink = _cv2.dilate(binimg, _cv2.getStructuringElement(_cv2.MORPH_ELLIPSE, (7, 7)))
    kept = []
    for s in merged:
        if s["type"] != "line":
            kept.append(s)
            continue
        x1, y1 = s["start"][0], H - s["start"][1]
        x2, y2 = s["end"][0], H - s["end"][1]
        if line_ink_ratio(_ink, x1, y1, x2, y2, n=80) >= args.min_cover:
            kept.append(s)
    merged = kept

    merged = snap_ortho(merged, tol_deg=args.ortho_deg)
    merged = drop_near_polygon(merged, poly_geoms, tol=10.0)

    # 落在已识别圆环带上的直线去掉（避免圆壁/圆弧弦被当成直线重复表达）
    def near_circle(seg):
        """沿线采样：若绝大多数采样点都落在同一圆环带内 → 是圆弧弦/圆壁。

        手绘画不圆，拟合出的理想圆与真实墨迹会有十几像素偏差，故带宽取
        r*0.28；同时限制只对不超过 1.6r 的短段生效，避免误杀真正切过圆的
        长轮廓线/引出线。
        """
        seg_len = math.hypot(seg["end"][0] - seg["start"][0],
                             seg["end"][1] - seg["start"][1])
        n = 12
        for c in circle_geoms:
            if seg_len > c["radius"] * 1.6:
                continue
            tol = max(5.0, c["radius"] * 0.28)
            hit = 0
            for i in range(n + 1):
                t = i / n
                px = seg["start"][0] + (seg["end"][0] - seg["start"][0]) * t
                py = seg["start"][1] + (seg["end"][1] - seg["start"][1]) * t
                if abs(math.hypot(px - c["center"][0], py - c["center"][1])
                       - c["radius"]) < tol:
                    hit += 1
            if hit >= 0.8 * (n + 1):
                return True
        return False

    merged = [s for s in merged if not (s["type"] == "line" and near_circle(s))]
    merged = merged + circle_geoms + poly_geoms
    merged = dedupe_entities(merged, tol=2.5)

    # 末道保险：合并后仍孤立的短线段基本是纸纹/毛刺拼出来的，清掉。
    merged = drop_isolated(merged, min_len=max(args.min_len * 2.6, diag * 0.055),
                           touch=14.0)

    # 歪斜四边形外框吸附成标准矩形
    if not args.no_rect:
        merged = snap_quads_to_rect(merged, tol_deg=args.rect_deg)
        for e in merged:
            if e.get("type") == "rect" and "_from_polyline" in e:
                e["note"] = "四边形轮廓吸附为矩形"
        # 内外轮廓会被各识别一次（双线），吸附成矩形后合并同尺寸的
        merged = dedupe_rect(merged, tol=diag * 0.02)

    counters = {"line": 0, "circle": 0, "polyline": 0, "rect": 0}
    entities = []
    for g in merged:
        counters[g["type"]] += 1
        prefix = {"line": "L", "circle": "C", "polyline": "P", "rect": "R"}[g["type"]]
        g["id"] = f"{prefix}{counters[g['type']]}"
        g["layer"] = "OUTLINE"
        g["note"] = g.get("note") or "自动矢量化"
        g.pop("_from_polyline", None)
        entities.append(g)

    mm_per_px = (args.width / W) if args.width else None
    entities_px = copy.deepcopy(entities)   # 对照图必须用像素坐标画

    # 有 mm_per_px 时直接把像素坐标换算成毫米，并把图形平移到第一象限，
    # 这样 spec_draft.json 可以直接喂给 build.py 出图。
    if mm_per_px and not args.keep_px:
        xs, ys = [], []
        for e in entities:
            if e["type"] == "line":
                xs += [e["start"][0], e["end"][0]]; ys += [e["start"][1], e["end"][1]]
            elif e["type"] == "circle":
                cx, cy = e["center"]; r = e["radius"]
                xs += [cx - r, cx + r]; ys += [cy - r, cy + r]
            elif e["type"] == "rect":
                xs += [e["corner1"][0], e["corner2"][0]]
                ys += [e["corner1"][1], e["corner2"][1]]
        ox = (min(xs) if xs else 0.0)
        oy = (min(ys) if ys else 0.0)
        for e in entities:
            if e["type"] == "line":
                for k in ("start", "end"):
                    e[k] = [round((e[k][0] - ox) * mm_per_px, 2),
                            round((e[k][1] - oy) * mm_per_px, 2)]
            elif e["type"] == "circle":
                e["center"] = [round((e["center"][0] - ox) * mm_per_px, 2),
                               round((e["center"][1] - oy) * mm_per_px, 2)]
                e["radius"] = round(e["radius"] * mm_per_px, 2)
            elif e["type"] == "rect":
                for k in ("corner1", "corner2"):
                    e[k] = [round((e[k][0] - ox) * mm_per_px, 2),
                            round((e[k][1] - oy) * mm_per_px, 2)]

    spec = {
        "meta": {
            "title": args.title or "草图重建件",
            "drawing_no": "SKETCH-001",
            "units": "mm",
            "paper": "A3",
            "scale": "auto",
            "notes": ["由草图自动矢量化生成初稿，尺寸与对称性需人工复核"],
        },
        "entities": entities,
        "trace_info": {
            "source_image": args.image,
            "image_size": [W, H],
            "mm_per_px": round(mm_per_px, 8) if mm_per_px else None,
            "counts": counters,
            "coordinate_note": ("已换算为毫米并平移到第一象限，可直接 build.py"
                                if (mm_per_px and not args.keep_px) else
                                "坐标为像素且 Y 轴已翻转；乘以 mm_per_px 即为毫米"),
        },
    }

    os.makedirs(args.out, exist_ok=True)
    out = os.path.join(args.out, "spec_draft.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(spec, fh, ensure_ascii=False, indent=2)

    overlay = os.path.join(args.out, "trace_overlay.png")
    try:
        draw_trace_overlay(args.image, entities_px, H, overlay)
    except Exception as exc:  # 对照图失败不影响主流程
        overlay = None
        print(f"[warn] overlay 生成失败: {exc}", file=sys.stderr)

    print(json.dumps({"ok": True, "spec": out, "overlay": overlay,
                      "counts": counters,
                      "total": len(entities),
                      "next": "看 trace_overlay.png 核对识别 -> 人工校正 spec -> build.py"},
                     ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="草图预处理: 检查 / 网格读点 / 自动矢量化")
    sub = ap.add_subparsers(dest="cmd", required=True)

    i = sub.add_parser("inspect"); i.add_argument("--image", required=True)
    i.set_defaults(func=cmd_inspect)

    g = sub.add_parser("grid")
    g.add_argument("--image", required=True)
    g.add_argument("--out", default="out")
    g.add_argument("--cell", type=int, default=50)
    g.set_defaults(func=cmd_grid)

    t = sub.add_parser("trace")
    t.add_argument("--image", required=True)
    t.add_argument("--out", default="out")
    t.add_argument("--tol", type=float, default=3.0, help="RDP 简化容差(像素)")
    t.add_argument("--circ-tol", type=float, default=0.035, help="圆拟合残差阈值")
    t.add_argument("--line-tol", type=float, default=0.02)
    t.add_argument("--merge-deg", type=float, default=3.0, help="共线合并角度容差")
    t.add_argument("--min-len", type=int, default=18, help="最短图元(像素)")
    t.add_argument("--ortho-deg", type=float, default=1.6, help="近似水平/垂直吸附角度容差")
    t.add_argument("--hough-p2", type=float, default=34.0,
                   help="Hough 圆检测累加阈值，越大越严格")
    t.add_argument("--no-circle", action="store_true", help="关闭圆检测（纯轮廓图纸时使用）")
    t.add_argument("--line-gap", type=float, default=12.0,
                   help="Hough 直线允许的最大断口(像素)：手绘断笔调大")
    t.add_argument("--line-thresh", type=int, default=55,
                   help="Hough 直线投票阈值，草稿杂乱时调大")
    t.add_argument("--min-cover", type=float, default=0.86,
                   help="直线沿途墨迹覆盖率下限，调小会更宽松、调大更能滤掉假线")
    t.add_argument("--poly-area", type=float, default=0.002,
                   help="闭环轮廓最小面积占全图比例")
    t.add_argument("--poly-approx", type=float, default=0.012,
                   help="多边形近似精度(占周长比例)，越大越简化")
    t.add_argument("--no-polygon", action="store_true", help="关闭闭环轮廓识别")
    t.add_argument("--no-rect", action="store_true",
                   help="关闭把歪斜四边形吸附成标准矩形")
    t.add_argument("--rect-deg", type=float, default=12.0,
                   help="四边形吸附为矩形的边角容差(度)")
    t.add_argument("--width", type=float, help="草图整体实际宽度 mm，用于标定并换算成毫米")
    t.add_argument("--keep-px", action="store_true",
                   help="保留像素坐标，不做毫米换算（仅调试用）")
    t.add_argument("--title")
    t.set_defaults(func=cmd_trace)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
