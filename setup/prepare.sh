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
engine=${1:-bb}
echo "$engine" >.config/tochi/engine
packages=(@openai/codex@0.175.0 @anthropic-ai/claude-code@2.1.325)
if [[ $engine == t3 ]]; then
    packages+=(t3@0.1.14-nightly.20261203.5677)
else
    packages+=(bb-app@0.51.0)
fi
npm install --global --prefix "$HOME/.local" "${packages[@]}"
codex --version
claude --version
for tool in tg-send mail-read mail-watch watchdog; do
    if [[ $engine == t3 && ( $tool == tg-send || $tool == watchdog ) ]]; then continue; fi
    install -m 0700 "tochi-vps/bin/$tool" ".local/bin/$tool"
done
if [[ $engine == t3 ]]; then
    export T3CODE_HOME="$HOME/.t3" T3CODE_TELEMETRY_ENABLED=false DO_NOT_TRACK=1
    mkdir -p tg-chief/{inbox,routines} tochi-workspace
    t3 --version
    src=tochi-vps/t3/runtime
    install -m 0600 "$src"/*.py "$src"/*.mjs tg-chief/
    install -m 0700 "$src"/routines/*.py tg-chief/routines/
    for tool in tg-send tg-flow tg-stage tg-widget tochi-memory claude-memory; do
        install -m 0700 "$src/$tool" "tg-chief/$tool"
    done
    chmod 0700 tg-chief/{linear_api,model-budget}.py
    ln -sfn "$HOME/tg-chief/model-budget.py" .local/bin/model-budget
    ln -sfn "$HOME/tg-chief/linear_api.py" .local/bin/tochi-linear
    for tool in tg-send tg-flow tg-stage tg-widget tochi-memory claude-memory; do
        ln -sfn "$HOME/tg-chief/$tool" ".local/bin/$tool"
    done
    python3 -m compileall -q tg-chief
else
    bb --version
    for plugin in "$HOME"/tochi-vps/bb-plugins/bb-plugin-*; do
        (cd "$plugin" && npm ci --ignore-scripts && bb plugin build .)
    done
fi
