# spec.json 字段参考

`spec.json` 是图纸的唯一事实来源。所有长度单位 **mm**，角度 **度**，
坐标是零件自身坐标（第一象限，可含负值但 `build.py` 会自动整体平移进图框）。

顶层：

```json
{
  "meta": { ... },
  "entities": [ ... ]
}
```

## meta（图框 / 标题栏 / 样式）

| 键 | 说明 | 默认 |
|---|---|---|
| `title` | 零件名称 | 未命名零件 |
| `drawing_no` | 图号 | 空 |
| `material` | 材料 | 空 |
| `units` | 单位 | `mm` |
| `paper` | 图幅 `A4 A3 A2 A1 A0`，加 `P` 为竖放 | `A3` |
| `orientation` | `landscape` / `portrait` | `landscape` |
| `scale` | `auto` 或 `1:2`、`2:1` | `auto` |
| `designer` `checker` `approver` | 签字栏 | 空 |
| `company` | 单位名称 | 空 |
| `date` | 日期 | 空 |
| `revision` | 版本号 | `A` |
| `sheet_of` | 张次，如 `1/2` | 空 |
| `text_font` | 文字样式字体 | `simsun.ttc` |
| `notes` | 技术要求，字符串数组，逐条写在图纸左下 | `[]` |
| `tolerance_note` | 统一公差说明 | 空 |

`scale: auto` 时按零件外接尺寸和可用绘图区自动匹配 `PREFERRED_SCALES`
（优先 1:1，其次 1:2、1:2.5、1:5…或 2:1、2.5:1、5:1），只会选能装下的最大比例。

## entities

每个实体必须有 `id`（字符串，全图唯一，用于圈选/补丁定位）和 `type`。
可选 `layer`，不写按类型取默认（几何→`OUTLINE`，标注→`DIM`，文字→`TEXT`，
中心线→`CENTER`）。可用图层：`OUTLINE THIN HIDDEN CENTER PHANTOM DIM TEXT
SYMBOL FRAME TITLE CONSTR`。

### 几何

```json
{"id":"L1","type":"line","start":[0,0],"end":[100,0],"layer":"OUTLINE"}
```

```json
{"id":"P1","type":"polyline","points":[[0,0],[80,0],[80,50]],
 "closed":false,"bulges":[0,0.4142,0],"fillet":[{"at":1,"radius":6}]}
```

- `bulges`：每段圆弧凸度（tan(θ/4)），段数 = 点数（闭合）或 点数-1。
- `fillet`：顶点倒圆角，支持三种写法——数字 `8`（所有角同半径，最常用）、
  单个 `{"at":1,"radius":6}`、数组 `[{"at":0,"radius":6},...]`。
  注意 `at` 指的是**原始 points 的索引**，倒角从后往前应用，所以多个角可同时给。

```json
{"id":"R1","type":"rect","corner1":[0,0],"corner2":[160,100],"fillet":10}
```

- rect **只认** `corner1`/`corner2`（对角两点），不是 center/width/height。
  `fillet` 用法同 polyline（数字最省事）。

```json
{"id":"C1","type":"circle","center":[80,50],"radius":12}
{"id":"A1","type":"arc","center":[0,0],"radius":20,"start_angle":0,"end_angle":90}
{"id":"PT1","type":"point","point":[10,10]}
```

```json
{"id":"H1","type":"holes_array","center":[80,50],"count":6,
 "pitch_radius":19.5,"start_angle":90,"radius":4}
```

`holes_array` 展开成 `count` 个小圆（id 变成 `H1#1`…`H1#6`），适合螺栓孔分布。

### 文字 / 中心线

```json
{"id":"T1","type":"text","insert":[0,-8],"text":"技术要求","height":5,
 "align":"left","rotation":0}
```

`align`：`left` / `center` / `right`。

```json
{"id":"CL1","type":"centerline","start":[0,50],"end":[160,50],"extend":4}
```

`extend` 是两端各延伸量（mm），用来让中心线超出轮廓，符合制图习惯。

### 尺寸标注

```json
{"id":"D1","type":"dim_linear","p1":[0,0],"p2":[160,0],"offset":-14,"text":"160"}
```

- `dim_linear`：`base` 可省略，只给 `p1`/`p2` + `offset`（垂直偏移净距，
  正负决定标注在线段哪一侧）。
- `angle` **一般不用写**：省略时按 `p1`→`p2` 的走向自动判定测量方向
  （竖向两点 → `90°`，否则 → `0°`）。手写 `angle` 只在你确实要斜向测量时用。
  标竖向尺寸时务必靠这个自动判定，硬留空交给 ezdxf 推断会得到斜角，
  渲染出来只剩一个小箭头。
- `text` / `text_override`：覆盖测量值文本；省略则自动测量。
- `decimals`：小数位；`tolerance: [上偏差, 下偏差]` 带上公差。

```json
{"id":"D2","type":"dim_aligned","p1":[0,0],"p2":[80,60],"offset":-12}
```

`dim_aligned` 沿两点连线方向标注，同样支持省略 `base`。

```json
{"id":"D3","type":"dim_diameter","center":[22.2,61.2],"radius":6,
 "angle":0,"text_at":[44.2,61.2]}
{"id":"D4","type":"dim_radius","center":[80,50],"radius":40,"angle":45}
```

- `angle`：引出线方向（度），`0` 通常指向右侧。
- `text_at`：**强烈建议**给——文字中心位置，用来把文字甩到图形外面，
  避免压线。不给会按 `angle` 方向贴着圆弧放，容易压住邻近图元。

```json
{"id":"D5","type":"dim_angular","p1":[0,0],"p2":[30,0],"p3":[0,30]}
```

`dim_angular` 以 `p1` 为顶点，标 `p2`、`p3` 两条边夹角；`base` 可给标注弧位置。

## 补丁格式（`patch.py apply --patch`）

```json
{
  "meta": {"revision": "B", "material": "45钢"},
  "regions": [{"id":"框1","bbox":[x0,y0,x1,y1],"mode":"auto"}],
  "targets": ["C3"],
  "update":  [{"id":"C3","set":{"radius":6}}],
  "delete":  ["P2"],
  "delete_targets": false,
  "transform": [{"targets":["C1","C2"],"dx":5,"dy":0,"rotate":0,"about":[0,0],"scale":1.0}],
  "add": [{"id":"D6","type":"dim_linear","p1":[0,0],"p2":[160,0],"offset":-14}]
}
```

| 键 | 说明 |
|---|---|
| `meta` | 逐键覆盖 meta |
| `regions[].bbox` | **模型坐标**框（`patch.py regions` 输出的就是这个） |
| `regions[].mode` | `auto`（默认，剔除包住整个框的大外框）/ `intersect` / `contain` |
| `targets` | 直接点名实体 id，与 regions 命中的合并去重 |
| `update[].set` | 逐字段覆盖该实体属性（`fillet:8`、`radius:6`、`points:[...]`） |
| `delete` / `delete_targets` | 删指定 id / 删所有圈选命中 |
| `transform` | 对选中实体做平移+绕点旋转+整体缩放；`region` 也可替代 `targets` |

**补丁只认上表这些顶层键**。写成 `{"patches":[...]}` / `{"ops":[...]}` 之类的外层
包装会被 `apply` 直接拒绝（报「补丁包含未知字段」），而不是静默不改。
| `add` | 追加新实体；id 冲突会自动改名 |

执行顺序：meta → 区域选实体 → 删除 → 修改 → 变换 → 新增。
改动前的 spec 存到 `<out>/history/vNNN.json`，`patch.py undo` 回退上一版。

## 成品图纸坐标

`render_meta.json`：

| 字段 | 说明 |
|---|---|
| `pixel_size` | 预览图像素宽高 |
| `bbox_model` | 渲染视图的模型坐标范围 `[xmin,ymin,xmax,ymax]`（含图框） |
| `offset` | 零件坐标 → DXF 坐标的平移量 |
| `dpi` | 预览图 dpi |
| `entities` | 本次 build 的实体 id / kind / layer / **DXF 坐标包围盒** |

像素 ↔ 模型：

```
px = (x + offset[0] - bbox_model[0]) / (bbox_model[2] - bbox_model[0]) * W
py = (bbox_model[3] - (y + offset[1])) / (bbox_model[3] - bbox_model[1]) * H
```

反向同理。**注意 offset 必须加**，否则整体偏移一个图框留白距离。
