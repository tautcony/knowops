#!/usr/bin/env bash
#
# release.sh - 一键发版
#
#   bump 版本号 -> 本地校验(ruff/pytest/前端 build/当前架构离线打包与测试) -> 提交并打 tag -> 推送
#   -> 等待本次 tag 推送触发的 GitHub Actions -> 校验/补建 GitHub Release
#   失败时可摘掉远端/本地 tag 与 release，修复后 --retag 重新发布同一版本。
#
# 用法:
#   scripts/release.sh patch                  # 0.0.4 -> 0.0.5
#   scripts/release.sh minor                  # 0.0.4 -> 0.1.0
#   scripts/release.sh 1.0.0                  # 指定版本
#   scripts/release.sh --retag                # 不 bump、不提交，用当前版本号重打 tag
#   scripts/release.sh --resume-release       # 复用已有 tag 与成功流水线，继续 Release
#   scripts/release.sh --drop-tag             # 只摘掉当前版本的 tag / release
#
# 选项:
#   --retag             跳过 bump/提交，直接给 HEAD 打上工作区版本号并推送（仍会跑本地校验）
#   --resume-release    用当前版本的已有 tag 与成功流水线继续发布，不重新构建或推送
#   --drop-tag          只清理当前版本的远端 tag、本地 tag 与 GitHub Release，然后退出
#   --skip-checks       跳过 ruff/pytest/前端 build/离线包验证（仅 --retag 时可用，急用）
#   --skip-bundle       跳过本地当前架构离线单文件包构建与 test_offline_bundle.py
#   -y, --yes           跳过交互确认（流水线失败时默认保留 tag，需 --auto-drop-tag 才自动摘）
#   --auto-drop-tag     流水线失败时自动摘 tag（不再询问）
#   --no-web            跳过前端 build（默认仅当 web/node_modules 存在时才跑）
#   --no-wait           推完 tag 即退出，不等流水线
#   --no-release        不校验/补建 GitHub Release
#   --timeout <分钟>    等待流水线超时，默认 45
#   --dry-run           只做 preflight 与版本计算，不写文件、不提交、不推送
#   -h, --help          显示帮助
#
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

WEB_DIR="web"
WORKFLOW="ci.yml"
TIMEOUT_MIN=45
ASSUME_YES=0
SKIP_WEB=0
NO_WAIT=0
NO_RELEASE=0
AUTO_DROP_TAG=0
DRY_RUN=0
RETAG=0
RESUME_RELEASE=0
DROP_TAG_ONLY=0
SKIP_CHECKS=0
SKIP_BUNDLE=0
BUNDLE_STAGE=""
RELEASE_STAGE=""
BUMP=""

cleanup_bundle_stage() {
  if [[ -n "${BUNDLE_STAGE:-}" && -d "$BUNDLE_STAGE" ]]; then
    rm -rf "$BUNDLE_STAGE"
  fi
}
cleanup_release_stage() {
  if [[ -n "${RELEASE_STAGE:-}" && -d "$RELEASE_STAGE" ]]; then
    rm -rf "$RELEASE_STAGE"
  fi
}
trap 'cleanup_bundle_stage; cleanup_release_stage' EXIT

if [[ -t 1 ]]; then
  C_RED=$'\033[31m'; C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'
  C_CYAN=$'\033[36m'; C_DIM=$'\033[2m'; C_OFF=$'\033[0m'
else
  C_RED=""; C_GREEN=""; C_YELLOW=""; C_CYAN=""; C_DIM=""; C_OFF=""
fi

info() { printf '%s==>%s %s\n' "$C_CYAN" "$C_OFF" "$*"; }
ok()   { printf '%s  ok%s %s\n' "$C_GREEN" "$C_OFF" "$*"; }
warn() { printf '%swarn%s %s\n' "$C_YELLOW" "$C_OFF" "$*" >&2; }
die()  { printf '%s err%s %s\n' "$C_RED" "$C_OFF" "$*" >&2; exit 1; }

usage() {
  awk 'NR == 1 { next } /^#!/ { exit } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "${BASH_SOURCE[0]}"
}

confirm() {
  [[ $ASSUME_YES -eq 1 ]] && return 0
  [[ -t 0 ]] || return 1
  local answer
  printf '%s?%s %s [y/N] ' "$C_YELLOW" "$C_OFF" "$1" >&2
  read -r answer
  [[ "$answer" =~ ^[Yy]([Ee][Ss])?$ ]]
}

# ---------------------------------------------------------------- args

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --retag) RETAG=1 ;;
    --resume-release) RESUME_RELEASE=1 ;;
    --drop-tag) DROP_TAG_ONLY=1 ;;
    --skip-checks) SKIP_CHECKS=1 ;;
    --skip-bundle) SKIP_BUNDLE=1 ;;
    -y|--yes) ASSUME_YES=1 ;;
    --auto-drop-tag) AUTO_DROP_TAG=1 ;;
    --no-web) SKIP_WEB=1 ;;
    --no-wait) NO_WAIT=1 ;;
    --no-release) NO_RELEASE=1 ;;
    --dry-run) DRY_RUN=1 ;;
    --timeout)
      [[ $# -ge 2 ]] || die "--timeout 需要参数"
      TIMEOUT_MIN="$2"; shift ;;
    patch|minor|major) BUMP="$1" ;;
    v[0-9]*|[0-9]*) BUMP="${1#v}" ;;
    *) die "未知参数: $1（--help 查看用法）" ;;
  esac
  shift
done

[[ $TIMEOUT_MIN =~ ^[0-9]+$ ]] || die "--timeout 必须是整数分钟"
if [[ $RESUME_RELEASE -eq 1 ]]; then
  [[ $RETAG -eq 0 && $DROP_TAG_ONLY -eq 0 && -z "$BUMP" && $NO_WAIT -eq 0 && $NO_RELEASE -eq 0 && $AUTO_DROP_TAG -eq 0 ]] \
    || die "--resume-release 不能与版本参数、--retag、--drop-tag、--no-wait、--no-release 或 --auto-drop-tag 同时使用"
fi

# ---------------------------------------------------------------- version helpers

current_version() {
  local v
  v="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' kb_cli/__init__.py | head -n1)"
  [[ -n "$v" ]] || die "无法从 kb_cli/__init__.py 读取 __version__"
  printf '%s' "$v"
}

is_semver() { [[ "$1" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; }

bump_version() {
  local cur="$1" kind="$2" major minor patch
  IFS=. read -r major minor patch <<<"$cur"
  case "$kind" in
    major) major=$((major + 1)); minor=0; patch=0 ;;
    minor) minor=$((minor + 1)); patch=0 ;;
    patch) patch=$((patch + 1)) ;;
    *) die "未知的版本类型: $kind" ;;
  esac
  printf '%s.%s.%s' "$major" "$minor" "$patch"
}

write_version() {
  python3 - "$1" <<'PY'
import re
import sys

new = sys.argv[1]
targets = [
    ("kb_cli/__init__.py", r'(?m)^__version__ = "[^"]+"$', f'__version__ = "{new}"'),
    ("pyproject.toml", r'(?m)^version = "[^"]+"$', f'version = "{new}"'),
]
for path, pattern, repl in targets:
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    updated, count = re.subn(pattern, repl, text, count=1)
    if count != 1:
        sys.exit(f"{path}: 未找到可替换的版本号行")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(updated)
PY
}

# ---------------------------------------------------------------- git / gh helpers

tag_exists_local()  { git rev-parse -q --verify "refs/tags/$1" >/dev/null 2>&1; }
tag_exists_remote() { [[ -n "$(git ls-remote --tags --refs origin "refs/tags/$1")" ]]; }

drop_tag() {
  local tag="$1" removed_release=0
  if gh release view "$tag" >/dev/null 2>&1; then
    info "删除 GitHub Release $tag"
    if gh release delete "$tag" --yes --cleanup-tag >/dev/null 2>&1; then
      removed_release=1
    else
      gh release delete "$tag" --yes >/dev/null
      warn "Release 已删除，但其关联 tag 需单独处理"
    fi
  fi
  if tag_exists_remote "$tag"; then
    git push --quiet origin --delete "refs/tags/$tag" >/dev/null
    ok "已删除远端 tag $tag"
  elif [[ $removed_release -eq 1 ]]; then
    ok "远端 tag 已随 Release 一并删除"
  else
    warn "远端没有 tag $tag"
  fi
  if tag_exists_local "$tag"; then
    git tag -d "$tag" >/dev/null
    ok "已删除本地 tag $tag"
  fi
}

preflight() {
  local light="${1:-0}"
  command -v git >/dev/null || die "缺少 git"
  command -v gh  >/dev/null || die "缺少 GitHub CLI (gh)"
  [[ "$light" == "1" ]] || command -v uv >/dev/null || die "缺少 uv"
  gh auth status >/dev/null 2>&1 || die "gh 未登录，先执行 gh auth login"

  git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "$REPO_ROOT 不是 git 仓库"

  info "同步远端引用"
  git fetch --prune --tags --quiet origin

  BRANCH="$(git rev-parse --abbrev-ref HEAD)"
  [[ "$BRANCH" != "HEAD" ]] || die "处于 detached HEAD，无法发版"

  REMOTE_SLUG="$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null || true)"
  [[ -n "$REMOTE_SLUG" ]] || die "无法解析 GitHub 仓库（gh repo view 失败）"

  if [[ "$light" == "1" ]]; then
    return 0
  fi

  if [[ $SKIP_CHECKS -eq 0 && $SKIP_BUNDLE -eq 0 ]]; then
    command -v npm >/dev/null || die "缺少 npm（本地构建 wheel 与离线单文件包需要 Node.js/npm）"
  fi

  if [[ "$BRANCH" != "master" && "$BRANCH" != "main" ]]; then
    warn "当前分支是 ${BRANCH}（CI 只在 master/main 上跑分支构建）"
  fi

  git rev-parse -q --verify '@{u}' >/dev/null 2>&1 \
    || die "分支 $BRANCH 没有 upstream，先 git push -u origin $BRANCH"

  UPSTREAM="$(git rev-parse --abbrev-ref '@{u}')"
  local local_sha remote_sha
  local_sha="$(git rev-parse HEAD)"
  remote_sha="$(git rev-parse '@{u}')"
  if [[ "$local_sha" != "$remote_sha" ]]; then
    local counts ahead behind
    counts="$(git rev-list --left-right --count HEAD...@{u})"
    ahead="${counts%%$'\t'*}"
    behind="${counts##*$'\t'}"
    die "本地 $BRANCH 与 $UPSTREAM 不一致（领先 ${ahead}，落后 ${behind}）；先 git pull --rebase / git push 同步"
  fi

  local dirty untracked
  dirty="$(git status --porcelain | grep -v '^??' || true)"
  if [[ -n "$dirty" ]]; then
    printf '%s\n' "$dirty" >&2
    die "工作区有未提交改动，先提交或 stash"
  fi
  untracked="$(git status --porcelain | grep '^??' || true)"
  if [[ -n "$untracked" ]]; then
    warn "存在未跟踪文件（不会被打包进提交）:"
    printf '%s\n' "$untracked" >&2
  fi

  ok "仓库 ${REMOTE_SLUG}，分支 ${BRANCH}，HEAD ${local_sha:0:7}"
}

run_bundle_check() {
  local version="$1"
  local wheel_path archive_path
  BUNDLE_STAGE="$(mktemp -d)"

  info "构建当前架构 wheel（${version}）"
  uv build --wheel --out-dir "$BUNDLE_STAGE/dist"
  wheel_path="$BUNDLE_STAGE/dist/kb_cli-${version}-py3-none-any.whl"
  [[ -f "$wheel_path" ]] || die "未找到构建的 wheel: $wheel_path"

  info "构建当前架构离线单文件包"
  uv run --locked --no-sync python scripts/build_bundle.py \
    --wheel "$wheel_path" \
    --out-dir "$BUNDLE_STAGE/bundles"

  archive_path="$(find "$BUNDLE_STAGE/bundles" -maxdepth 1 -type f | head -n1)"
  [[ -n "$archive_path" && -f "$archive_path" ]] || die "未找到构建的离线单文件包"

  info "验证离线单文件包（test_offline_bundle.py）"
  KB_CLI_TEST_BUNDLE="$archive_path" uv run --locked --extra dev --extra mcp \
    pytest -q tests/test_offline_bundle.py

  cleanup_bundle_stage
  BUNDLE_STAGE=""
  ok "当前架构离线单文件包打包与测试通过"
}

run_checks() {
  local version="$1"
  info "ruff check"
  uv run ruff check kb_cli/ tests/ scripts/

  info "pytest"
  uv run --extra mcp pytest -q

  info "CLI 入口自检"
  uv run --extra mcp kb-cli --help >/dev/null
  ok "后端校验通过"

  if [[ $SKIP_WEB -eq 1 ]]; then
    warn "已跳过前端 build（--no-web）"
  elif [[ -d "$WEB_DIR/node_modules" ]]; then
    info "前端 build（vue-tsc + vite）"
    npm --prefix "$WEB_DIR" run build
    ok "前端校验通过"
  else
    warn "跳过前端 build：$WEB_DIR/node_modules 不存在（CI 会跑）"
  fi

  if [[ $SKIP_BUNDLE -eq 1 ]]; then
    warn "已跳过当前架构离线打包与测试（--skip-bundle）"
  else
    run_bundle_check "$version"
  fi
}

# ---------------------------------------------------------------- pipeline

latest_tag_run() {
  gh run list --workflow="$WORKFLOW" --branch "$1" --event push --limit 1 \
    --json databaseId,headSha,headBranch,event \
    --jq '.[] | [.databaseId, .headSha, .headBranch, .event] | @tsv'
}

pick_run_id() {
  local sha="$1" tag="$2" baseline="$3" payload id run_sha branch event
  payload="$(latest_tag_run "$tag")" || return 1
  [[ -n "$payload" ]] || return 0
  IFS=$'\t' read -r id run_sha branch event <<<"$payload"
  [[ "$id" =~ ^[0-9]+$ ]] || { warn "流水线 run ID 无效: $id"; return 1; }
  if [[ "$id" -gt "$baseline" && "$run_sha" == "$sha" && "$branch" == "$tag" && "$event" == "push" ]]; then
    printf '%s' "$id"
  fi
}

wait_for_run_id() {
  local sha="$1" tag="$2" baseline="$3" deadline id=""
  deadline=$(( $(date +%s) + 180 ))
  while [[ $(date +%s) -lt "$deadline" ]]; do
    id="$(pick_run_id "$sha" "$tag" "$baseline")" || return 1
    if [[ -n "$id" ]]; then
      printf '%s' "$id"
      return 0
    fi
    sleep 5
  done
  return 1
}

# 返回 0=成功 1=失败 2=超时
poll_run() {
  local run_id="$1" timeout_s=$(( TIMEOUT_MIN * 60 ))
  local start now run_status conclusion url last_status="" last_beat
  start=$(date +%s); last_beat=$start
  url="$(gh run view "$run_id" --json url --jq .url 2>/dev/null)"
  info "流水线地址: $url"

  local payload misses=0
  while :; do
    payload="$(gh run view "$run_id" --json status,conclusion --jq '[.status, (.conclusion // "-")] | @tsv' 2>/dev/null || true)"
    if [[ -z "$payload" ]]; then
      misses=$((misses + 1))
      if [[ $misses -ge 6 ]]; then
        warn "连续读取流水线状态失败，请手动检查: gh run view $run_id"
        return 1
      fi
      sleep 10
      continue
    fi
    misses=0
    run_status="${payload%%$'\t'*}"
    conclusion="${payload#*$'\t'}"

    if [[ "$run_status" != "$last_status" ]]; then
      printf '    %s[%s]%s %s\n' "$C_DIM" "$(date +%H:%M:%S)" "$C_OFF" "$run_status"
      last_status="$run_status"
      last_beat=$(date +%s)
    fi

    if [[ "$run_status" == "completed" ]]; then
      case "$conclusion" in
        success) return 0 ;;
        *) warn "流水线结论: $conclusion"; return 1 ;;
      esac
    fi

    now=$(date +%s)
    if [[ $(( now - start )) -gt $timeout_s ]]; then
      warn "等待超时（${TIMEOUT_MIN} 分钟），流水线仍在 $run_status"
      return 2
    fi
    if [[ $(( now - last_beat )) -ge 60 ]]; then
      printf '    %s[%s]%s 仍在 %s（已等待 %dm）\n' \
        "$C_DIM" "$(date +%H:%M:%S)" "$C_OFF" "$run_status" "$(( (now - start) / 60 ))"
      last_beat=$now
    fi
    sleep 10
  done
}

ensure_release() {
  local tag="$1" run_id="$2" version="${1#v}" meta url draft target path
  meta="$(gh release view "$tag" --json url,isDraft --jq '[.url, (.isDraft | tostring)] | @tsv' 2>/dev/null || true)"

  if [[ -z "$meta" ]]; then
    info "流水线没有生成 Release，从 run $run_id 下载构建产物"
    RELEASE_STAGE="$(mktemp -d)"
    gh run download "$run_id" --name dist-packages --dir "$RELEASE_STAGE/dist"
    local assets=(
      "$RELEASE_STAGE/dist/kb_cli-${version}-py3-none-any.whl"
      "$RELEASE_STAGE/dist/kb_cli-${version}.tar.gz"
    )
    for target in linux-x64 linux-arm64 macos-arm64 windows-x64; do
      gh run download "$run_id" --name "bundle-$target" --dir "$RELEASE_STAGE/$target"
      path="$RELEASE_STAGE/$target/kb-cli-${version}-${target}"
      if [[ "$target" == windows-x64 ]]; then
        assets+=("$path.zip")
      else
        assets+=("$path.tar.gz")
      fi
    done
    for path in "${assets[@]}"; do
      [[ -f "$path" ]] || die "流水线产物缺失: $path"
    done
    gh release create "$tag" --verify-tag --generate-notes "${assets[@]}" >/dev/null
    cleanup_release_stage
    RELEASE_STAGE=""
    meta="$(gh release view "$tag" --json url,isDraft --jq '[.url, (.isDraft | tostring)] | @tsv' 2>/dev/null)"
  fi

  url="${meta%%$'\t'*}"
  draft="${meta#*$'\t'}"
  if [[ "$draft" == "true" ]]; then
    info "Release 是草稿，转为正式发布"
    gh release edit "$tag" --draft=false >/dev/null
    url="$(gh release view "$tag" --json url --jq .url)"
  fi
  ok "Release 已发布: $url"
}

print_jobs() {
  gh run view "$1" --json jobs \
    --jq '.jobs[] | "    \(if .conclusion == null then "-" else .conclusion end)\t\(.name)"' 2>/dev/null || true
}

handle_failure() {
  local run_id="$1" tag="$2" want_drop=$AUTO_DROP_TAG

  printf '\n'
  warn "流水线失败，job 状态:"
  print_jobs "$run_id"
  printf '\n%s失败日志（末 40 行）%s\n' "$C_DIM" "$C_OFF"
  gh run view "$run_id" --log-failed 2>/dev/null | tail -n 40 || true
  printf '\n'

  if [[ $want_drop -eq 0 ]] && [[ $ASSUME_YES -eq 0 ]]; then
    if confirm "摘掉 tag ${tag}（删除远端/本地 tag 与 Release）以便修复后重发？"; then
      want_drop=1
    fi
  fi

  if [[ $want_drop -eq 1 ]]; then
    drop_tag "$tag"
    printf '\n下一步:\n'
    printf '  1) 修复问题并提交: git commit -am "fix: ..." && git push\n'
    printf '  2) 重新发版: scripts/release.sh --retag   # 复用版本号 %s\n' "$tag"
    printf '  如需放弃该版本号，请用 git revert 而不是 reset（版本提交已推送）\n'
  else
    printf '\n保留 tag %s。修复后:\n' "$tag"
    printf '  scripts/release.sh --drop-tag && scripts/release.sh --retag\n'
  fi
  exit 1
}

# ---------------------------------------------------------------- main

if [[ $RESUME_RELEASE -eq 1 ]]; then
  preflight 1
  CURRENT="$(current_version)"
  is_semver "$CURRENT" || die "当前版本号格式不合法: $CURRENT"
  TAG="v$CURRENT"
  tag_exists_local "$TAG" || die "本地没有 tag $TAG"
  REMOTE_TAG="$(git ls-remote --tags --refs origin "refs/tags/$TAG")" || die "无法读取远端 tag $TAG"
  [[ -n "$REMOTE_TAG" ]] || die "远端没有 tag $TAG"
  [[ "${REMOTE_TAG%%$'\t'*}" == "$(git rev-parse "refs/tags/$TAG")" ]] || die "本地和远端 tag $TAG 不一致"
  SHA="$(git rev-parse "refs/tags/$TAG^{commit}")"
  RUN_ID="$(pick_run_id "$SHA" "$TAG" 0)" || die "无法读取 tag $TAG 的流水线"
  [[ -n "$RUN_ID" ]] || die "没有找到 tag $TAG 对应提交的推送流水线"
  info "恢复发布 ${TAG}，流水线 run $RUN_ID"
  if [[ $DRY_RUN -eq 1 ]]; then
    info "[dry-run] 到此为止，未修改 Release"
    exit 0
  fi
  if ! poll_run "$RUN_ID"; then
    die "流水线尚未成功，保留 tag ${TAG}；请检查 gh run view $RUN_ID"
  fi
  confirm "继续发布 $TAG 的 GitHub Release？" || die "已取消"
  ensure_release "$TAG" "$RUN_ID"
  exit 0
fi

if [[ $DROP_TAG_ONLY -eq 1 ]]; then
  preflight 1
  CURRENT="$(current_version)"
  tag="v$CURRENT"
  if ! tag_exists_local "$tag" && ! tag_exists_remote "$tag"; then
    die "没有找到 tag $tag"
  fi
  if [[ $DRY_RUN -eq 1 ]]; then
    info "[dry-run] 将删除 tag $tag 及其 Release"
    exit 0
  fi
  confirm "确定删除 $tag 的远端/本地 tag 与 GitHub Release？" || die "已取消"
  drop_tag "$tag"
  exit 0
fi

preflight 0

CURRENT="$(current_version)"
is_semver "$CURRENT" || die "当前版本号格式不合法: $CURRENT"

if [[ $RETAG -eq 1 ]]; then
  [[ -n "$BUMP" ]] && die "--retag 不能同时指定版本号"
  NEW="$CURRENT"
  TAG="v$NEW"
  tag_exists_local "$TAG" && die "本地已存在 tag ${TAG}（先 --drop-tag）"
  tag_exists_remote "$TAG" && die "远端已存在 tag ${TAG}（先 --drop-tag）"
else
  if [[ -z "$BUMP" ]]; then
    NEW="$(bump_version "$CURRENT" patch)"
    info "未指定版本类型，默认 patch"
  elif is_semver "$BUMP"; then
    NEW="$BUMP"
  else
    case "$BUMP" in
      major|minor|patch) NEW="$(bump_version "$CURRENT" "$BUMP")" ;;
      *) die "版本参数不合法: $BUMP" ;;
    esac
  fi
  is_semver "$NEW" || die "目标版本号不合法: ${NEW}（CI 要求 vX.Y.Z 且无前导零）"
  if [[ "$NEW" == "$CURRENT" ]]; then
    die "目标版本与当前版本相同: $NEW"
  fi
  TAG="v$NEW"
  tag_exists_local "$TAG" && die "本地已存在 tag $TAG"
  tag_exists_remote "$TAG" && die "远端已存在 tag $TAG"
fi

CHECKS_DESC="ruff + pytest + kb-cli --help"
if [[ $SKIP_CHECKS -eq 1 ]]; then
  [[ $RETAG -eq 1 ]] || die "--skip-checks 只能与 --retag 一起使用"
  CHECKS_DESC="跳过（--skip-checks）"
else
  if [[ $SKIP_WEB -eq 0 && -d "$WEB_DIR/node_modules" ]]; then
    CHECKS_DESC="$CHECKS_DESC + npm build"
  fi
  if [[ $SKIP_BUNDLE -eq 0 ]]; then
    CHECKS_DESC="$CHECKS_DESC + bundle + test_offline_bundle"
  fi
fi

printf '\n%s发布计划%s\n' "$C_CYAN" "$C_OFF"
printf '  仓库     %s\n' "$REMOTE_SLUG"
printf '  分支     %s\n' "$BRANCH"
printf '  版本     %s -> %s\n' "$CURRENT" "$NEW"
printf '  标签     %s -> HEAD %s\n' "$TAG" "$(git rev-parse --short HEAD)"
if [[ $RETAG -eq 1 ]]; then
  printf '  模式     retag（不 bump、不提交，直接打标签）\n'
else
  printf '  改动     pyproject.toml, kb_cli/__init__.py, uv.lock\n'
fi
printf '  校验     %s\n' "$CHECKS_DESC"
printf '  等待     %s 分钟\n\n' "$TIMEOUT_MIN"

if [[ $DRY_RUN -eq 1 ]]; then
  info "[dry-run] 到此为止，未修改任何文件"
  exit 0
fi

if [[ $RETAG -eq 0 ]]; then
  info "写入版本号 $NEW"
  write_version "$NEW"

  info "同步 uv.lock"
  uv lock --quiet
  grep -q "^version = \"$NEW\"$" uv.lock || die "uv.lock 未同步到 $NEW"

  ok "版本号已更新"
fi

if [[ $SKIP_CHECKS -eq 1 ]]; then
  warn "已跳过本地校验（--skip-checks）"
else
  run_checks "$NEW"
fi

confirm "开始提交并推送 $TAG ？" || { [[ $RETAG -eq 0 ]] && warn "版本号已改动，如需撤销: git checkout -- pyproject.toml kb_cli/__init__.py uv.lock"; exit 1; }

if [[ $RETAG -eq 0 ]]; then
  info "提交版本号"
  git add pyproject.toml kb_cli/__init__.py uv.lock
  git diff --cached --quiet && die "没有可提交的版本改动"
  git commit -m "chore(release): $TAG" >/dev/null
  ok "提交 $(git rev-parse --short HEAD)"
fi

info "打标签 $TAG"
git tag -a "$TAG" -m "kb-cli $NEW"

info "推送 $BRANCH 与 $TAG"
if ! git push --quiet origin "$BRANCH" >/dev/null; then
  die "推送分支失败。本地已有提交与 tag ${TAG}；解决冲突后执行: git push origin $BRANCH && git push origin refs/tags/$TAG"
fi
BASELINE_RUN_ID=0
if [[ $NO_WAIT -eq 0 ]]; then
  if ! BASELINE_RUN="$(latest_tag_run "$TAG")"; then
    die "无法读取 tag $TAG 的历史流水线，未推送 tag；请检查 gh，删除本地 tag 后重新运行脚本"
  fi
  if [[ -n "$BASELINE_RUN" ]]; then
    BASELINE_RUN_ID="${BASELINE_RUN%%$'\t'*}"
    [[ "$BASELINE_RUN_ID" =~ ^[0-9]+$ ]] || die "历史流水线 run ID 无效: $BASELINE_RUN_ID"
  fi
fi
if ! git push --quiet origin "refs/tags/$TAG" >/dev/null; then
  die "推送 tag 失败。分支已推送；修复后执行: git push origin refs/tags/$TAG"
fi
ok "已推送，等待 GitHub Actions"

if [[ $NO_WAIT -eq 1 ]]; then
  printf '\n查看进度: gh run list --workflow=%s --limit 3\n' "$WORKFLOW"
  exit 0
fi

SHA="$(git rev-parse HEAD)"
if ! RUN_ID="$(wait_for_run_id "$SHA" "$TAG" "$BASELINE_RUN_ID")"; then
  warn "未找到本次 tag $TAG 推送对应的流水线，或读取流水线失败，跳过等待"
  printf '手动查看: gh run list --workflow=%s --limit 5\n' "$WORKFLOW"
  exit 1
fi
info "流水线 run $RUN_ID"

set +e
poll_run "$RUN_ID"
RESULT=$?
set -e

if [[ $RESULT -ne 0 ]]; then
  handle_failure "$RUN_ID" "$TAG"
fi

ok "流水线全部通过"
print_jobs "$RUN_ID"

if [[ $NO_RELEASE -eq 0 ]]; then
  ensure_release "$TAG" "$RUN_ID"
fi

RELEASE_URL="$(gh release view "$TAG" --json url --jq .url 2>/dev/null || true)"
[[ -n "$RELEASE_URL" ]] || RELEASE_URL="https://github.com/$REMOTE_SLUG/releases/tag/$TAG"
printf '\n%s发布完成 %s%s\n' "$C_GREEN" "$TAG" "$C_OFF"
printf '  %s\n' "$RELEASE_URL"
