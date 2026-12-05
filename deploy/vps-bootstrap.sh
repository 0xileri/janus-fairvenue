#!/bin/bash
# Prepares a fresh Ubuntu 24.04 VPS for JANUS. Run once, as root, from the computer that holds
# the server's SSH key (the script is copied first, so no command can read it from stdin):
#   ssh -i ~/.ssh/janus_tokyo root@HOST 'cat >/root/vps-bootstrap.sh && bash /root/vps-bootstrap.sh' < deploy/vps-bootstrap.sh
# On AWS (Lightsail, EC2) root login is blocked: log in as ubuntu and use sudo instead:
#   ssh -i ~/.ssh/janus_tokyo ubuntu@HOST 'cat >/tmp/vps-bootstrap.sh && sudo bash /tmp/vps-bootstrap.sh' < deploy/vps-bootstrap.sh
# janus gets the SSH key of the user who ran sudo, or root's key without sudo.
# It is safe to run again. It:
#   - installs git and the Python venv module, keeps the clock in sync (UTC), adds 1 GB swap;
#   - stops needrestart from restarting janus.service after automatic security updates: they
#     still install, and JANUS picks up new libraries at its next planned restart or reboot;
#   - allows SSH keys only (no passwords) and turns on the firewall with only SSH open;
#   - creates the user "janus" with root's authorized SSH key and lets it read the system journal.
#     janus gets no sudo: start, stop and restart the service as root;
#   - installs the pinned native SDK (fairvenue-schema6-agent 0.4.7, agent-kit commit cfe897df)
#     from GitHub into /home/janus/venv, after checking the deployment pins' SHA-256.
# It never touches keys, never starts JANUS and needs no FairVenue login.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
KIT_COMMIT=cfe897df2ab29153630e83a8365d95ca41ebc07e
PINS_SHA=ba25da81e3ebc9f6679a184993dbc4a64fd089684f54e174e8ad654b725232d4

[ "$(id -u)" = 0 ] || { echo "Run as root."; exit 1; }
. /etc/os-release
echo "== $PRETTY_NAME on $(uname -m), $(nproc) CPU, $(free -m | awk '/^Mem:/ {print $2}') MB RAM"

echo "== packages"
apt-get update -q
apt-get install -y -q git python3-venv ca-certificates >/dev/null

echo "== clock (UTC, NTP)"
timedatectl set-timezone UTC
timedatectl set-ntp true
for _ in $(seq 1 30); do
  [ "$(timedatectl show -p NTPSynchronized --value)" = yes ] && break
  sleep 2
done
echo "NTP synchronized: $(timedatectl show -p NTPSynchronized --value)"

echo "== swap"
if ! swapon --show=NAME --noheadings | grep -q .; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap -q /swapfile && swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi
swapon --show=NAME,SIZE --noheadings

echo "== automatic updates: never restart janus.service"
# unattended-upgrades runs daily, and needrestart then restarts every service that uses an
# updated library. On 5 Dec 2026 that restarted JANUS 9 times in 4 minutes, each time with a
# kill-all and an outcome_unknown. Updates still install; restart JANUS in a planned window.
if [ -d /etc/needrestart ]; then
  install -d -m 755 /etc/needrestart/conf.d
  cat >/etc/needrestart/conf.d/janus.conf <<'EOF'
# JANUS (FairVenue hackathon bot): never restart janus.service automatically after
# library updates. Security updates still install; JANUS keeps running and picks up the
# new libraries at its next planned restart (deploy/vps-upgrade.sh or a reboot).
# Written by deploy/vps-bootstrap.sh.
$nrconf{override_rc}{qr(^janus\.service$)} = 0;
EOF
  chmod 644 /etc/needrestart/conf.d/janus.conf
  perl -c /etc/needrestart/conf.d/janus.conf 2>/dev/null || { echo "needrestart override does not parse"; exit 1; }
  # Load the whole needrestart config the way needrestart does and check the result.
  perl -e 'our %nrconf; eval do { local(@ARGV, $/) = "/etc/needrestart/needrestart.conf"; <> };
    die "needrestart config error: $@" if $@;
    for my $re (keys %{$nrconf{override_rc}}) {
      if ("janus.service" =~ /$re/) { print "janus.service: ", ($nrconf{override_rc}{$re} ? "restart" : "skip"), "\n"; exit 0 } }
    die "janus.service has no needrestart override\n"'
else
  echo "needrestart not installed: nothing restarts services after updates"
fi

echo "== SSH: keys only"
KEYS=/root/.ssh/authorized_keys
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then
  KEYS="$(getent passwd "$SUDO_USER" | cut -d: -f6)/.ssh/authorized_keys"
fi
[ -s "$KEYS" ] || { echo "$KEYS is empty; stopping."; exit 1; }
if grep -q 'command=' "$KEYS"; then echo "$KEYS has a forced command; log in as the image's user and use sudo."; exit 1; fi
cat >/etc/ssh/sshd_config.d/10-janus.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
EOF
sshd -t
systemctl reload ssh 2>/dev/null || systemctl restart ssh

echo "== firewall: SSH only"
ufw allow OpenSSH >/dev/null
ufw --force enable >/dev/null
ufw status | head -5

echo "== user janus"
id janus >/dev/null 2>&1 || adduser --disabled-password --gecos "" janus >/dev/null
install -d -m 700 -o janus -g janus /home/janus/.ssh /home/janus/.janus
install -m 600 -o janus -g janus "$KEYS" /home/janus/.ssh/authorized_keys
usermod -aG systemd-journal janus

echo "== pinned SDK into /home/janus/venv"
sudo -u janus -H env KIT_COMMIT="$KIT_COMMIT" PINS_SHA="$PINS_SHA" bash -euo pipefail -s <<'EOF'
cd ~
[ -d agent-kit/.git ] || git clone -q https://github.com/FairVenue/fairvenue-agent-kit.git agent-kit
cd agent-kit
git cat-file -e "$KIT_COMMIT^{commit}" 2>/dev/null || git fetch -q origin
git checkout -q --detach "$KIT_COMMIT"
test "$(git rev-parse HEAD)" = "$KIT_COMMIT"
got=$(sha256sum experimental/native-testnet/fairvenue_schema6/deployments/arbitrum-sepolia-ts2.json | cut -d' ' -f1)
[ "$got" = "$PINS_SHA" ] || { echo "Deployment pins SHA-256 mismatch: $got"; exit 1; }
[ -x ~/venv/bin/python ] || python3 -m venv ~/venv
~/venv/bin/python -m pip install -q --disable-pip-version-check ./experimental/native-testnet
~/venv/bin/python - <<'PY'
import importlib.metadata as m, sys
print("python", sys.version.split()[0], "| fairvenue-schema6-agent", m.version("fairvenue-schema6-agent"))
for d in ("PyNaCl", "pycryptodome", "cffi", "pycparser"):
    print(" ", d, m.version(d))
PY
EOF
echo "== bootstrap done. Next, from the PC: deploy/vps-install.sh HOST"
