#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build.py -- 把 spec.json 编译为规范 CAD 图纸（DXF + PDF + PNG + SVG）。

用法:
  python3 build.py --spec parts/part.json --out out/
  python3 build.py --spec parts/part.json --out out/ --scale 1:2 --paper A4
  python3 build.py --spec parts/part.json --out out/ --list-entities
  python3 build.py --spec parts/part.json --out out/ --crop x0,y0,x1,y1

产物:
  out/drawing.dxf   可直接被 AutoCAD / 中望 / CAXA / 浩辰 / FreeCAD 打开
  out/drawing.pdf   打印比例正确的矢量图
  out/preview.png   供用户预览与圈选的位图
  out/drawing.svg   网页预览
  out/render_meta.json 像素<->模型坐标映射、实体包围盒、比例信息
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cadlib


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="spec.json -> 规范 CAD 图纸(DXF/PDF/PNG/SVG)")
    ap.add_argument("--spec", required=True, help="spec JSON 路径")
    ap.add_argument("--out", default="out", help="输出目录")
    ap.add_argument("--paper", help="覆盖图幅 A4/A3/A2/A1/A0")
    ap.add_argument("--orientation", choices=["landscape", "portrait"], help="覆盖横/竖放")
    ap.add_argument("--scale", help="覆盖比例，如 1:2 / 2:1 / auto")
    ap.add_argument("--dpi", type=int, default=200, help="预览位图 dpi")
    ap.add_argument("--crop", help="只渲染该模型坐标区域 x0,y0,x1,y1（用于局部放大）")
    ap.add_argument("--list-entities", action="store_true", help="仅列出实体与包围盒")
    ap.add_argument("--strict", action="store_true", help="有 warning 也视为失败")
    args = ap.parse_args(argv)

    spec = cadlib.load_spec(args.spec)
    if args.paper:
        spec.setdefault("meta", {})["paper"] = args.paper
    if args.orientation:
        spec.setdefault("meta", {})["orientation"] = args.orientation
    if args.scale:
        spec.setdefault("meta", {})["scale"] = args.scale

    if args.list_entities:
        prims = cadlib.expand(spec)
        print(json.dumps(cadlib.entity_bboxes(prims), ensure_ascii=False, indent=2))
        return 0

    errors, warnings = cadlib.validate_spec(spec)
    for w in warnings:
        print(f"[warn] {w}", file=sys.stderr)
    if errors:
        for e in errors:
            print(f"[error] {e}", file=sys.stderr)
        print(json.dumps({"ok": False, "errors": errors, "warnings": warnings},
                         ensure_ascii=False), file=sys.stderr)
        return 2
    if args.strict and warnings:
        print(json.dumps({"ok": False, "errors": [], "warnings": warnings},
                         ensure_ascii=False), file=sys.stderr)
        return 3

    os.makedirs(args.out, exist_ok=True)
    dxf = os.path.join(args.out, "drawing.dxf")
    info = cadlib.compile_dxf(spec, dxf)
    # 编译器产生的警告（如自动升级图幅）也要并入，strict 才会生效
    comp_warnings = [w for w in info.get("warnings", []) if w not in warnings]
    for w in comp_warnings:
        print(f"[warn] {w}", file=sys.stderr)
    warnings = warnings + comp_warnings
    if args.strict and info.get("warnings"):
        print(json.dumps({"ok": False, "errors": [], "warnings": warnings},
                         ensure_ascii=False), file=sys.stderr)
        return 3

    crop = None
    if args.crop:
        crop = [float(v) for v in args.crop.split(",")]
        if len(crop) != 4:
            print("[error] --crop 需要 4 个数字 x0,y0,x1,y1", file=sys.stderr)
            return 2
        ox, oy = info["offset"]
        crop = [crop[0] + ox, crop[1] + oy, crop[2] + ox, crop[3] + oy]

    rmeta = cadlib.render_outputs(dxf, args.out, dpi=args.dpi, crop_bbox=crop,
                                  spec=spec if not crop else None,
                                  offset=info["offset"])

    result = {
        "ok": True,
        "dxf": dxf,
        "pdf": rmeta["pdf"],
        "png": rmeta["png"],
        "svg": rmeta["svg"],
        "render_meta": os.path.join(args.out, "render_meta.json"),
        "scale": info["scale_label"],
        "paper": info["paper"],
        "paper_requested": info.get("paper_requested", info["paper"]),
        "sheet_mm": [round(info["sheet_w"] / info["scale"], 1),
                     round(info["sheet_h"] / info["scale"], 1)],
        "warnings": warnings,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
