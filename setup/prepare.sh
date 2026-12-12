#!/usr/bin/env bash
# Runs without root privileges, as the service account.
set -euo pipefail
umask 077
cd "$HOME"
mkdir -p .local/bin .local/state/tochi .config/tochi tg-chief/.private kb/inbox/agents outbox
case "$(uname -m)" in
    x86_64) arch=x64; sha=30215f90ea3cd04dfbc06e762c021393fa173a1d392974298bbc871a8e461089 ;;
    aarch64) arch=arm64; sha=c827d3d301e2eed1a51f36d0116b71b9e3d9e3b728f081615270ea40faac34c1 ;;
    *) exit 1 ;;
esac
version=v24.13.1
if [[ ! -x .local/bin/node || $(.local/bin/node -v) != "$version" ]]; then
    tmp=$(mktemp -d)
    trap 'rm -rf -- "$tmp"' EXIT
    curl --retry 3 -fsSLo "$tmp/node.tar.xz" "https://nodejs.org/dist/$version/node-$version-linux-$arch.tar.xz"
    printf '%s  %s\n' "$sha" "$tmp/node.tar.xz" | sha256sum -c -
    tar -xJf "$tmp/node.tar.xz" -C .local --strip-components=1
fi
export npm_config_audit=false npm_config_fund=false npm_config_update_notifier=false
npm install --global --prefix "$HOME/.local" bb-app@0.51.0 @openai/codex@0.175.0 @anthropic-ai/claude-code@2.1.325
bb --version
codex --version
claude --version
for tool in tg-send mail-read watchdog; do
    install -m 0700 "tochi-vps/bin/$tool" ".local/bin/$tool"
done
for plugin in "$HOME"/tochi-vps/bb-plugins/bb-plugin-*; do
    (cd "$plugin" && npm ci --ignore-scripts && bb plugin build .)
done
