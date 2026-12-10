# 发布到 GitHub

本目录已是一个**可直接推送的 git 仓库**（分支 `main`，2 个提交，13 个受版本控制文件，
冒烟测试 `build --strict` 通过）。

远端仓库尚未创建 —— 创建与推送需要一个有 `repo` 权限的 GitHub 凭据。

## 方式 A：自动化脚本（推荐）

```bash
# 1. 生成 Token：https://github.com/settings/tokens  →  Generate new token (classic)  →  勾选 repo
# 2. 在仓库目录执行：
GITHUB_USER=你的GitHub用户名 GITHUB_TOKEN=ghp_xxxxxxxx ./push-to-github.sh
```

脚本会：校验 Token → 检查/创建远端仓库 → 配置 origin → 推送 `main` → 打印仓库地址。
幂等，可重复执行。可选 `REPO_NAME` / `REPO_PRIVATE=true` / `REPO_DESC`。

## 方式 B：手动（3 条命令）

```bash
# 先在网页端建空仓库（不要勾选 README/.gitignore/License）
git remote add origin https://github.com/<用户名>/cad-sketch-standardizer.git
git push -u origin main
```

## 方式 C：从 bundle 恢复后再推

`cad-sketch-standardizer.bundle` 是完整历史打包（已 `git bundle verify` 通过，含 2 个提交）：

```bash
git clone cad-sketch-standardizer.bundle cad-sketch-standardizer
cd cad-sketch-standardizer
git remote set-url origin https://github.com/<用户名>/cad-sketch-standardizer.git
git push -u origin main
```

## 仓库内容

```
README.md                     项目说明、安装、快速开始、性能、能力与限制
SKILL.md                      Agent 读取的技能说明（含耗时基准与省时做法）
LICENSE                       MIT
requirements.txt              ezdxf / pillow / opencv-python-headless / numpy / pymupdf
.gitignore                    __pycache__、work/、out/ 等
push-to-github.sh             一键发布脚本
scripts/sketch.py             inspect / trace / grid（草图识别）
scripts/cadlib.py             校验 / 版面择优 / 编译 DXF / 渲染
scripts/build.py              spec → DXF + PDF + PNG + SVG
scripts/patch.py              圈选命中 / 打补丁 / 回退
references/spec-schema.md     spec 与补丁的完整字段说明
examples/flange_plate.json    可直接运行的示例 spec（也是回归基准）
_publish/cad-sketch-standardizer.tar.gz   Agent 平台发布包
```

## 发布前自检

```bash
python3 scripts/build.py --spec examples/flange_plate.json --out /tmp/t --strict
```

期望：`"ok": true`、`"scale": "1:1"`、`"paper": "A3"`、`"warnings": []`。

## 说明

- Token 只出现在单次推送的 URL 里，不写入 `.git/config`，也不会进入仓库。
- 仓库里没有凭据、缓存或本机路径；`.gitignore` 已排除 `__pycache__` 与运行产物。
- `_publish/*.tar.gz` 是为了让平台一键安装而保留的二进制；若不想把二进制放进仓库，
  可以先 `git rm --cached -r _publish` 再提交，改由 Release 附件分发。
