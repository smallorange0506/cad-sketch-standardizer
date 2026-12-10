# CAD 草图规范化 Skill

把**手绘 / 拍照 / 扫描**的 CAD 草图（不是标准电子图）自动识别成参数化几何，
生成规范图纸：`DXF` + `PDF` + `PNG` + `SVG`，带图框、标题栏、图层、尺寸标注、比例、图幅。

出图后不满意，可以用鼠标在预览图上**圈出问题区域**，再用**文字描述**想要的结果，
据此改动并重新出图 —— 可反复迭代，也可回退上一版。

> 这是一个 AI Agent Skill（Claude Skill 风格：`SKILL.md` + `scripts/` + `references/` + `examples/`）。
> 核心脚本是纯 Python，也可以脱离 Agent 直接当命令行工具用。

## 工作方式

整个流程围绕一个唯一的**事实来源**：`spec.json`（参数化几何，每个实体有稳定 `id`）。

```
草图图片 ──sketch.py trace──> spec.json ──build.py──> DXF / PDF / PNG / SVG
                                 ↑
                      patch.py（圈选 + 打补丁）
                                 ↓
                             history/ 可回退
```

DXF / PDF / PNG / SVG 全都是从 `spec.json` 编译出来的产物。所有修改都改 spec 再重新出图，
所以任何一步都能回退、能重算、能继续迭代 —— 不会出现「手工拖图改坏了对不上」的问题。

## 安装

需要 Python 3.9+：

```bash
pip install ezdxf pillow opencv-python-headless numpy
```

（渲染已改为 PyMuPDF 一次绘制派生出 PDF/PNG/SVG，`pymupdf` 缺失时会自动回退到 matplotlib 通道。）

## 快速开始

### 1. 从草图出图

```bash
S=./scripts

# 预检图片（约 0.2 秒）：看墨迹量、对比度，判断是否适合自动矢量化
python $S/sketch.py inspect --image sketch.jpg

# 识别成 spec 初稿 + 叠加预览图（约 12 秒，2MP 图）
python $S/sketch.py trace --image sketch.jpg --out work --width 8000

# 看 work/trace_overlay.png 核对识别结果，必要时手改 work/spec_draft.json
# 编译成规范图纸（约 2 秒）
python $S/build.py --spec work/spec_draft.json --out work/out --strict
```

产物在 `work/out/`：`drawing.dxf`、`drawing.pdf`、`preview.png`、`drawing.svg`、`render_meta.json`。

- `--width` 是草图上标注的实际总长（mm）。不给就会按像素画，比例没有意义。
- `--strict` 把 warning 也算失败，交付前建议跑一次。

### 2. 圈选 + 文字 动态修改

```bash
# 在 preview.png 上圈一个像素框（x0,y0,x1,y1），拿到命中的实体 id
python $S/patch.py regions --spec work/spec.json --out work/out \
    --rect 1200,500,1500,800 --write work/regions.json

# 按文字说明改成补丁：改文字、改尺寸、增删实体、移动旋转都支持
python $S/patch.py apply --spec work/spec.json --out work/out \
    --patch work/patch.json --regions work/regions.json

# 重新出图
python $S/build.py --spec work/spec.json --out work/out --strict

# 不满意就回退上一版
python $S/patch.py undo --spec work/spec.json --out work/out
```

补丁格式见 [`references/spec-schema.md`](references/spec-schema.md) 的「补丁格式」一节。
顶层字段只认 `meta` / `regions` / `targets` / `delete` / `delete_targets` /
`update` / `transform` / `add`，不要再套一层 `{"patches":[...]}`。

### 3. 自检

```bash
python scripts/build.py --spec examples/flange_plate.json --out /tmp/t --strict
```

期望输出：`"ok": true`、`"scale": "1:1"`、`"paper": "A3"`、`"warnings": []`。

## 性能

1720×1280 手绘户型图实测：

| 步骤 | 耗时 |
|---|---|
| `sketch.py inspect` | ~0.2 s |
| `sketch.py trace` | ~12.6 s |
| `build.py`（含 5 图幅 × 21 比例的版面择优） | ~1.9 s |

圆检测是耗时主体（约 10.8 s）。`scripts/sketch.py` 里的 `_HOUGH_RADIUS_BUDGET`
与三档 `param2` 因子**不要为了快调小** —— 实测会漏掉真圆或新增假圆，用精度换速度不划算。
草图里圆越少识别越快，属正常现象。

## 目录结构

```
.
├── SKILL.md                       # Agent 读取的技能说明
├── references/spec-schema.md      # spec 全部字段、补丁格式、meta 字段
├── examples/flange_plate.json     # 可直接运行的手写 spec 示例
├── scripts/
│   ├── sketch.py                  # 草图识别：inspect / trace / grid
│   ├── cadlib.py                  # 核心：校验、版面择优、编译 DXF、渲染
│   ├── build.py                   # spec → DXF/PDF/PNG/SVG
│   └── patch.py                   # 圈选命中 / 打补丁 / 回退
└── _publish/
    └── cad-sketch-standardizer.tar.gz   # 用于发布到 Agent 平台的打包件
```

## 能力与限制

**能做**

- 手绘/扫描/照片草图 → 参数化 spec，自动吸附轴对齐、闭合成矩形、过滤毛刺
- 自动择优比例与图幅（5 种图幅 × 21 种比例），图幅被自动升级时会给出警告
- DXF 图层齐全：`OUTLINE` / `THIN` / `HIDDEN` / `SYMBOL` / `FRAME` / `TITLE` /
  `CENTER` / `PHANTOM` / `DIM` / `TEXT`
- 中文文字（默认 `simsun.ttc`，沙箱渲染时自动换可用字体，DXF 内保留原名）
- 圈选 → 打补丁 → 重出图 → 回退，全链路可反复

**限制**

- 草图里的小圆（半径 20~30 px 量级）可能漏检
- 透视严重、线条粘连的草图识别差；此时用 `sketch.py grid` 出网格图，
  看图读关键点后直接手写 spec，往往比调参快
- 标题栏是机械图风格，建筑图也复用这套
- 1:50 下 3.5 mm 标注字相对模型偏大，因此标注默认全部移到图形外

## 示例

`examples/flange_plate.json` 是一份完整可用的手写 spec（法兰板，1:1，A3），
既是用法演示，也是回归测试基准。

## 发布到 GitHub

仓库里带了一个一键发布脚本（建远端仓库 + 首次推送，幂等）：

```bash
GITHUB_USER=你的用户名 GITHUB_TOKEN=ghp_xxx ./push-to-github.sh
```

可选：`REPO_NAME`（仓库名）、`REPO_PRIVATE=true`（默认公开）、`REPO_DESC`。
Token 在 https://github.com/settings/tokens 生成，Classic 勾 `repo` 权限即可。
Token 只用于本次推送的 URL，不会写进 `.git/config`，也不会进仓库。

## License

MIT
