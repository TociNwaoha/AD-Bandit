#!/usr/bin/env bash
# Prepares a shared server for Ad Bandit: a user with no admin rights, its own Docker, a cap on CPU and
# memory, and no way to reach the other software on the server. Run as root on Ubuntu 24.04 with
# Docker's rootless packages installed. It changes nothing that belongs to other projects.
#
# Folders given as arguments are hidden from everything Ad Bandit runs:
#   CPU=240% MEMORY=7G deploy/create-user.sh /opt /home/another-user
set -euo pipefail

NAME=adbandit
NEW_UID=${NEW_UID:-2901}
CPU=${CPU:-240%}
MEMORY=${MEMORY:-7G}
PORT=${PORT:-8710}

[[ $EUID -eq 0 ]] || { echo "Run this as root."; exit 1; }
for tool in nft newuidmap slirp4netns dockerd-rootless-setuptool.sh; do
  command -v "$tool" >/dev/null || { echo "Missing: $tool. Nothing was changed."; exit 1; }
done
for path in "$@"; do
  [[ $path == /* && -d $path && $path != *[[:space:]]* ]] ||
    { echo "Not a folder: $path. Nothing was changed."; exit 1; }
done
if id "$NAME" &>/dev/null || getent passwd "$NEW_UID" >/dev/null; then
  echo "The user $NAME or the id $NEW_UID already exists. Nothing was changed."
  exit 1
fi

# '*' means no password can ever match, so only an SSH key can sign in.
useradd --create-home --uid "$NEW_UID" --shell /bin/bash --password '*' "$NAME"
chmod 700 "/home/$NAME"
IFS=: read -r _ sub_start sub_count < <(grep "^$NAME:" /etc/subuid)
sub_end=$((sub_start + sub_count - 1))

# Container traffic leaves the server as this user, so matching the user covers containers too.
mkdir -p /etc/adbandit
cat > /etc/adbandit/firewall.nft <<END
table inet adbandit
delete table inet adbandit
table inet adbandit {
  chain output {
    type filter hook output priority filter + 10; policy accept;
    meta skuid { $NEW_UID, $sub_start-$sub_end } jump limited
  }
  chain limited {
    ct state established,related accept
    ip daddr 127.0.0.0/8 meta l4proto { tcp, udp } th dport 53 accept
    ip daddr 127.0.0.1 tcp dport $PORT accept
    fib daddr type local reject
    ip daddr { 10.0.0.0/8, 100.64.0.0/10, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16 } reject
    ip6 daddr { fc00::/7, fe80::/10 } reject
  }
}
END
cat > /etc/systemd/system/adbandit-firewall.service <<END
[Unit]
Description=Keep Ad Bandit away from other software on this server
Before=user@$NEW_UID.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/adbandit/firewall.nft
ExecStop=/usr/sbin/nft delete table inet adbandit

[Install]
WantedBy=multi-user.target
END

slice=/etc/systemd/system/user-$NEW_UID.slice.d
manager=/etc/systemd/system/user@$NEW_UID.service.d
mkdir -p "$slice" "$manager"
cat > "$slice/limits.conf" <<END
[Slice]
CPUQuota=$CPU
# Gives way to everything else when the server is busy.
CPUWeight=50
MemoryMax=$MEMORY
TasksMax=4096
END
cat > "$manager/adbandit.conf" <<END
[Unit]
# Without the firewall, nothing of Ad Bandit starts.
Requires=adbandit-firewall.service
After=adbandit-firewall.service

[Service]
Delegate=cpu cpuset io memory pids
END
for path in "$@"; do echo "InaccessiblePaths=$path" >> "$manager/adbandit.conf"; done

systemctl daemon-reload
systemctl enable --now adbandit-firewall.service
loginctl enable-linger "$NAME"
for _ in {1..20}; do [[ -S /run/user/$NEW_UID/bus ]] && break; sleep 0.5; done

cat > /usr/local/sbin/as-adbandit <<END
#!/bin/sh
# Runs one command as the Ad Bandit user, against its own Docker.
cd /home/$NAME/ad-bandit 2>/dev/null || cd /home/$NAME
exec runuser -u $NAME -- env HOME=/home/$NAME USER=$NAME \\
  XDG_RUNTIME_DIR=/run/user/$NEW_UID DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$NEW_UID/bus \\
  DOCKER_HOST=unix:///run/user/$NEW_UID/docker.sock "\$@"
END
chmod 755 /usr/local/sbin/as-adbandit
as-adbandit env -u DOCKER_HOST dockerd-rootless-setuptool.sh install --force
as-adbandit systemctl --user enable --now docker
as-adbandit docker info --format 'Ready: Docker {{.ServerVersion}}, {{.SecurityOptions}}'
