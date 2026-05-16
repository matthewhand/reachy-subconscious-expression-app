#!/usr/bin/env bash
# Restart the reachy-subconscious-body + reachy-subconscious-webui services
# so they pick up new code without you having to type the systemctl
# commands every time.
#
# WHY NOT JUST `chmod +s` THIS SCRIPT:
#   The Linux kernel ignores the setuid bit on shebang scripts (security
#   race in #!/bin/bash dispatch). So setting +s on a .sh has no effect.
#   See `man execve`, "Interpreter scripts" section.
#
# THREE WORKING ALTERNATIVES:
#   1. The sudoers drop-in at bin/reachy-restart.sudoers — copy to
#      /etc/sudoers.d/reachy-restart, chmod 0440, then run this script
#      as the pollen user (it calls `sudo` internally, NOPASSWD).
#   2. The C wrapper at bin/reachy-restart.c — compile + chown root
#      + chmod 4755. Then `bin/reachy-restart` works directly without
#      sudo.
#   3. The polkit rule at bin/reachy-restart.polkit — drop in
#      /etc/polkit-1/rules.d/ then run this script without sudo.
#
# SAFETY:
#   The subconscious-body restart cycles motors: graceful goto_sleep
#   on shutdown, wake_up animation on start. Stand near the robot.
#
# IDEMPOTENT, safe to run repeatedly.
set -euo pipefail

SERVICES=(reachy-subconscious-body reachy-subconscious-webui)

echo "[$(date +%H:%M:%S)] restarting: ${SERVICES[*]}"

for svc in "${SERVICES[@]}"; do
    echo "  → ${svc}"
    if ! sudo -n systemctl restart "${svc}" 2>/dev/null; then
        # Fall back to interactive sudo if NOPASSWD isn't configured
        echo "    (no NOPASSWD — running with password)"
        sudo systemctl restart "${svc}"
    fi
done

sleep 1
echo ""
echo "[$(date +%H:%M:%S)] post-restart status:"
for svc in "${SERVICES[@]}"; do
    state=$(systemctl is-active "${svc}" 2>/dev/null || echo "unknown")
    pid=$(systemctl show -p MainPID --value "${svc}" 2>/dev/null || echo "-")
    printf "  %-30s  %-8s  PID %s\n" "${svc}" "${state}" "${pid}"
done

echo ""
echo "Picked up commits — verify with: git -C /home/pollen/reachy-subconscious-expression-app log --oneline -5"
