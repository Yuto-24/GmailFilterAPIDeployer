#!/usr/bin/env bash
# One-time, local Bot token placement. Never pass credentials as arguments.
set +x
set +a
set -euo pipefail
umask 077
ulimit -c 0
unset secret extra
fail() { printf '%s\n' "$1" >&2; exit 1; }
[[ $# == 1 && -n $1 && ! -L $1 ]] || fail '設定ディレクトリを1つ指定してください。'
mkdir -p -- "$1"
cd -P -- "$1"
[[ -O . && $(stat -c %a .) == 700 ]] || fail '設定ディレクトリの所有者と権限 (0700) を確認してください。'
dest=slack_bot_token
[[ ! -e $dest && ! -L $dest ]] || fail '既存のファイルは上書きしません。'
command -v git >/dev/null || fail 'Git の確認ができません。'
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  git check-ignore -q -- "$dest" || fail 'Git 管理対象への配置はできません。'
fi
if [[ -t 0 ]]; then
  IFS= read -rs -p 'Slack Bot token (非表示): ' secret || exit 1
  printf '\n' >&2
else
  IFS= read -r secret || [[ -n $secret ]] || exit 1
  if IFS= read -r extra || [[ -n $extra ]]; then
    fail '1行だけ入力してください。'
  fi
fi
[[ $secret =~ ^xoxb-[a-zA-Z0-9-]+$ ]] || fail 'Bot トークンの形式が不正です。'
tmp=$(mktemp .slack_bot_token.XXXXXXXX)
trap 'rm -f -- "$tmp"' EXIT
builtin printf '%s\n' "$secret" > "$tmp"
unset secret
# Atomic create, including when two installers race. Never follow a link.
ln -T -- "$tmp" "$dest"
