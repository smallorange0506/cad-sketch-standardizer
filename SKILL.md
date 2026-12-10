---
name: cad-sketch-standardizer
title: CAD草图规范化
description: 把用户上传的手绘/扫描/照片类 CAD 草图识别成参数化几何，生成带图框、标题栏、图层、尺寸标注的规范 DXF/PDF 图纸；之后支持用鼠标圈选区域加文字描述做局部动态修改，可反复迭代并回退。
when_to_use: 当用户上传的不是标准电子图的 CAD 草图（手绘、白纸拍照、手机截图、扫描件、随手画的零件/板件），希望整理成规范 CAD 图纸（DXF/PDF，带图框标题栏和标注）时使用；也用于对已生成的图纸继续修改：用户用鼠标在预览图上圈出有问题的地方并用文字说明期望结果，需要据此修改并重新出图、或需要回退上一版时使用。
---

# CAD 草图规范化

把手绘/扫描草图变成规范图纸，并支持「圈选 + 文字」的迭代修改。

**核心思路**：`spec.json`（参数化几何，每个实体有稳定 `id`）是唯一事实来源。
DXF / PDF / PNG / SVG 都是它编译出来的产物。所有修改都改 spec，然后重新出图，
所以任何一步都能回退、能重算、能继续迭代。

## 前置条件

沙箱需要 ezdxf（非预装，冷启动必须先装一次）：

```bash
pip install ezdxf pillow opencv-python-headless numpy matplotlib
```

脚本都在本 Skill 的 `scripts/` 下，记作 `$S`（实际路径以
`/mnt/work/.skills/<skill_id>/scripts` 为准）：

| 脚本 | 作用 |
|---|---|
| `$S/sketch.py` | 草图检查 / 网格读点 / 自动矢量化成 spec |
| `$S/build.py` | spec → DXF + PDF + PNG + SVG + `render_meta.json` |
| `$S/patch.py` | 圈选命中实体、应用补丁、回退历史版本 |
| `$S/cadlib.py` | 公共库（被上面三个 import，勿单独调用） |

`examples/flange_plate.json` 是一份可直接 `build.py` 的手写完整 spec，
遇到识别失败时可以照着它手写几何。

## 工作流 A：草图 → 规范图纸

1. **读图**。用户上传的图片用 `read_file` 拿到路径；再 `e2b_read_image` 亲自看一眼，
   确认方向、是否有透视/阴影/多视图、大致比例关系。
2. **定标定**。向用户确认（或按图估）草图**整体实际宽度 mm**，这是唯一的比例基准，
   后面所有尺寸都从它推出来。拿不到就先按 `--width 200` 跑一版并在交付时说明。
3. **自动矢量化**：

   ```bash
   python $S/sketch.py trace --image /path/sketch.png --out work/ --width 200 --title 零件名
   ```

   产出 `work/spec_draft.json` 和 `work/trace_overlay.png`（识别结果叠加在草图上）。
4. **必看 overlay**。`e2b_read_image` 检查 `trace_overlay.png`：漏线、多线、
   圆位置不对，先调参重跑（见下方「trace 调参」），不要跳过这一步。
5. **人工校正 spec**（几乎总要做）。用 Python 读写 `spec_draft.json`：
   删掉多余实体、补中心线/对称关系、把整体平移到第一象限、补尺寸标注和 meta。
   识别只负责"有几何"，"是规范图纸"要靠这一步。
6. **出图**：

   ```bash
   python $S/build.py --spec work/spec.json --out work/out
   ```

   自动选图幅和比例（A4…A0），画图框 + GB 标题栏，输出
   `drawing.dxf / drawing.pdf / preview.png / drawing.svg / render_meta.json`。
   stdout 返回 JSON，`ok:true` 才算成功；`errors` 非空说明 spec 有问题，**先修 spec**。

   **图幅可能被自动升级**：脚本会遍历「图幅 × 比例」的候选组合，只接受几何、标注、
   技术要求、标题栏四者互不重叠的排布，优先级是 `1:1 > 放大 > 缩小`，其次图幅小者优先
   （即优先保住 1:1，放不下才换更大图幅）。所以 `meta.paper` 填 A4 可能出 A3。
   - `paper` 返回**实际使用**的图幅，`paper_requested` 返回 spec 里写的原值；
   - 图幅被改时 `warnings` 里有一条「图幅由 A4 自动升级为 A3…」，**这条必须转述给用户**；
   - 想强制某个图幅就 `--paper A3`，但它不会关闭自动升级（改为在该图幅上尽量选合适比例）。
7. **展示 preview.png 给用户**，并说明：图幅、比例、识别到的关键尺寸、
   哪些地方是推断的（比如草图上没标尺寸时报"按整体宽度等比换算"）。

## 工作流 B：圈选 + 文字 → 动态修改

用户会在预览图上框出问题区域并用文字描述期望结果。

1. **确认基于哪张预览图**。圈选坐标是像素坐标，必须对应**上一次 build 的完整
   `preview.png`**（`--crop` 局部图不能用）。
2. **框 → 实体**：

   ```bash
   python $S/patch.py regions --spec work/spec.json --out work/out \
       --rect x0,y0,x1,y1 --rect ... --write work/regions.json
   ```

   返回每个框命中的实体 id。`--mode`：
   - `auto`（默认）：若某实体完整包住整个框且面积 > 框面积×3，判为背景大外框并剔除
     （防止圈小孔时把整块板选中）；
   - `intersect`：凡相交都算，选的更多；
   - `contain`：框须**完整**包住实体才命中，适合"只改这一个圆"。
   命中为空或多得离谱 → 换个 mode 或直接 `patch.py ids --spec ... --filter C` 看 id 手选。
3. **文字 → 补丁 JSON**。把用户的自然语言翻译成结构化补丁，写
   `work/patch.json`（字段见 `references/spec-schema.md`「补丁格式」）：

   ```json
   {
     "update": [{"id": "C3", "set": {"radius": 6}}],
     "add":    [{"id": "D3", "type": "dim_diameter", "center": [22.2, 61.2],
                 "radius": 6, "angle": 0, "text_at": [44.2, 61.2]}],
     "delete": ["P2"],
     "meta":   {"material": "Q235-A", "revision": "B"}
   }
   ```

   圈选命中的实体可以直接用 `update[].id` 指代，不需要再手写坐标；
   要"整体移动/旋转/缩放选中的东西"用 `transform`。

   **补丁只认这几个顶层字段**：`meta`、`regions`、`targets`、`delete`、
   `delete_targets`、`update`、`transform`、`add`。不要再套一层
   `{"patches":[...]}` 或 `{"ops":[...]}`——`apply` 会直接报错
   「补丁包含未知字段」，而不是静默不改（这是刻意设计，别绕过它外面再包一层）。
4. **应用并重出图**：

   ```bash
   python $S/patch.py apply --spec work/spec.json --out work/out \
       --patch work/patch.json --regions work/regions.json
   python $S/build.py --spec work/spec.json --out work/out
   ```

   `apply` 会把旧版本存到 `work/out/history/vNNN.json`。
5. **复述变更**：告诉用户改了哪几个实体、改成什么、图上哪里变了；
   再给新 `preview.png`。用户不满意就重复 1–5。
6. **回退**：`python $S/patch.py undo --spec work/spec.json --out work/out`。

## 坐标约定（圈选必读）

- spec 里的坐标是**模型坐标（mm）**，原点在零件上；图纸空间里还叠了一个
  **图框平移量**。`render_meta.json` 的 `offset` 就是这个平移量。
- 实体包围盒（`entity_bboxes` / `patch.py ids` 输出）是 spec 坐标；
  换算到预览图像素时**必须先加 offset**，再套 `model_to_pixel` 公式：

  ```python
  px = (x_bbox + offset[0] - bbox_model[0]) / (bbox_model[2]-bbox_model[0]) * W
  py = (bbox_model[3] - (y_bbox + offset[1])) / (bbox_model[3]-bbox_model[1]) * H
  ```

- `patch.py regions --rect` 收的是**像素框**，脚本内部自己反解，不用手算。
- 用户圈的框常常偏松/偏紧，命中多个实体时按文字意图取舍，别机械全改。

## trace 调参

| 现象 | 调整 |
|---|---|
| 线条断开、漏检 | `--line-gap 20`（默认 12）调大 |
| 杂线/假线多 | `--line-thresh` 调大；`--min-cover` 调大（默认 0.86） |
| 小圆漏检 | `--hough-p2` 调小（默认 34）；`--no-circle` 反向使用可先排除圆 |
| 圆被识别成一堆短线 | 确认圆是闭合的；`--circ-tol` 放宽 |
| 中心线丢了 | 不要把圆遮掉再检线；中心线穿圆心属正常，`near_circle` 已按长度过滤 |
| 方框被拆成四条线 | 保持 `--rect-deg 12`（四边形吸附为矩形的角度容差） |
| 一片噪声多边形 | `--poly-area` 调大；或 `--no-polygon` |
| 尺寸全错 | 忘传 `--width`，或草图上有多视图；只用主视图，`--keep-px` 可先看像素结果 |

草图实在无法识别（透视严重、线条糊在一起）时：用
`python $S/sketch.py grid --image ... --out work/` 生成网格图，
看图读关键点坐标，直接手写 spec。手写往往比硬调参快。

## 耗时基准与省时做法

别把时间花在「等」上，也别为了快牺牲识别结果。1700×1280（约 2MP）手绘图的实测参考：

| 步骤 | 耗时 | 说明 |
|---|---|---|
| `sketch.py inspect` | ~0.2s | 只是预检，随时可跑 |
| `sketch.py trace` | ~12s | 主要花在圆检测的迭代 Hough 上 |
| `build.py`（spec → DXF/PDF/PNG/SVG） | ~2s | 含 5 图幅 × 21 比例的版面择优 |

省时要点：

- **只 trace 一次**。trace 结果落盘成 `spec_draft.json` 后，后续所有调整都改 spec
  再 `build.py`（2s），不要为了看效果重跑 trace。
- **不要为了快改 `sketch.py` 里的 `_HOUGH_RADIUS_BUDGET` 或 `param2` 的三档因子**。
  实测：budget 从 80 降到 60/48/36，或去掉 0.60 这一档，都会改变识别结果
  （漏掉真圆或新增假圆）。这几个参数已经是「速度不牺牲精度」的下限。
- 圆检测慢是算法本身决定的（同心圆要迭代遮罩重检）。**草图里如果没有圆
  （纯户型、方板），识别会快很多**；反之圆越多越慢，属预期，不要当成卡死。
- 长时间命令（trace + build 串联、批量出图）用后台跑再看日志，避免前台超时被误判为卡住。

## 输出与校验

- 每张图必产出：`drawing.dxf`（给 CAD 软件）、`drawing.pdf`（打印/评审）、
  `preview.png`（给用户看）、`drawing.svg`、`render_meta.json`（坐标换算用）。
- 校验信号：`build.py` 的 stdout JSON 里 `ok`、`errors`、`warnings`。
  `warnings` 常见「无尺寸标注」——补 `dim_*` 实体即可消掉。
- `--strict` 让 warning 也算失败，交付前可用一次。它同时覆盖 spec 校验警告
  和编译阶段的警告（如自动升级图幅），两者都会出现在 `warnings` 里。
- 文字字体默认 `simsun.ttc`（`meta.text_font` 可改）；沙箱渲染时会自动换成可用字体，
  DXF 里保留原名，在中文 Windows 的 CAD 上正常显示。
- 预览渲染的字体优选 `.ttc` 静态字体集合（simsun/simhei/msyh/NotoSansCJK），
  **不要改成 NotoSansSC-*.ttf 这类可变字体**：ezdxf 用轮廓填充渲染可变字体时，
  会把「理」「圆」等字内部的小孔填成实黑块（预览里像个黑方块），DXF 本身没问题但
  用户看到的预览是错的。

## 停止条件

- 图片读不出来 / 用户没说清比例，且无法合理默认 → 问一句，别硬猜一个不可能的尺寸。
- 连续两轮圈选修改用户仍不满意 → 停下来请用户直接描述关键尺寸（长宽、孔径、孔位），
  按数值重建 spec，比继续调补丁可靠。
- `build.py` 反复报同一实体错误 → 打印 spec 片段和错误原文给用户看，不要blind 重跑。

## 参考文件

- `references/spec-schema.md`：spec 全部实体字段、补丁字段、meta 字段。
- `examples/flange_plate.json`：完整可用的手写 spec 示例。
