#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cadlib.py -- 草图参数化几何 -> 规范工程图(DXF/PDF/PNG) 编译器 + 补丁引擎。

设计原则：
  1) spec.json 是唯一事实来源(source of truth)，DXF/PDF/PNG 都是编译产物。
  2) 所有实体都有稳定的 id，补丁通过 id / 区域(bbox) 定位，可反复迭代。
  3) 图纸按真实尺寸 1:1 建模，图框与标题栏按比例因子 S 放大放进模型空间，
     出图时按 1:S 打印 -> 线宽、字高、箭头在纸面上都是规范值。

主要 API：
    load_spec / validate_spec / expand / compile_dxf / render_outputs
    apply_patch / entity_bboxes / pixel_to_model
"""
from __future__ import annotations

import json
import math
import os
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import ezdxf
from ezdxf.enums import TextEntityAlignment

# ---------------------------------------------------------------- 常量 / 标准

PAPER_SIZES = {  # (宽, 高) mm，横向
    "A4": (297.0, 210.0),
    "A3": (420.0, 297.0),
    "A2": (594.0, 420.0),
    "A1": (841.0, 594.0),
    "A0": (1189.0, 841.0),
    "A4P": (210.0, 297.0),
    "A3P": (297.0, 420.0),
}

# GB/T 14689 优先比例（放大 -> 缩小）
PREFERRED_SCALES = [
    (5, 1), (4, 1), (2.5, 1), (2, 1), (1, 1),
    (1, 1.5), (1, 2), (1, 2.5), (1, 3), (1, 4), (1, 5), (1, 6),
    (1, 10), (1, 15), (1, 20), (1, 25), (1, 50), (1, 100), (1, 200), (1, 500),
]

# GB 常用字高系列
TEXT_HEIGHTS = [1.8, 2.5, 3.5, 5.0, 7.0, 10.0, 14.0, 20.0]


def ratio_scale(num: float, den: float) -> float:
    """比例文字 num:den -> 比例因子 S（纸面尺寸 = 模型尺寸 / S）。

    1:50 -> S = 50（缩小 50 倍）；2:1 -> S = 0.5（放大 2 倍）。
    """
    return float(den) / float(num)

DEFAULT_LAYERS = {
    # 名称:     颜色 线型          线宽(1/100mm)  用途
    "OUTLINE": dict(color=7, linetype="CONTINUOUS", lineweight=50, note="粗实线-可见轮廓"),
    "THIN":    dict(color=7, linetype="CONTINUOUS", lineweight=25, note="细实线-过渡线/剖面线"),
    "HIDDEN":  dict(color=7, linetype="DASHED",     lineweight=25, note="细虚线-不可见轮廓"),
    "CENTER":  dict(color=7, linetype="CENTER",     lineweight=18, note="细点画线-中心线/轴线"),
    "PHANTOM": dict(color=7, linetype="PHANTOM",    lineweight=18, note="双点画线-假想轮廓"),
    "DIM":     dict(color=7, linetype="CONTINUOUS", lineweight=18, note="尺寸标注"),
    "TEXT":    dict(color=7, linetype="CONTINUOUS", lineweight=18, note="文字/技术要求"),
    "SYMBOL":  dict(color=7, linetype="CONTINUOUS", lineweight=25, note="符号/粗糙度/基准"),
    "FRAME":   dict(color=7, linetype="CONTINUOUS", lineweight=70, note="图框线"),
    "TITLE":   dict(color=7, linetype="CONTINUOUS", lineweight=35, note="标题栏"),
    "CONSTR":  dict(color=8, linetype="CONTINUOUS", lineweight=13, note="辅助/构造线(不打印)"),
}

VALID_LAYERS = set(DEFAULT_LAYERS) | {"0"}

GEOM_TYPES = {
    "line", "polyline", "circle", "arc", "rect", "point",
    "text", "dim_linear", "dim_aligned", "dim_radius", "dim_diameter", "dim_angular",
    "centerline", "holes_array",
}


class SpecError(Exception):
    pass


# ---------------------------------------------------------------- 工具函数

def _f(v) -> float:
    return float(v)


def _pt(p: Sequence[float]) -> Tuple[float, float]:
    if not isinstance(p, (list, tuple)) or len(p) < 2:
        raise SpecError(f"坐标格式错误: {p!r}，应为 [x, y]")
    return (_f(p[0]), _f(p[1]))


def _ang_norm(a: float) -> float:
    return a % 360.0


def _dist(p1, p2) -> float:
    return math.hypot(p2[0] - p1[0], p2[1] - p1[1])


def _unit(v) -> Tuple[float, float]:
    n = math.hypot(v[0], v[1])
    if n == 0:
        raise SpecError("零长度向量，无法计算方向")
    return (v[0] / n, v[1] / n)


def _cross(a, b) -> float:
    return a[0] * b[1] - a[1] * b[0]


def _angle_deg(v) -> float:
    return math.degrees(math.atan2(v[1], v[0]))


# ---------------------------------------------------------------- spec 读取

def load_spec(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        spec = json.load(fh)
    spec.setdefault("meta", {})
    spec.setdefault("entities", [])
    return spec


def save_spec(spec: Dict[str, Any], path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(spec, fh, ensure_ascii=False, indent=2)


def meta_of(spec: Dict[str, Any]) -> Dict[str, Any]:
    m = dict(spec.get("meta") or {})
    m.setdefault("title", "未命名零件")
    m.setdefault("drawing_no", "DWG-001")
    m.setdefault("material", "")
    m.setdefault("units", "mm")
    m.setdefault("paper", "A3")
    m.setdefault("orientation", "landscape")
    m.setdefault("scale", "auto")          # "auto" | "1:2" | "2:1" | 数值
    m.setdefault("designer", "")
    m.setdefault("checker", "")
    m.setdefault("approver", "")
    m.setdefault("company", "")
    m.setdefault("date", "")
    m.setdefault("revision", "A")
    m.setdefault("quantity", "")
    m.setdefault("sheet_of", "1/1")
    m.setdefault("text_font", "simsun.ttc")   # 兼容 AutoCAD/中望/CAXA 的中文字体
    m.setdefault("notes", [])                  # 技术要求条目
    m.setdefault("tolerance_note", "")
    return m


# ---------------------------------------------------------------- 校验

def validate_spec(spec: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """返回 (errors, warnings)。errors 阻止出图，warnings 仅提示。"""
    errors: List[str] = []
    warnings: List[str] = []
    ents = spec.get("entities") or []
    if not ents:
        errors.append("entities 为空：至少需要一个几何实体")

    meta = meta_of(spec)
    if meta["units"] not in ("mm", "inch"):
        warnings.append(f"units={meta['units']} 非 mm/inch，将按 mm 处理")
    if meta["paper"] not in PAPER_SIZES:
        errors.append(f"paper={meta['paper']} 不支持，可选: {', '.join(PAPER_SIZES)}")

    seen = set()
    for i, e in enumerate(ents):
        eid = e.get("id")
        if not eid:
            errors.append(f"entities[{i}] 缺少 id")
            continue
        if eid in seen:
            errors.append(f"id 重复: {eid}")
        seen.add(eid)
        t = e.get("type")
        if t not in GEOM_TYPES:
            errors.append(f"{eid}: 未知 type={t!r}，可选: {sorted(GEOM_TYPES)}")
            continue
        lay = e.get("layer")
        if lay and lay not in VALID_LAYERS:
            warnings.append(f"{eid}: layer={lay!r} 非标准图层，建议用 {sorted(VALID_LAYERS)}")
        if t == "line":
            try:
                p1, p2 = _pt(e["start"]), _pt(e["end"])
                if _dist(p1, p2) < 1e-9:
                    errors.append(f"{eid}: 零长度直线")
            except (KeyError, SpecError) as ex:
                errors.append(f"{eid}: {ex}")
        elif t == "circle":
            try:
                _pt(e["center"])
                if _f(e["radius"]) <= 0:
                    errors.append(f"{eid}: 半径必须 > 0")
            except (KeyError, SpecError) as ex:
                errors.append(f"{eid}: {ex}")
        elif t == "arc":
            try:
                _pt(e["center"])
                if _f(e["radius"]) <= 0:
                    errors.append(f"{eid}: 半径必须 > 0")
                if abs(_f(e.get("start_angle", 0)) - _f(e.get("end_angle", 90))) < 1e-9:
                    warnings.append(f"{eid}: 圆弧起止角相同，将被忽略")
            except (KeyError, SpecError) as ex:
                errors.append(f"{eid}: {ex}")
        elif t == "polyline":
            pts = e.get("points") or []
            if len(pts) < 2:
                errors.append(f"{eid}: polyline 至少 2 个点")
            for p in pts:
                try:
                    _pt(p)
                except SpecError as ex:
                    errors.append(f"{eid}: {ex}")
        elif t == "rect":
            try:
                c1, c2 = _pt(e["corner1"]), _pt(e["corner2"])
                if _dist(c1, c2) < 1e-9:
                    errors.append(f"{eid}: rect 尺寸为零")
            except (KeyError, SpecError) as ex:
                errors.append(f"{eid}: {ex}")
        elif t == "text":
            if not str(e.get("text", "")).strip():
                warnings.append(f"{eid}: 空文本")
            h = _f(e.get("height", 3.5))
            if h not in TEXT_HEIGHTS:
                warnings.append(f"{eid}: 字高 {h} 不在 GB 字高系列 {TEXT_HEIGHTS}")
        elif t.startswith("dim_"):
            for k in ("p1", "p2"):
                if k in e:
                    try:
                        _pt(e[k])
                    except SpecError as ex:
                        errors.append(f"{eid}: {ex}")
        elif t == "holes_array":
            if int(e.get("count", 0)) < 1:
                errors.append(f"{eid}: holes_array.count 必须 >= 1")

    # 尺寸标注建议
    n_dim = sum(1 for e in ents if str(e.get("type", "")).startswith("dim_"))
    if n_dim == 0:
        warnings.append("没有任何尺寸标注，规范图纸通常需要标注")
    return errors, warnings


# ---------------------------------------------------------------- 几何展开

def expand(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把 spec.entities(含糖语法) 展开为可直接绘制的原语列表。"""
    prims: List[Dict[str, Any]] = []
    for e in spec.get("entities") or []:
        t = e.get("type")
        eid = e.get("id")
        layer = e.get("layer") or _default_layer(t)
        base = dict(id=eid, layer=layer, src=e)

        if t == "line":
            prims.append(dict(base, kind="line", p1=_pt(e["start"]), p2=_pt(e["end"])))

        elif t == "polyline":
            pts = [_pt(p) for p in e["points"]]
            closed = bool(e.get("closed", False))
            bulges = list(e.get("bulges") or [])
            fillets = _norm_fillets(e.get("fillet"), len(pts), closed)
            if fillets:
                pts, bulges = _apply_fillets(pts, bulges, closed, fillets)
            prims.append(dict(base, kind="polyline", points=pts, bulges=bulges, closed=closed))

        elif t == "rect":
            c1, c2 = _pt(e["corner1"]), _pt(e["corner2"])
            pts = [c1, (c2[0], c1[1]), c2, (c1[0], c2[1])]
            bulges: List[float] = []
            fillets = _norm_fillets(e.get("fillet"), len(pts), True)
            if fillets:
                pts, bulges = _apply_fillets(pts, [], True, fillets)
            prims.append(dict(base, kind="polyline", points=pts, bulges=bulges, closed=True))

        elif t == "circle":
            prims.append(dict(base, kind="circle", center=_pt(e["center"]), radius=_f(e["radius"])))

        elif t == "arc":
            prims.append(dict(base, kind="arc", center=_pt(e["center"]), radius=_f(e["radius"]),
                              start=_ang_norm(_f(e.get("start_angle", 0))),
                              end=_ang_norm(_f(e.get("end_angle", 90)))))

        elif t == "point":
            prims.append(dict(base, kind="point", p=_pt(e["point"])))

        elif t == "text":
            prims.append(dict(base, kind="text", p=_pt(e["insert"]), text=str(e.get("text", "")),
                              height=_f(e.get("height", 3.5)),
                              align=e.get("align", "left"),
                              rotation=_f(e.get("rotation", 0))))

        elif t == "centerline":
            p1, p2 = _pt(e["start"]), _pt(e["end"])
            ext = _f(e.get("extend", 0))
            d = _unit((p2[0] - p1[0], p2[1] - p1[1]))
            prims.append(dict(base, kind="line",
                              p1=(p1[0] - d[0] * ext, p1[1] - d[1] * ext),
                              p2=(p2[0] + d[0] * ext, p2[1] + d[1] * ext)))

        elif t == "holes_array":
            c = _pt(e["center"])
            n = int(e.get("count", 1))
            r = _f(e["radius"])
            R = _f(e.get("pitch_radius", 0))
            a0 = _f(e.get("start_angle", 0))
            for i in range(n):
                a = math.radians(a0 + 360.0 * i / n) if n > 1 else math.radians(a0)
                cc = (c[0] + R * math.cos(a), c[1] + R * math.sin(a)) if R else c
                prims.append(dict(base, id=f"{eid}#{i + 1}", kind="circle", center=cc, radius=r))

        elif t.startswith("dim_"):
            prims.append(dict(base, kind=t))

        else:
            raise SpecError(f"{eid}: 未知 type {t!r}")

    return prims


def _default_layer(t: str) -> str:
    if t and t.startswith("dim_"):
        return "DIM"
    if t == "text":
        return "TEXT"
    if t == "centerline":
        return "CENTER"
    return "OUTLINE"


def _norm_fillets(fillet, n_vertices: int, closed: bool):
    """把 fillet 写法归一化成 [{"at": i, "radius": r}]。

    允许三种写法：
      {"at": 0, "radius": 5}       单个角
      [{"at":0,"radius":5}, ...]   多个角
      5                            数字 = 所有角同半径（快捷写法，最常用）
    """
    if fillet is None or fillet == [] or fillet == 0:
        return []
    if isinstance(fillet, (int, float)):
        r = _f(fillet)
        if r <= 0:
            return []
        cnt = n_vertices if closed else max(0, n_vertices - 1)
        return [{"at": i, "radius": r} for i in range(cnt)]
    if isinstance(fillet, dict):
        return [fillet]
    return list(fillet)


def _apply_fillets(pts, bulges, closed, fillets):
    """在折线顶点处插入相切圆弧(圆角)。fillets=[{"at": i, "radius": r}]"""
    P = [tuple(p) for p in pts]
    n0 = len(P)
    B = list(bulges or [])
    need = n0 if closed else n0 - 1
    if len(B) < need:
        B = B + [0.0] * (need - len(B))
    elif len(B) > need:
        B = B[:need]

    reqs = sorted({int(f["at"]): _f(f["radius"]) for f in fillets}.items(), reverse=True)
    for idx, r in reqs:
        n = len(P)
        if n < 3:
            raise SpecError("圆角至少需要 3 个顶点")
        if closed:
            ip, inx = (idx - 1) % n, (idx + 1) % n
        else:
            ip, inx = idx - 1, idx + 1
            if idx <= 0 or idx >= n - 1:
                raise SpecError(f"端点 {idx} 无法倒圆角(仅支持内部顶点)")
        V, Pa, Nx = P[idx], P[ip], P[inx]
        u1 = _unit((Pa[0] - V[0], Pa[1] - V[1]))
        u2 = _unit((Nx[0] - V[0], Nx[1] - V[1]))
        cos_t = max(-1.0, min(1.0, u1[0] * u2[0] + u1[1] * u2[1]))
        theta = math.acos(cos_t)
        if theta < 1e-6 or abs(theta - math.pi) < 1e-6:
            raise SpecError(f"顶点 {idx} 共线，无法倒圆角")
        tlen = r / math.tan(theta / 2.0)
        lim = 0.5 * min(_dist(Pa, V), _dist(V, Nx))
        if tlen > lim:
            raise SpecError(f"顶点 {idx} 圆角半径 {r} 过大(应 < {lim:.3f})")
        T1 = (V[0] + u1[0] * tlen, V[1] + u1[1] * tlen)
        T2 = (V[0] + u2[0] * tlen, V[1] + u2[1] * tlen)
        delta = math.pi - theta                      # 圆弧包角
        sgn = 1.0 if _cross((V[0] - Pa[0], V[1] - Pa[1]),
                            (Nx[0] - V[0], Nx[1] - V[1])) > 0 else -1.0
        bulge = sgn * math.tan(delta / 4.0)

        P = P[:idx] + [T1, T2] + P[idx + 1:]
        B = B[:idx] + [bulge] + B[idx:]
    return P, B



# ---------------------------------------------------------------- 图框 / 标题栏

def _areas(paper_w: float, paper_h: float, margin: float):
    """返回两种可用绘图区(纸面 mm)：(左区, 全区减标题栏)"""
    inner_x0, inner_y0 = 25.0, 5.0
    inner_x1, inner_y1 = paper_w - 5.0, paper_h - 5.0
    title_w, title_h = 180.0, 56.0
    left = (inner_x1 - title_w - inner_x0 - 2 * margin,
            inner_y1 - inner_y0 - 2 * margin)
    full = (inner_x1 - inner_x0 - 2 * margin,
            inner_y1 - inner_y0 - title_h - 2 * margin)
    return left, full


def choose_scale(spec: Dict[str, Any], margin_mm: float = 8.0) -> Tuple[float, str]:
    """按 GB 优先比例挑选比例因子 S（纸面尺寸 = 模型尺寸 / S）。"""
    meta = meta_of(spec)
    pw, ph = PAPER_SIZES[meta["paper"]]
    if meta.get("orientation") == "portrait":
        pw, ph = ph, pw
    (lw, lh), (fw, fh) = _areas(pw, ph, margin_mm)
    bw, bh = content_size(spec)
    bw, bh = max(bw, 1e-6), max(bh, 1e-6)

    forced = meta["scale"]
    if forced not in ("auto", None, ""):
        s = parse_scale(forced)
        return s, (f"1:{s:g}" if s >= 1 else f"{1 / s:g}:1")

    def fits(s: float) -> bool:
        return (bw / s <= lw and bh / s <= lh) or (bw / s <= fw and bh / s <= fh)

    def fill(s: float) -> float:
        a = lw * lh if (bw / s <= lw and bh / s <= lh) else fw * fh
        return (bw / s) * (bh / s) / a

    if fits(1.0) and fill(1.0) >= 0.20:
        return 1.0, "1:1"
    if fits(1.0):
        for num, den in [(2, 1), (2.5, 1), (4, 1), (5, 1)]:
            s = ratio_scale(num, den)
            if fits(s) and fill(s) <= 0.92:
                return s, f"{num:g}:{den:g}"
        return 1.0, "1:1"
    for num, den in PREFERRED_SCALES:
        s = ratio_scale(num, den)
        if s <= 1.0:
            continue
        if fits(s):
            return s, f"{num:g}:{den:g}"
    s = max(bw / fw, bh / fh)
    return s, f"1:{s:g}"


def parse_scale(v) -> float:
    """'1:2' -> 2.0 ; '2:1' -> 0.5 ; 2 -> 2.0 (表示 1:2)。返回值 S = 模型/纸面 放大倍数倒数关系:
    这里统一为 纸面尺寸 = 模型尺寸 / S。"""
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("：", ":")
    if ":" in s:
        a, b = s.split(":")
        return float(b) / float(a)
    return float(s)


def content_size(spec: Dict[str, Any]) -> Tuple[float, float]:
    b = content_bbox(spec)
    return (max(b[2] - b[0], 1e-6), max(b[3] - b[1], 1e-6))


def content_bbox(spec: Dict[str, Any]) -> List[float]:
    """内容外接框（模型坐标）。优先实测绘制范围，退化到顶点估算。"""
    real = _measure_content_bbox(spec, scale=1.0)
    if real:
        return real
    return content_bbox_fast(spec)


def content_bbox_fast(spec: Dict[str, Any]) -> List[float]:
    """按顶点/尺寸线估算的内容外接框（不建 DXF 文档，毫秒级）。"""
    boxes = [b for b in entity_bboxes(expand(spec), include_dims=True) if b.get("bbox")]
    if not boxes:
        return [0.0, 0.0, 100.0, 100.0]
    return [min(b["bbox"][0] for b in boxes), min(b["bbox"][1] for b in boxes),
            max(b["bbox"][2] for b in boxes), max(b["bbox"][3] for b in boxes)]


# ---------------------------------------------------------------- DXF 编译

def new_document(meta: Dict[str, Any], scale: float) -> "ezdxf.document.Drawing":
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = 4          # mm
    doc.header["$MEASUREMENT"] = 1
    doc.header["$LUNITS"] = 2
    doc.header["$LTSCALE"] = max(scale, 1e-6)
    doc.header["$PSLTSCALE"] = 1
    doc.header["$DIMASSOC"] = 2
    doc.header["$TEXTSIZE"] = 3.5 * scale

    # 图层
    for name, cfg in DEFAULT_LAYERS.items():
        lay = doc.layers.add(name, color=cfg["color"], linetype=cfg["linetype"])
        try:
            lay.dxf.lineweight = cfg["lineweight"]
        except Exception:
            pass
    doc.layers.get("0").dxf.color = 7

    # 文字样式：优先 TrueType 中文字体，保证中文不乱码
    font = meta.get("text_font") or "simsun.ttc"
    if "CN" not in doc.styles:
        st = doc.styles.add("CN", font=font)
        st.dxf.width = 0.75
    # 尺寸样式（GB 风格）
    if "GB" not in doc.dimstyles:
        ds = doc.dimstyles.add("GB")
        ds.dxf.dimtxt = 3.5
        ds.dxf.dimasz = 2.5
        ds.dxf.dimexe = 1.25
        ds.dxf.dimexo = 0.625
        ds.dxf.dimgap = 0.625
        ds.dxf.dimtad = 1            # 文字在尺寸线上方
        ds.dxf.dimtih = 0
        ds.dxf.dimtoh = 0
        ds.dxf.dimjust = 1           # 文本居中
        ds.dxf.dimdec = 2
        ds.dxf.dimzin = 8            # 抑制小数尾零
        ds.dxf.dimlunit = 2
        ds.dxf.dimclrd = 7
        ds.dxf.dimclre = 7
        ds.dxf.dimclrt = 7
        ds.dxf.dimlwd = 18
        ds.dxf.dimlwe = 18
        ds.dxf.dimtxsty = "CN"
        ds.dxf.dimscale = max(scale, 1e-6)
        ds.dxf.dimlfac = 1.0
    return doc



def _measure_content_bbox(spec: Dict[str, Any], scale: float) -> Optional[List[float]]:
    """在临时文档里实际绘制一遍内容，取真实包围盒（含标注几何外扩）。"""
    try:
        doc = new_document(meta_of(spec), scale)
        msp = doc.modelspace()
        for p in expand(spec):
            _draw_prim(msp, p, off=(0.0, 0.0), scale=scale)
        x0, y0, x1, y1 = _extents(doc)
        if x1 - x0 <= 0 or y1 - y0 <= 0:
            return None
        return [x0, y0, x1, y1]
    except Exception:
        return None


class _BBoxOracle:
    """内容包围盒快速估算器。

    标注几何（箭头、文字、尺寸界线）的外扩量与比例因子 S 成严格线性关系，
    实测 S=1 与 S=2 两点即可精确插值出全部候选比例的包围盒：

        bbox(S) = base + slope * S

    这样版面搜索（图幅 x 比例）不再为每个组合重画整份图纸。
    超出线性有效区时退回真实测量，保证结果与逐次重画完全一致。
    """

    #: 线性外推的安全区间（S 在纸面 mm 与模型 mm 之间的换算倍率）
    _LO = 0.05
    _HI = 150.0

    def __init__(self, spec: Dict[str, Any]):
        self.spec = spec
        self._cache: Dict[float, Optional[List[float]]] = {}
        b1 = self.measure(1.0)
        b2 = self.measure(2.0)
        self._linear = bool(b1 and b2)
        if self._linear:
            # 以 S=1 为基点：base = b1 - slope
            self._base = [b1[i] - (b2[i] - b1[i]) for i in range(4)]
            self._slope = [b2[i] - b1[i] for i in range(4)]
        self._fallback = content_bbox_fast(spec)

    def measure(self, scale: float) -> Optional[List[float]]:
        key = round(float(scale), 6)
        if key in self._cache:
            return self._cache[key]
        val = _measure_content_bbox(self.spec, scale)
        self._cache[key] = val
        return val

    def bbox(self, scale: float) -> List[float]:
        key = round(float(scale), 6)
        if key in self._cache and self._cache[key]:
            return list(self._cache[key])
        if self._linear and self._LO <= key <= self._HI:
            return [self._base[i] + self._slope[i] * key for i in range(4)]
        real = self.measure(scale)
        return list(real) if real else list(self._fallback)


def _real_content_bbox(spec: Dict[str, Any], scale: float) -> Optional[List[float]]:
    """真实测量内容包围盒（保留原接口，供需要精确值的调用方使用）。"""
    return _measure_content_bbox(spec, scale)



PAPER_ORDER = ["A4", "A3", "A2", "A1", "A0"]


def label_scale(S: float) -> str:
    """比例因子 S -> GB 比例文字（S=模型/纸面倍数）。"""
    if abs(S - 1.0) < 1e-9:
        return "1:1"
    if S >= 1.0:
        return f"1:{S:g}"
    return f"{1.0 / S:g}:1"


def _snap_scale(S: float) -> float:
    """把比例吸附到 GB/T 14690 优先比例里最接近且放得下的一档。"""
    cands = []
    for num, den in PREFERRED_SCALES:
        cands.append(ratio_scale(num, den))
    for num, den in [(2, 1), (2.5, 1), (4, 1), (5, 1), (10, 1)]:
        cands.append(ratio_scale(num, den))
    cands = sorted(set(cands))
    for c in cands:
        if c >= S - 1e-9:
            return c
    return cands[-1]



def _scale_candidates(S0: float) -> List[float]:
    """候选比例因子：原比例优先，其次 1:1、放大档、缩小档，按偏离度排序。"""
    cands: List[float] = []
    for num, den in [(1, 1), (2, 1), (2.5, 1), (4, 1), (5, 1), (10, 1)]:
        cands.append(ratio_scale(num, den))
    for num, den in PREFERRED_SCALES:
        cands.append(ratio_scale(num, den))
    cands = [c for c in dict.fromkeys(cands) if c > 0]
    cands.sort(key=lambda c: (0 if abs(c - S0) < 1e-9 else 1, abs(math.log(c / max(S0, 1e-6)))))
    return cands


def _papers_from(paper: str) -> List[str]:
    """从指定图幅开始，按 A4->A0 顺序给候选。"""
    if paper not in PAPER_ORDER:
        return [paper]
    i = PAPER_ORDER.index(paper)
    return PAPER_ORDER[i:]


def notes_extent(meta: Dict[str, Any], S: float) -> Tuple[float, float]:
    """技术要求文本块占位（纸面 mm * S）。"""
    notes = [n for n in (meta.get("notes") or []) if str(n).strip()]
    if not notes:
        return (0.0, 0.0)
    longest = max(len(str(n)) for n in notes)
    w = min(max(60.0, 4.2 * longest + 6.0), 150.0) * S
    h = (14.0 + 6.0 * len(notes)) * S
    return (w, h)


def _layout_region(meta: Dict[str, Any], paper: str, S: float,
                   cb: Sequence[float]) -> Optional[Tuple[float, float, float, float]]:
    """在给定图幅/比例下找一个不与标题栏、技术要求重叠的绘图区。

    返回 (x0, y0, x1, y1) 纸面坐标；放不下返回 None。
    """
    pw, ph = PAPER_SIZES[paper]
    if meta.get("orientation") == "portrait":
        pw, ph = ph, pw
    sheet_w, sheet_h = pw * S, ph * S
    margin = 8.0 * S
    title_w, title_h = 180.0 * S, 56.0 * S
    ix0, iy0 = 25.0 * S, 5.0 * S
    ix1, iy1 = sheet_w - 5.0 * S, sheet_h - 5.0 * S
    cw = max(cb[2] - cb[0], 1e-6)
    ch = max(cb[3] - cb[1], 1e-6)
    nw, nh = notes_extent(meta, S)

    # 候选1：标题栏左侧的整高区域，技术要求放左上，图形放在其下方/右侧
    # 候选2：标题栏上方区域（技术要求移到左侧，图形在右）
    cands: List[Tuple[float, float, float, float]] = []

    # 候选1：图形区 = 内框减标题栏宽度
    a_x0, a_y0 = ix0 + margin, iy0 + margin
    a_x1, a_y1 = ix1 - title_w - margin, iy1 - margin
    if a_x1 > a_x0 and a_y1 > a_y0:
        # 1a: 技术要求占上方一块，图形在其下方
        if nw and nh and (a_y1 - a_y0 - nh) > 0:
            sub = (a_x0, a_y0, a_x1, a_y1 - nh)
            if (sub[2] - sub[0]) >= cw and (sub[3] - sub[1]) >= ch:
                cands.append(sub)
        # 1b: 技术要求占左侧一条，图形在其右侧
        if nw and (a_x1 - a_x0 - nw) > 0:
            sub = (a_x0 + nw, a_y0, a_x1, a_y1)
            if (sub[2] - sub[0]) >= cw and (sub[3] - sub[1]) >= ch:
                cands.append(sub)
        # 1c: 无技术要求，整块给图形
        if not nw:
            if (a_x1 - a_x0) >= cw and (a_y1 - a_y0) >= ch:
                cands.append((a_x0, a_y0, a_x1, a_y1))

    # 候选2：整幅宽度、标题栏"上方"（底边必须抬到标题栏顶线以上）
    b_x0, b_y0 = ix0 + margin, iy0 + title_h + margin
    b_x1, b_y1 = ix1 - margin, iy1 - title_h - margin
    if b_x1 > b_x0 and b_y1 > b_y0:
        sub = (b_x0, b_y0, b_x1, b_y1)
        if nw and nh:
            # 技术要求放左上角，图形区扣掉左侧一条
            if (sub[2] - sub[0] - nw) >= cw and (sub[3] - sub[1]) >= ch:
                cands.append((sub[0] + nw, sub[1], sub[2], sub[3]))
            elif (sub[2] - sub[0]) >= cw and (sub[3] - sub[1] - nh) >= ch:
                cands.append((sub[0], sub[1], sub[2], sub[3] - nh))
        else:
            if (sub[2] - sub[0]) >= cw and (sub[3] - sub[1]) >= ch:
                cands.append(sub)

    if not cands:
        return None
    # 选面积最大的一块（可用性最好）
    return max(cands, key=lambda r: (r[2] - r[0]) * (r[3] - r[1]))


def compile_dxf(spec: Dict[str, Any], out_dxf: str) -> Dict[str, Any]:
    """把 spec 编译为 DXF。返回构建信息(比例、图幅、图框原点等)。"""
    errors, warnings = validate_spec(spec)
    if errors:
        raise SpecError("spec 校验失败:\n  - " + "\n  - ".join(errors))

    meta = meta_of(spec)
    S, _ = choose_scale(spec)
    doc = new_document(meta, S)
    msp = doc.modelspace()

    # ---- 版面：几何 + 标注 + 技术要求 + 标题栏 全部不重叠才算放得下。
    #      选优顺序：① 原尺寸 1:1（可升图幅）→ ② 放大 → ③ 缩小，保证出图不压框。
    base_paper = meta["paper"]
    papers = _papers_from(base_paper)
    scale_label = label_scale(S)

    combos: List[Tuple[int, float, List[float], Tuple[float, float, float, float]]] = []
    # 包围盒估算器：只真实测量 S=1 与 S=2 两点，其余按线性关系推算，
    # 把原来的 (图幅 x 比例) 次整份重画压缩成常数次。
    oracle = _BBoxOracle(spec)
    cand_scales = _scale_candidates(S)
    for pidx, paper in enumerate(papers):
        for S_try in cand_scales:
            cb_t = oracle.bbox(S_try)
            reg = _layout_region(meta, paper, S_try, cb_t)
            if reg is not None:
                combos.append((pidx, S_try, cb_t, reg))

    if not combos:
        warnings.append("当前图幅放不下图形，已按最大图幅强制排布，请缩减图形尺寸")
        paper = papers[-1]
        S_try = cand_scales[-1]
        cb_t = oracle.bbox(S_try)
        pw0, ph0 = PAPER_SIZES[paper]
        if meta.get("orientation") == "portrait":
            pw0, ph0 = ph0, pw0
        combos = [(len(papers) - 1, S_try, cb_t,
                   (30.0 * S_try, 10.0 * S_try, pw0 * S_try - 10.0 * S_try, ph0 * S_try - 10.0 * S_try))]

    def _pref(c):
        pidx, S_try = c[0], c[1]
        if abs(S_try - 1.0) < 1e-9:
            tier = 0                      # 1:1 最优
        elif S_try < 1.0:
            tier = 1                      # 放大次之
        else:
            tier = 2                      # 缩小最后
        return (tier, pidx, abs(math.log(max(S_try, 1e-6))))

    pidx, S, cb, (rx0, ry0, rx1, ry1) = min(combos, key=_pref)
    paper = papers[pidx]
    scale_label = label_scale(S)
    pw, ph = PAPER_SIZES[paper]
    if meta.get("orientation") == "portrait":
        pw, ph = ph, pw
    sheet_w, sheet_h = pw * S, ph * S
    if paper != base_paper:
        warnings.append(f"图幅由 {base_paper} 自动升级为 {paper}（保证比例 {scale_label} 下不与标题栏重叠）")

    cx0, cy0 = cb[0], cb[1]
    cw, ch = cb[2] - cx0, cb[3] - cy0
    off_x = rx0 + (rx1 - rx0 - cw) / 2.0 - cx0
    off_y = ry0 + (ry1 - ry0 - ch) / 2.0 - cy0

    prims = expand(spec)
    id_map: Dict[str, Any] = {}
    for p in prims:
        ents = _draw_prim(msp, p, off=(off_x, off_y), scale=S)
        id_map.setdefault(p["id"], []).extend(ents)

    _draw_frame(msp, sheet_w, sheet_h, S)
    _draw_title_block(msp, sheet_w, sheet_h, S, meta, scale_label)
    _draw_notes(msp, sheet_w, sheet_h, S, meta)

    doc.saveas(out_dxf)
    return dict(scale=S, scale_label=scale_label, paper=paper,
                paper_requested=base_paper,
                sheet_w=sheet_w, sheet_h=sheet_h, offset=[off_x, off_y],
                errors=errors, warnings=warnings, entity_count=len(prims))


def _draw_prim(msp, p: Dict[str, Any], off, scale: float) -> List[Any]:
    layer = p["layer"]
    ox, oy = off

    def T(pt):
        return (pt[0] + ox, pt[1] + oy)

    attrs = {"layer": layer}
    out = []
    k = p["kind"]

    if k == "line":
        out.append(msp.add_line(T(p["p1"]), T(p["p2"]), dxfattribs=attrs))

    elif k == "polyline":
        pts = [T(q) for q in p["points"]]
        bul = p.get("bulges") or []
        if bul:
            data = [(x, y, bul[i] if i < len(bul) else 0.0) for i, (x, y) in enumerate(pts)]
            out.append(msp.add_lwpolyline(data, format="xyb", close=p["closed"], dxfattribs=attrs))
        else:
            out.append(msp.add_lwpolyline(pts, close=p["closed"], dxfattribs=attrs))

    elif k == "circle":
        out.append(msp.add_circle(T(p["center"]), p["radius"], dxfattribs=attrs))

    elif k == "arc":
        out.append(msp.add_arc(T(p["center"]), p["radius"], p["start"], p["end"], dxfattribs=attrs))

    elif k == "point":
        out.append(msp.add_point(T(p["p"]), dxfattribs=attrs))

    elif k == "text":
        h = p["height"] * scale
        t = msp.add_text(p["text"], height=h,
                         dxfattribs=dict(attrs, style="CN", rotation=p.get("rotation", 0)))
        _place_text(t, T(p["p"]), p.get("align", "left"))
        out.append(t)

    elif k == "dim_linear":
        e = p["src"]
        kw = {}
        if e.get("angle") is not None:
            kw["angle"] = _f(e["angle"])
        else:
            # 未指定测量方向时按尺寸线走向自动判定：竖向距离 -> 90°，否则 0°。
            # 交给 ezdxf 自行推断会得到斜角，导致标注退化成一个小箭头。
            q1, q2 = _pt(e["p1"]), _pt(e["p2"])
            kw["angle"] = 90.0 if abs(q2[1] - q1[1]) > abs(q2[0] - q1[0]) else 0.0
        d = msp.add_linear_dim(base=T(_dim_base(e)), p1=T(_pt(e["p1"])), p2=T(_pt(e["p2"])),
                               dimstyle="GB",
                               override=_dim_override(e, scale),
                               dxfattribs={"layer": "DIM"}, **kw)
        d.render()
        out.append(d.dimension)

    elif k == "dim_aligned":
        e = p["src"]
        p1, p2, base = _pt(e["p1"]), _pt(e["p2"]), _dim_base(e)
        d = msp.add_aligned_dim(p1=T(p1), p2=T(p2), distance=_signed_dist(p1, p2, base),
                                dimstyle="GB", override=_dim_override(e, scale),
                                dxfattribs={"layer": "DIM"})
        d.render()
        out.append(d.dimension)

    elif k in ("dim_radius", "dim_diameter"):
        e = p["src"]
        cen = _pt(e["center"])
        r = _f(e["radius"])
        ang = _f(e.get("angle", 45))
        fn = msp.add_radius_dim if k == "dim_radius" else msp.add_diameter_dim
        kw: Dict[str, Any] = {}
        tgt = e.get("text_at")
        if tgt:  # 指定文字中心：优先用 location(ezdxf>=1.0)，否则退化为方向角
            tgt = _pt(tgt)
            try:
                kw["location"] = T(tgt)
            except Exception:
                pass
            dx = tgt[0] - cen[0]; dy = tgt[1] - cen[1]
            if abs(dx) + abs(dy) > 1e-9:
                import math as _m
                ang = _m.degrees(_m.atan2(dy, dx))
        try:
            d = fn(center=T(cen), radius=r, angle=ang, dimstyle="GB",
                   override=_dim_override(e, scale), dxfattribs={"layer": "DIM"}, **kw)
        except TypeError:
            d = fn(center=T(cen), radius=r, angle=ang, dimstyle="GB",
                   override=_dim_override(e, scale), dxfattribs={"layer": "DIM"})
        d.render()
        out.append(d.dimension)

    elif k == "dim_angular":
        e = p["src"]
        v = _pt(e["p1"]); a = _pt(e["p2"]); b = _pt(e["p3"])
        base = _pt(e.get("base", [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2]))
        d = msp.add_angular_dim_2l(base=T(base), line1=(T(v), T(a)), line2=(T(v), T(b)),
                                   dimstyle="GB", override=_dim_override(e, scale),
                                   dxfattribs={"layer": "DIM"})
        d.render()
        out.append(d.dimension)
    return out


def _dim_base(e: Dict[str, Any]) -> Tuple[float, float]:
    """尺寸界线位置：优先 base，否则由 p1/p2 + offset(垂直偏移量) 推算。"""
    if e.get("base") is not None:
        return _pt(e["base"])
    p1, p2 = _pt(e["p1"]), _pt(e["p2"])
    off = _f(e.get("offset", 0.0))
    d = _unit((p2[0] - p1[0], p2[1] - p1[1]))
    n = (-d[1], d[0])
    mid = ((p1[0] + p2[0]) / 2.0, (p1[1] + p2[1]) / 2.0)
    return (mid[0] + n[0] * off, mid[1] + n[1] * off)


def _dim_override(e: Dict[str, Any], scale: float) -> Dict[str, Any]:
    ov: Dict[str, Any] = {}
    txt = e.get("text_override") or e.get("text")
    if txt:
        ov["dimtxt_text"] = str(txt)
    if e.get("tolerance"):
        t = e["tolerance"]
        if isinstance(t, (list, tuple)) and len(t) == 2:
            ov["dimtp"] = _f(t[0]); ov["dimtm"] = _f(t[1]); ov["dimtol"] = 1
    if e.get("decimals") is not None:
        ov["dimdec"] = int(e["decimals"])
    return ov


def _signed_dist(p1, p2, base) -> float:
    d = _unit((p2[0] - p1[0], p2[1] - p1[1]))
    n = (-d[1], d[0])
    return (base[0] - p1[0]) * n[0] + (base[1] - p1[1]) * n[1]


def _place_text(t, pos, align: str):
    table = {
        "left": TextEntityAlignment.LEFT,
        "center": TextEntityAlignment.MIDDLE_CENTER,
        "middle": TextEntityAlignment.MIDDLE_CENTER,
        "right": TextEntityAlignment.RIGHT,
        "top_left": TextEntityAlignment.TOP_LEFT,
        "bottom_left": TextEntityAlignment.BOTTOM_LEFT,
    }
    t.set_placement(pos, align=table.get(align, TextEntityAlignment.LEFT))


def _draw_frame(msp, w, h, S):
    lay = {"layer": "FRAME"}
    msp.add_lwpolyline([(0, 0), (w, 0), (w, h), (0, h)], close=True, dxfattribs={"layer": "THIN"})
    msp.add_lwpolyline([(25 * S, 5 * S), (w - 5 * S, 5 * S), (w - 5 * S, h - 5 * S), (25 * S, h - 5 * S)],
                       close=True, dxfattribs=lay)
    # 对中符号
    mid_y = h / 2
    for xx in (25 * S, w - 5 * S):
        msp.add_line((xx, mid_y - 4 * S), (xx, mid_y + 4 * S), dxfattribs={"layer": "FRAME"})


def _cell(msp, x0, y0, x1, y1, S):
    msp.add_lwpolyline([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], close=True,
                       dxfattribs={"layer": "TITLE"})


def _tb_text(msp, x, y, txt, h, S, align="left", rotation=0):
    if not txt:
        return
    t = msp.add_text(str(txt), height=h * S,
                     dxfattribs={"layer": "TITLE", "style": "CN", "rotation": rotation})
    _place_text(t, (x, y), align)


def _draw_title_block(msp, w, h, S, meta, scale_label):
    """GB/T 10609.1 简化标题栏 180x56，置于内框右下角。"""
    W, H = 180.0 * S, 56.0 * S
    x_r = w - 5 * S
    y_b = 5 * S
    x0, y0 = x_r - W, y_b

    _cell(msp, x0, y0, x_r, y_b + H, S)

    # 纵向分隔：右区 60，左区 120
    xm = x_r - 60 * S
    msp.add_line((xm, y0), (xm, y0 + H), dxfattribs={"layer": "TITLE"})
    xm2 = x_r - 90 * S
    msp.add_line((xm2, y0), (xm2, y0 + 16 * S), dxfattribs={"layer": "TITLE"})

    # 左区横线
    for yy in (16, 32, 44):
        msp.add_line((x0, y0 + yy * S), (xm, y0 + yy * S), dxfattribs={"layer": "TITLE"})
    # 右区横线（每 8）
    for yy in (8, 16, 24, 32, 40, 48):
        msp.add_line((xm, y0 + yy * S), (x_r, y0 + yy * S), dxfattribs={"layer": "TITLE"})

    pad = 2.0 * S
    # 单位名称
    _tb_text(msp, (x0 + xm) / 2, y0 + 50 * S, meta.get("company") or "", 5, S, "center")
    # 零件名称
    _tb_text(msp, (x0 + xm) / 2, y0 + 38 * S, meta.get("title") or "", 5, S, "center")
    # 材料 / 比例
    _tb_text(msp, x0 + pad, y0 + 26 * S, f"材料 {meta.get('material') or '—'}", 3.5, S)
    _tb_text(msp, x0 + pad, y0 + 19 * S, f"比例 {scale_label}", 3.5, S)
    _tb_text(msp, x0 + 62 * S, y0 + 26 * S, f"数量 {meta.get('quantity') or '—'}", 3.5, S)
    _tb_text(msp, x0 + 62 * S, y0 + 19 * S, f"共 {meta.get('sheet_of')} 张", 3.5, S)
    # 图号
    _tb_text(msp, x0 + pad, y0 + 5 * S, f"图号 {meta.get('drawing_no')}", 5, S)
    # 签字行
    rows = [("设计", meta.get("designer")), ("审核", meta.get("checker")),
            ("批准", meta.get("approver")), ("日期", meta.get("date")),
            ("版本", meta.get("revision"))]
    ys = [52, 44, 36, 28, 20]
    for (lbl, val), yy in zip(rows, ys):
        if yy > 56:
            continue
        _tb_text(msp, xm + pad, y0 + (yy - 8) * S + 1.0 * S, lbl, 2.5, S)
        _tb_text(msp, xm + 14 * S, y0 + (yy - 8) * S + 1.0 * S, val or "", 2.5, S)
    _tb_text(msp, xm + pad, y0 + 3 * S, "Tabbit 制图", 2.5, S)


def _draw_notes(msp, w, h, S, meta):
    notes = [n for n in (meta.get("notes") or []) if str(n).strip()]
    if not notes:
        return
    x = 28 * S
    y = (h - 5 * S) - 20 * S
    _tb_text(msp, x, y, "技术要求", 5, S)
    y -= 7 * S
    import re as _re
    for i, n in enumerate(notes, 1):
        txt = str(n).strip()
        # 已经自带 "1." / "1、" 编号时不再重复加序号
        body = txt if _re.match(r"^\d+\s*[.、)．]", txt) else f"{i}. {txt}"
        _tb_text(msp, x, y, body, 3.5, S)
        y -= 5.5 * S


# ---------------------------------------------------------------- 渲染

# 优先用“静态字体集合(.ttc)”：可变字体(如 NotoSansSC-*.ttf / *-VF)在 ezdxf 的
# 轮廓填充渲染下会把「理」「圆」等字内部的小孔填成实黑块，因此排在后面。
CJK_FONT_CANDIDATES = [
    "simsun.ttc", "simhei.ttf", "msyh.ttc",
    "NotoSansCJK-Regular.ttc", "NotoSerifCJK-Regular.ttc", "wqy-zenhei.ttc",
    "SourceHanSansSC-Regular.otf", "NotoSansSC-Regular.ttf",
]


def resolve_render_font(preferred: Optional[str] = None) -> Optional[str]:
    """找一个本机可用的中文字体用于预览渲染。DXF 中仍保留 CAD 软件通用字体名。"""
    try:
        from ezdxf.fonts import fonts as _fonts
    except Exception:
        return None
    names = ([preferred] if preferred else []) + CJK_FONT_CANDIDATES
    for name in names:
        if not name:
            continue
        try:
            if _fonts.font_manager.has_font(name):
                return name
        except Exception:
            continue
    return None


def _render_pymupdf(doc, msp, xmin, ymin, xmax, ymax, fw, fh,
                    png, pdf, svg, dpi):
    """用 PyMuPDF 后端一次绘制产出 PDF，再由该 PDF 栅格化 PNG / 导出 SVG。

    matplotlib 后端要三次 savefig（png/pdf/svg），PyMuPDF 只需一次矢量绘制，
    位图与 SVG 都从同一份 PDF 派生，约快一倍。
    返回 (pix_w, pix_h) 实际像素尺寸；不可用时抛异常由调用方回退。
    """
    import pymupdf
    from ezdxf.addons.drawing import Frontend, RenderContext, layout
    from ezdxf.addons.drawing.config import (BackgroundPolicy, ColorPolicy,
                                             Configuration, LineweightPolicy)
    from ezdxf.addons.drawing.pymupdf import PyMuPdfBackend
    from ezdxf.math import BoundingBox2d

    # 页面长宽比严格等于内容包围盒长宽比（不能取整），否则内容会被居中留白，
    # render_meta.json 的像素<->模型映射就会偏移，鼠标圈选会圈错位置
    dw, dh = abs(xmax - xmin), abs(ymax - ymin)
    mm_w = fw / dpi * 25.4
    mm_h = mm_w * dh / dw
    page = layout.Page(mm_w, mm_h, layout.Units.mm)
    rbox = BoundingBox2d([(xmin, ymin), (xmax, ymax)])

    # PyMuPDF 后端按 mm->pt 换算线宽，这里折算回 matplotlib 的“pt 当值”语义，
    # 使线宽与旧版预览逐段一致（否则缺省折算会让细线偏粗/偏细）
    cfg = Configuration(
        background_policy=BackgroundPolicy.WHITE,
        color_policy=ColorPolicy.BLACK,
        lineweight_policy=LineweightPolicy.ABSOLUTE,
        # 0.13pt 的线宽下限（1/300 英寸单位下 = 1.535），与 matplotlib 版一致
        min_lineweight=1.535,
        lineweight_scaling=1.0 / (72.0 / 25.4),
    )
    # fit_page=False + 精确 scale：让内容严格铺满页面，pixel<->model 映射才不会偏移
    settings = layout.Settings(fit_page=False, scale=mm_w / dw)
    backend = PyMuPdfBackend()
    Frontend(RenderContext(doc), backend, config=cfg).draw_layout(msp, finalize=True)
    pdf_bytes = backend.get_pdf_bytes(page, settings=settings, render_box=rbox)
    with open(pdf, "wb") as fh_:
        fh_.write(pdf_bytes)

    pdoc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    try:
        pg = pdoc[0]
        pr = pg.rect
        zoom = fw / pr.width if pr.width else 1.0
        pix = pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
        pix.save(png)
        try:
            with open(svg, "w", encoding="utf-8") as fh_:
                fh_.write(pg.get_svg_image())
        except Exception:
            pass
        return pix.width, pix.height
    finally:
        pdoc.close()


def _render_matplotlib(doc, msp, xmin, ymin, xmax, ymax, long_side,
                       png, pdf, svg, dpi):
    """matplotlib 回退渲染通道（PyMuPDF 不可用时使用）。"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from ezdxf.addons.drawing import Frontend, RenderContext
    from ezdxf.addons.drawing.config import (BackgroundPolicy, ColorPolicy,
                                             Configuration)
    from ezdxf.addons.drawing.matplotlib import MatplotlibBackend

    dw, dh = xmax - xmin, ymax - ymin
    if dw >= dh:
        fw, fh = long_side, max(200, int(long_side * dh / dw))
    else:
        fh, fw = long_side, max(200, int(long_side * dw / dh))
    fig = plt.figure(figsize=(fw / dpi, fh / dpi), dpi=dpi)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_axis_off()
    ax.set_xlim(xmin, xmax)
    ax.set_ylim(ymin, ymax)

    cfg = Configuration(
        background_policy=BackgroundPolicy.WHITE,
        color_policy=ColorPolicy.BLACK,
        min_lineweight=0.13,
    )
    backend = MatplotlibBackend(ax, adjust_figure=False)
    Frontend(RenderContext(doc), backend, config=cfg).draw_layout(msp, finalize=True)

    fig.savefig(png, dpi=dpi, facecolor="white")
    fig.savefig(pdf, facecolor="white")
    fig.savefig(svg, facecolor="white")
    plt.close(fig)
    return fw, fh


def render_outputs(dxf_path: str, out_dir: str, dpi: int = 200,
                   labels: bool = False, crop_bbox: Optional[List[float]] = None,
                   spec: Optional[Dict[str, Any]] = None,
                   offset: Optional[Sequence[float]] = None) -> Dict[str, Any]:
    """渲染 PNG/PDF/SVG 预览，并写出 render_meta.json（像素<->模型坐标映射）。

    优先用 PyMuPDF 通道（一次矢量绘制 -> PDF -> PNG/SVG），失败则回退 matplotlib。
    """
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    # 预览渲染时把文字样式切换到本机可用的中文字体，避免方框乱码
    render_font = resolve_render_font()
    if render_font:
        for st in doc.styles:
            st.dxf.font = render_font

    xmin, ymin, xmax, ymax = _extents(doc)
    if crop_bbox:
        xmin, ymin, xmax, ymax = crop_bbox
    pad = 0.02 * max(xmax - xmin, ymax - ymin)
    xmin -= pad; ymin -= pad; xmax += pad; ymax += pad
    dw, dh = xmax - xmin, ymax - ymin
    if dw <= 0 or dh <= 0:
        raise SpecError("图形包围盒无效")

    long_side = 2400
    if dw >= dh:
        fw, fh = long_side, max(200, int(long_side * dh / dw))
    else:
        fh, fw = long_side, max(200, int(long_side * dw / dh))

    png = os.path.join(out_dir, "preview.png")
    pdf = os.path.join(out_dir, "drawing.pdf")
    svg = os.path.join(out_dir, "drawing.svg")
    renderer = "pymupdf"
    try:
        pw, ph = _render_pymupdf(doc, msp, xmin, ymin, xmax, ymax, fw, fh,
                                 png, pdf, svg, dpi)
        if pw != fw or ph != fh:      # 像素尺寸以实际出图为准，保证映射不被拉伸
            fw, fh = pw, ph
    except Exception:
        renderer = "matplotlib"
        fw, fh = _render_matplotlib(doc, msp, xmin, ymin, xmax, ymax,
                                    long_side, png, pdf, svg, dpi)

    meta_out = {
        "png": png, "pdf": pdf, "svg": svg,
        "pixel_size": [fw, fh],
        "bbox_model": [xmin, ymin, xmax, ymax],
        "dpi": dpi,
        "renderer": renderer,
        "model_to_pixel": "px = (x - xmin)/(xmax-xmin)*W ; py = (ymax - y)/(ymax-ymin)*H",
        "pixel_to_model": "x = xmin + px/W*(xmax-xmin) ; y = ymax - py/H*(ymax-ymin)",
    }
    meta_out["offset"] = list(offset) if offset else [0.0, 0.0]
    if spec is not None:
        meta_out["entities"] = entity_bboxes(expand(spec), off=offset)
    with open(os.path.join(out_dir, "render_meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta_out, fh, ensure_ascii=False, indent=2)
    return meta_out


def _extents(doc) -> Tuple[float, float, float, float]:
    from ezdxf.bbox import extents as ez_extents
    box = ez_extents(doc.modelspace(), fast=True)
    if not box.has_data:
        return (0.0, 0.0, 100.0, 100.0)
    return (box.extmin.x, box.extmin.y, box.extmax.x, box.extmax.y)


# ---------------------------------------------------------------- 实体包围盒 / 选择

def entity_bboxes(prims: List[Dict[str, Any]], include_dims: bool = True,
                  off: Optional[Sequence[float]] = None) -> List[Dict[str, Any]]:
    """实体包围盒。off=(dx,dy) 时输出 DXF 空间坐标（等于 spec 坐标 + 平移量）。"""
    out = []
    for p in prims:
        k = p["kind"]
        if k.startswith("dim_") and not include_dims:
            continue
        bb = None
        if k == "line":
            bb = _bb_points([p["p1"], p["p2"]])
        elif k == "polyline":
            bb = _bb_points(p["points"])
        elif k == "circle":
            c, r = p["center"], p["radius"]
            bb = [c[0] - r, c[1] - r, c[0] + r, c[1] + r]
        elif k == "arc":
            bb = _bb_arc(p["center"], p["radius"], p["start"], p["end"])
        elif k == "point":
            bb = [p["p"][0], p["p"][1], p["p"][0], p["p"][1]]
        elif k == "text":
            bb = [p["p"][0], p["p"][1], p["p"][0], p["p"][1]]
        elif k.startswith("dim_"):
            e = p["src"]
            pts = [_pt(e[q]) for q in ("p1", "p2", "p3") if q in e]
            if k in ("dim_linear", "dim_aligned") and "p1" in e and "p2" in e:
                pts.append(_dim_base(e))          # 尺寸线实际位置，含 offset
            if k in ("dim_radius", "dim_diameter") and "center" in e:
                cen = _pt(e["center"]); r = _f(e.get("radius", 0))
                ang = math.radians(_f(e.get("angle", 45)))
                pts.extend([(cen[0] + r * math.cos(ang), cen[1] + r * math.sin(ang)),
                            (cen[0] - r * math.cos(ang), cen[1] - r * math.sin(ang))])
            if "text_at" in e:
                pts.append(_pt(e["text_at"]))
            if pts:
                bb = _bb_points(pts)
        if bb:
            if off:
                bb = [bb[0] + off[0], bb[1] + off[1], bb[2] + off[0], bb[3] + off[1]]
            out.append({"id": p["id"], "kind": k, "layer": p["layer"],
                        "bbox": [round(v, 4) for v in bb]})
    return out


def _bb_points(pts) -> List[float]:
    xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
    return [min(xs), min(ys), max(xs), max(ys)]


def _bb_arc(cen, r, a0, a1) -> List[float]:
    pts = []
    sweep = (a1 - a0) % 360.0
    for ang in (a0, a1, a0 + sweep / 2.0):
        rad = math.radians(ang)
        pts.append((cen[0] + r * math.cos(rad), cen[1] + r * math.sin(rad)))
    for q in (0, 90, 180, 270):
        if (q - a0) % 360.0 <= sweep:
            rad = math.radians(q)
            pts.append((cen[0] + r * math.cos(rad), cen[1] + r * math.sin(rad)))
    return _bb_points(pts)


def pixel_to_model(px, py, meta: Dict[str, Any]) -> Tuple[float, float]:
    W, H = meta["pixel_size"]
    xmin, ymin, xmax, ymax = meta["bbox_model"]
    x = xmin + (px / W) * (xmax - xmin)
    y = ymax - (py / H) * (ymax - ymin)
    return (x, y)


def model_to_pixel(x, y, meta: Dict[str, Any]) -> Tuple[float, float]:
    W, H = meta["pixel_size"]
    xmin, ymin, xmax, ymax = meta["bbox_model"]
    px = (x - xmin) / (xmax - xmin) * W
    py = (ymax - y) / (ymax - ymin) * H
    return (px, py)


def select_in_bbox(spec: Dict[str, Any], bbox: List[float],
                   mode: str = "auto", ids: Optional[List[str]] = None) -> List[str]:
    """返回与圈选框相关的实体 id。

    mode:
      auto      默认。intersect 的语义，但抑制"容器实体"——如果一个实体把
                整个圈选框都包住了（面积远大于圈选框），它只是背景外框，
                不是用户想圈的那个东西，予以剔除；若剔除后为空则保留。
      intersect 纯相交：只要包围盒有重叠就算命中（会命中大外框）。
      contain   框必须完整包住实体（适合"整片区域一起改"）。
    """
    x0, y0, x1, y1 = bbox
    q_area = max(1e-9, (x1 - x0) * (y1 - y0))
    hits: List[str] = []
    containers: List[str] = []
    for b in entity_bboxes(expand(spec)):
        if ids and b["id"] not in ids:
            continue
        bx0, by0, bx1, by1 = b["bbox"]
        if mode == "contain":
            ok = (bx0 >= x0 - 1e-9 and by0 >= y0 - 1e-9
                  and bx1 <= x1 + 1e-9 and by1 <= y1 + 1e-9)
            if ok:
                hits.append(b["id"])
            continue
        ok = not (bx1 < x0 or bx0 > x1 or by1 < y0 or by0 > y1)
        if not ok:
            continue
        e_area = max(1e-9, (bx1 - bx0) * (by1 - by0))
        encloses = (bx0 <= x0 and by0 <= y0 and bx1 >= x1 and by1 >= y1)
        if encloses and e_area > q_area * 3.0:
            containers.append(b["id"])
        else:
            hits.append(b["id"])
    if mode == "auto" and not hits and containers:
        return containers
    if mode == "auto":
        return hits
    return hits + containers if mode == "intersect" else hits


# ---------------------------------------------------------------- 补丁

def apply_patch(spec: Dict[str, Any], patch: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """应用补丁，返回 (新 spec, 变更日志)。补丁不修改入参。"""
    spec = json.loads(json.dumps(spec))  # deep copy
    log: List[str] = []
    ents = spec.setdefault("entities", [])
    index = {e.get("id"): i for i, e in enumerate(ents)}

    # 0) 拦截误写的补丁结构（例如整体包了一层 {"patches": [...]}），否则会被静默忽略
    known = {"meta", "regions", "targets", "delete", "delete_targets",
             "update", "transform", "add"}
    unknown = [k for k in patch.keys() if k not in known]
    if unknown:
        raise SpecError(
            "补丁包含未知字段 %s；补丁必须是顶层字段 %s 组成的对象，"
            "不要再用 patches/ops 之类的外层包装" % (unknown, sorted(known)))

    # 1) meta 覆盖
    for k, v in (patch.get("meta") or {}).items():
        spec.setdefault("meta", {})[k] = v
        log.append(f"meta.{k} = {v!r}")

    # 2) 区域选择：把 bbox 展开成 targets
    auto_targets: List[str] = []
    for reg in patch.get("regions") or []:
        bbox = reg.get("bbox")
        if not bbox:
            continue
        mode = reg.get("mode", "auto")
        hit = select_in_bbox(spec, bbox, mode=mode, ids=reg.get("ids"))
        auto_targets.extend(hit)
        log.append(f"区域 {reg.get('id', '')}{bbox} 选中 {len(hit)} 个实体: {hit}")

    targets = []
    for t in (patch.get("targets") or []) + auto_targets:
        if t not in targets:
            targets.append(t)

    # 3) 删除
    del_ids = list(patch.get("delete") or [])
    if patch.get("delete_targets"):
        del_ids.extend(targets)
    del_missing = [str(d) for d in del_ids if d not in index]
    if del_missing:
        raise SpecError("delete 引用了不存在的实体: " + ", ".join(del_missing)
                        + "；先用 patch.py ids 或 regions 确认 id")
    keep = []
    for e in ents:
        if e.get("id") in del_ids:
            log.append(f"删除 {e.get('id')} ({e.get('type')})")
        else:
            keep.append(e)
    spec["entities"] = ents = keep
    index = {e.get("id"): i for i, e in enumerate(ents)}

    # 4) 修改
    # id 写错是最常见的改图失败原因，这里直接报错而不是静默跳过，
    # 否则用户以为改了、实际图没变。
    missing_upd = []
    for upd in patch.get("update") or []:
        tid = upd.get("id")
        if tid not in index:
            missing_upd.append(str(tid))
            continue
        i = index[tid]
        for k, v in (upd.get("set") or {}).items():
            ents[i][k] = v
            log.append(f"更新 {tid}.{k} = {v!r}")

    if missing_upd:
        raise SpecError(
            "update 引用了不存在的实体: " + ", ".join(missing_upd)
            + "；先用 patch.py ids 或 regions 确认 id")

    # 5) 移动/复制/旋转（批量几何变换）
    for mv in patch.get("transform") or []:
        sel = mv.get("targets") or []
        if mv.get("region"):
            sel = list(dict.fromkeys(sel + select_in_bbox(spec, mv["region"], mode=mv.get("mode", "auto"))))
        dx = _f(mv.get("dx", 0)); dy = _f(mv.get("dy", 0))
        rot = _f(mv.get("rotate", 0)); about = _pt(mv.get("about", [0, 0]))
        sc = _f(mv.get("scale", 1.0))
        for tid in sel:
            if tid not in index:
                continue
            ents[index[tid]] = _transform_entity(ents[index[tid]], dx, dy, rot, about, sc)
            log.append(f"变换 {tid} (dx={dx}, dy={dy}, rot={rot}, scale={sc})")

    # 6) 新增
    for e in patch.get("add") or []:
        if not e.get("id"):
            e["id"] = _next_id(spec, e.get("type", "E"))
        if e["id"] in index:
            log.append(f"[跳过] add: id {e['id']} 已存在，自动改名")
            e["id"] = _next_id(spec, e.get("type", "E"))
        ents.append(e)
        index[e["id"]] = len(ents) - 1
        log.append(f"新增 {e['id']} ({e.get('type')})")

    return spec, log


def _transform_entity(e: Dict[str, Any], dx, dy, rot, about, sc) -> Dict[str, Any]:
    e = json.loads(json.dumps(e))
    a = math.radians(rot)
    ca, sa = math.cos(a), math.sin(a)

    def f(p):
        x, y = _pt(p)
        x, y = x - about[0], y - about[1]
        x, y = x * sc, y * sc
        x, y = x * ca - y * sa, x * sa + y * ca
        return [round(x + about[0] + dx, 6), round(y + about[1] + dy, 6)]

    for key in ("start", "end", "corner1", "corner2", "center", "insert", "point", "p1", "p2", "p3", "base"):
        if key in e:
            e[key] = f(e[key])
    if "points" in e:
        e["points"] = [f(p) for p in e["points"]]
    if rot and "rotation" in e:
        e["rotation"] = _f(e["rotation"]) + rot
    if "start_angle" in e:
        e["start_angle"] = _ang_norm(_f(e["start_angle"]) + rot)
        e["end_angle"] = _ang_norm(_f(e.get("end_angle", 0)) + rot)
    if "radius" in e:
        e["radius"] = round(_f(e["radius"]) * sc, 6)
    if "pitch_radius" in e:
        e["pitch_radius"] = round(_f(e["pitch_radius"]) * sc, 6)
    return e


def _next_id(spec: Dict[str, Any], t: str) -> str:
    prefix = {"line": "L", "circle": "C", "arc": "A", "polyline": "P", "rect": "R",
              "text": "T", "dim_linear": "D", "dim_aligned": "D", "dim_radius": "D",
              "dim_diameter": "D", "dim_angular": "D", "centerline": "CL",
              "holes_array": "H"}.get(str(t), "E")
    existing = {e.get("id") for e in spec.get("entities") or []}
    i = 1
    while f"{prefix}{i}" in existing:
        i += 1
    return f"{prefix}{i}"
