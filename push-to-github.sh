#!/usr/bin/env bash
# 把本仓库发布到 GitHub（建仓库 + 首次推送）
#
# 用法：
#   1) 在 https://github.com/settings/tokens 生成 Token（Classic，勾选 repo 权限）
#   2) 运行：
#        GITHUB_USER=你的用户名 GITHUB_TOKEN=ghp_xxx ./push-to-github.sh
#   3) 可选环境变量：
#        REPO_NAME=仓库名         默认 cad-sketch-standardizer
#        REPO_PRIVATE=true        默认 false（公开仓库）
#        REPO_DESC="描述"          默认用脚本内置描述
#
# 幂等：仓库已存在时不再创建，直接推送。

set -euo pipefail

: "${GITHUB_USER:?请设置 GITHUB_USER（你的 GitHub 用户名）}"
: "${GITHUB_TOKEN:?请设置 GITHUB_TOKEN（具有 repo 权限的 PAT）}"

REPO_NAME="${REPO_NAME:-cad-sketch-standardizer}"
REPO_PRIVATE="${REPO_PRIVATE:-false}"
REPO_DESC="${REPO_DESC:-把非标准 CAD 草图（手绘/拍照/扫描）识别成参数化几何，生成带图框、标题栏、图层与尺寸标注的规范 DXF/PDF，并支持圈选+文字描述的迭代修改。}"

API="https://api.github.com"
AUTH=(-H "Authorization: Bearer ${GITHUB_TOKEN}" -H "Accept: application/vnd.github+json" -H "X-GitHub-Api-Version: 2022-11-28")

say() { printf '\033[1;36m==> %s\033[0m\n' "$*"; }
die() { printf '\033[1;31m!! %s\033[0m\n' "$*" >&2; exit 1; }

command -v git >/dev/null || die "未找到 git"
command -v curl >/dev/null || die "未找到 curl"

cd "$(dirname "$0")"

# 0) 校验 Token 与用户
say "校验 Token（用户：${GITHUB_USER}）"
ME_JSON="$(curl -sS -w '\n%{http_code}' "${AUTH[@]}" "${API}/user")" || die "无法连接 api.github.com"
ME_CODE="$(printf '%s' "$ME_JSON" | tail -n1)"
ME_BODY="$(printf '%s' "$ME_JSON" | sed '$d')"
[ "$ME_CODE" = "200" ] || die "Token 无效或权限不足（HTTP ${ME_CODE}）：${ME_BODY}"

# 1) 确保本地有提交
if ! git rev-parse --git-dir >/dev/null 2>&1; then
  say "初始化本地仓库"
  git init -b main >/dev/null
fi
if [ -z "$(git log --oneline -1 2>/dev/null || true)" ]; then
  say "创建首个提交"
  git add -A
  git -c user.name="${GITHUB_USER}" -c user.email="${GITHUB_USER}@users.noreply.github.com" \
      commit -m "feat: CAD 草图规范化 Skill v3" >/dev/null
fi
BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo main)"
[ "$BRANCH" = "HEAD" ] && BRANCH=main

# 2) 建仓库（已存在则跳过）
say "检查远端仓库 ${GITHUB_USER}/${REPO_NAME}"
CHECK_CODE="$(curl -sS -o /dev/null -w '%{http_code}' "${AUTH[@]}" "${API}/repos/${GITHUB_USER}/${REPO_NAME}")"
if [ "$CHECK_CODE" = "200" ]; then
  say "仓库已存在，跳过创建"
elif [ "$CHECK_CODE" = "404" ]; then
  say "创建仓库（private=${REPO_PRIVATE}）"
  CREATE_BODY="$(printf '{"name":"%s","description":"%s","private":%s,"has_issues":true,"has_wiki":false,"auto_init":false}' \
      "$REPO_NAME" "$REPO_DESC" "$REPO_PRIVATE")"
  C_JSON="$(curl -sS -w '\n%{http_code}' -X POST "${AUTH[@]}" \
      -H "Content-Type: application/json" -d "$CREATE_BODY" "${API}/user/repos")"
  C_CODE="$(printf '%s' "$C_JSON" | tail -n1)"
  C_BODY="$(printf '%s' "$C_JSON" | sed '$d')"
  [ "$C_CODE" = "201" ] || die "创建仓库失败（HTTP ${C_CODE}）：${C_BODY}"
  say "仓库已创建"
else
  die "检查仓库失败（HTTP ${CHECK_CODE}）。若 Token 属于其他账号，请把 GITHUB_USER 改成 Token 所属用户名。"
fi

# 3) 配置 remote 并推送（Token 只出现在本次推送 URL，不写入 .git/config）
say "推送 ${BRANCH} -> origin"
git remote remove origin >/dev/null 2>&1 || true
git remote add origin "https://github.com/${GITHUB_USER}/${REPO_NAME}.git"
git -c credential.helper= \
    push "https://${GITHUB_USER}:${GITHUB_TOKEN}@github.com/${GITHUB_USER}/${REPO_NAME}.git" \
    "refs/heads/${BRANCH}:refs/heads/${BRANCH}" --force-with-lease 2>/dev/null \
  || git -c credential.helper= \
    push "https://${GITHUB_USER}:${GITHUB_TOKEN}@github.com/${GITHUB_USER}/${REPO_NAME}.git" \
    "${BRANCH}:${BRANCH}"

URL="https://github.com/${GITHUB_USER}/${REPO_NAME}"
say "完成：${URL}"
printf '\n提示：设置一次上游，后续可直接 git push\n  git branch --set-upstream-to=origin/%s %s\n' "$BRANCH" "$BRANCH"
