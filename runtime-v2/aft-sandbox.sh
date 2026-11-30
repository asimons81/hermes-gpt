#!/bin/sh
# Constrain upstream AFT's transport process to the authorized workspace.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
binary="$here/node_modules/@cortexkit/aft-linux-x64/bin/aft"
test -x "$binary"
workspace=$(pwd -P)
exec /usr/bin/bwrap --unshare-all --die-with-parent --new-session --cap-drop ALL \
 --clearenv --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
 --proc /proc --dev /dev --tmpfs /tmp --dir /tmp/home --ro-bind "$workspace" /workspace --ro-bind "$binary" /aft \
 --setenv HOME /tmp/home --setenv XDG_CACHE_HOME /tmp/home/cache --setenv XDG_CONFIG_HOME /tmp/home/config \
 --setenv XDG_DATA_HOME /tmp/home/data --setenv PATH /usr/bin:/bin --setenv LANG C.UTF-8 \
 --setenv GIT_CONFIG_NOSYSTEM 1 --setenv GIT_TERMINAL_PROMPT 0 --chdir /workspace \
 /usr/bin/prlimit --nofile=256 --fsize=67108864 --cpu=120 -- /aft
