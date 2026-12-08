#!/bin/sh
# Install coreward: the command (/usr/local/bin/coreward), the systemd unit, and the operator
# group that may switch modes. Run as root from the project directory:
#
#   sudo ./install.sh <operator group>
#
# The host config (/etc/coreward/coreward.toml) comes from the instrument; this does not start
# the daemon. Python 3.11 or newer and the standard library are all it needs.
set -eu

group=${1:?usage: install.sh <operator group>}
source=$(cd "$(dirname "$0")" && pwd)

getent group "$group" >/dev/null || { echo "install.sh: no group named $group" >&2; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
    { echo "install.sh: coreward needs Python 3.11 or newer" >&2; exit 1; }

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
