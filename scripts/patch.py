#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""patch.py -- 圈选 + 文字描述式动态修改。

核心能力：把用户在预览图上的"鼠标圈选区域"换算成模型坐标，命中实体，
再与文字意图合成的补丁一起应用到 spec.json，重新出图。

子命令:
  regions   把像素圈选框换算为模型 bbox，并列出命中的实体
  apply     应用补丁(lark/JSON)到 spec 并重新出图
  ids       列出所有实体 id 与包围盒（供精确修改）
  undo      回退到上一版 spec

坐标换算依赖 build.py 生成的 render_meta.json:
  x = xmin + px/W*(xmax-xmin)
  y = ymax - py/H*(ymax-ymin)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cadlib


def _load_meta(out_dir: str) -> dict:
    p = os.path.join(out_dir, "render_meta.json")
    if not os.path.exists(p):
        raise SystemExit(f"[error] 找不到 {p}，请先运行 build.py")
    with open(p, "r", encoding="utf-8") as fh:
        return json.load(fh)


def cmd_regions(args) -> int:
    meta = _load_meta(args.out)
    spec = cadlib.load_spec(args.spec)
    boxes = []
    for i, r in enumerate(args.rect, 1):
        vals = [float(v) for v in r.split(",")]
        if len(vals) != 4:
            print(f"[error] 圈选框需要 4 个像素值 x0,y0,x1,y1: {r}", file=sys.stderr)
            return 2
        px0, py0, px1, py1 = vals
        x0, y0 = cadlib.pixel_to_model(min(px0, px1), max(py0, py1), meta)
        x1, y1 = cadlib.pixel_to_model(max(px0, px1), min(py0, py1), meta)
        dxf_box = [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]
        ox, oy = meta.get("offset") or (0.0, 0.0)
        # 换算回 spec 坐标，才能与实体包围盒直接比较
        bbox = [round(dxf_box[0] - ox, 4), round(dxf_box[1] - oy, 4),
                round(dxf_box[2] - ox, 4), round(dxf_box[3] - oy, 4)]
        hits = cadlib.select_in_bbox(spec, bbox, mode=args.mode)
        boxes.append({"region": i, "pixels": [px0, py0, px1, py1],
                      "bbox": bbox, "bbox_dxf": [round(v, 4) for v in dxf_box],
                      "mode": args.mode, "hits": hits})
    result = {"ok": True, "pixel_size": meta["pixel_size"],
              "bbox_model": meta["bbox_model"], "regions": boxes}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.write:
        with open(args.write, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)
    return 0


def cmd_ids(args) -> int:
    spec = cadlib.load_spec(args.spec)
    rows = cadlib.entity_bboxes(cadlib.expand(spec))
    if args.filter:
        key = args.filter.lower()
        rows = [r for r in rows if key in str(r["id"]).lower() or key in r["kind"].lower()
                or key in str(r["layer"]).lower()]
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0


def cmd_apply(args) -> int:
    spec = cadlib.load_spec(args.spec)
    if args.patch:
        with open(args.patch, "r", encoding="utf-8") as fh:
            patch = json.load(fh)
    elif args.patch_json:
        patch = json.loads(args.patch_json)
    else:
        print("[error] 需要 --patch 文件或 --patch-json 字符串", file=sys.stderr)
        return 2

    if args.regions:
        meta = _load_meta(args.out)
        with open(args.regions, "r", encoding="utf-8") as fh:
            reg = json.load(fh)
        regions = []
        for item in reg.get("regions", []):
            regions.append({"id": f"R{item['region']}", "bbox": item["bbox"],
                            "mode": item.get("mode", "intersect")})
        patch["regions"] = (patch.get("regions") or []) + regions

    try:
        new_spec, log = cadlib.apply_patch(spec, patch)
    except cadlib.SpecError as exc:
        result = {"ok": False, "log": [], "errors": [str(exc)], "warnings": [],
                  "spec": args.spec, "entity_total": len(spec.get("entities") or [])}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 4

    # 版本快照，便于回退
    os.makedirs(args.out, exist_ok=True)
    hist = os.path.join(args.out, "history")
    os.makedirs(hist, exist_ok=True)
    if os.path.exists(args.spec):
        n = len([f for f in os.listdir(hist) if f.endswith(".json")]) + 1
        shutil.copy2(args.spec, os.path.join(hist, f"v{n:03d}.json"))

    cadlib.save_spec(new_spec, args.spec)

    errors, warnings = cadlib.validate_spec(new_spec)
    result = {"ok": not errors, "log": log, "errors": errors, "warnings": warnings,
              "spec": args.spec, "entity_total": len(new_spec.get("entities") or [])}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not errors else 4


def cmd_undo(args) -> int:
    hist = os.path.join(args.out, "history")
    if not os.path.isdir(hist):
        print("[error] 没有历史版本", file=sys.stderr)
        return 2
    files = sorted(f for f in os.listdir(hist) if f.endswith(".json"))
    if not files:
        print("[error] 历史中没有任何版本", file=sys.stderr)
        return 2
    last = os.path.join(hist, files[-1])
    shutil.copy2(last, args.spec)
    os.remove(last)
    print(json.dumps({"ok": True, "restored_from": last, "spec": args.spec},
                     ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="圈选 + 文字描述 -> 动态修改 CAD 图纸")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("regions", help="像素圈选框 -> 模型 bbox + 命中实体")
    r.add_argument("--spec", required=True)
    r.add_argument("--out", default="out")
    r.add_argument("--rect", action="append", required=True,
                   help="像素框 x0,y0,x1,y1，可重复传多框")
    r.add_argument("--mode", choices=["auto", "intersect", "contain"], default="auto",
                   help="auto=智能(默认，忽略把整框包住的大外框) / intersect=凡相交都算 / contain=框须完整包住实体")
    r.add_argument("--write", help="把结果写入 JSON 文件")
    r.set_defaults(func=cmd_regions)

    i = sub.add_parser("ids", help="列出实体 id 与包围盒")
    i.add_argument("--spec", required=True)
    i.add_argument("--filter", help="按 id/类型/图层关键字过滤")
    i.set_defaults(func=cmd_ids)

    a = sub.add_parser("apply", help="应用补丁并保存 spec")
    a.add_argument("--spec", required=True)
    a.add_argument("--out", default="out")
    a.add_argument("--patch", help="补丁 JSON 文件")
    a.add_argument("--patch-json", help="补丁 JSON 字符串")
    a.add_argument("--regions", help="regions 子命令输出的 JSON 文件")
    a.set_defaults(func=cmd_apply)

    u = sub.add_parser("undo", help="回退到上一版 spec")
    u.add_argument("--spec", required=True)
    u.add_argument("--out", default="out")
    u.set_defaults(func=cmd_undo)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
