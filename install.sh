#!/bin/sh
# Install coreward: the command (/usr/local/bin/coreward), the systemd unit, and the operator
# group that may switch modes. Run as root from the project directory:
#
#   sudo ./install.sh <operator group>
#
# The host config (/etc/coreward/coreward.toml) comes from the application; this does not start
# the daemon. It stops first if the host is below the README's Requirements.
set -eu

group=${1:?usage: install.sh <operator group>}
source=$(cd "$(dirname "$0")" && pwd)

# The minimums in the README's Requirements section
MIN_KERNEL_MAJOR=6
MIN_KERNEL_MINOR=6
MIN_SYSTEMD=245

fail() { echo "install.sh: $*" >&2; exit 1; }

getent group "$group" >/dev/null || fail "no group named $group"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
    fail "coreward needs Python 3.11 or newer"

kernel=$(uname -r)
major=${kernel%%.*}
rest=${kernel#*.}
minor=${rest%%[!0-9]*}
if [ "$major" -lt "$MIN_KERNEL_MAJOR" ] ||
    { [ "$major" -eq "$MIN_KERNEL_MAJOR" ] && [ "$minor" -lt "$MIN_KERNEL_MINOR" ]; }; then
    fail "coreward needs Linux $MIN_KERNEL_MAJOR.$MIN_KERNEL_MINOR or newer, this is $kernel"
fi
[ "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs ] ||
    echo "install.sh: warning: no cgroup v2 at /sys/fs/cgroup; thread rules with a unit cannot match" >&2
systemd=$(systemctl --version 2>/dev/null | awk 'NR == 1 {print $2}')
[ "${systemd:-0}" -ge "$MIN_SYSTEMD" ] 2>/dev/null ||
    fail "coreward needs systemd $MIN_SYSTEMD or newer, this is ${systemd:-not systemd}"

# One executable file: the package as a zipapp, run in isolated mode. The archive is built
# outside the staged sources, which zipapp refuses to overwrite
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
mkdir "$stage/app"
cp -r "$source/src/coreward" "$stage/app/"
cp "$source/src/coreward/__main__.py" "$stage/app/__main__.py"
find "$stage/app" -name __pycache__ -prune -exec rm -rf {} +
python3 -m zipapp "$stage/app" -p "/usr/bin/python3 -I" -o "$stage/coreward"
install -m 0755 "$stage/coreward" /usr/local/bin/coreward

install -m 0644 "$source/coreward.service" /etc/systemd/system/coreward.service
install -d -m 0755 /etc/systemd/system/coreward.service.d
printf '[Service]\nGroup=%s\n' "$group" >/etc/systemd/system/coreward.service.d/group.conf
install -d -m 0755 /etc/coreward
systemctl daemon-reload

echo "coreward installed; members of $group may switch modes."
if [ -f /etc/coreward/coreward.toml ]; then
    coreward check
    echo "Start it with: systemctl enable --now coreward"
else
    echo "Next: install the host config to /etc/coreward/coreward.toml, run 'coreward check',"
    echo "then: systemctl enable --now coreward"
fi
