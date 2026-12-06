#!/bin/sh
# Install the test key, then hand over to systemd as PID 1.
set -e
if [ -f /keys/id_ed25519.pub ]; then
  install -o ubuntu -g ubuntu -m 600 /keys/id_ed25519.pub /home/ubuntu/.ssh/authorized_keys
fi
# K3s's kubelet wants a shared root mount, as on a real machine
mount --make-rshared / 2>/dev/null || true
exec /sbin/init
