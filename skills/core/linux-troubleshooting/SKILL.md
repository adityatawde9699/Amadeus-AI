---
name: linux-troubleshooting
description: Diagnoses Linux and Docker problems (services, disk, network, containers) using read-only commands first and proposing fixes for the user to approve. Use when the user explicitly asks for help troubleshooting a Linux host or Docker.
license: Apache-2.0
metadata:
  author: amadeus-ai
---

# Linux & Docker Troubleshooting

Every command runs through `terminal_cmd`, which asks the user to approve it. Commands run without a shell: no pipes, redirects, `&&`, globs or `sudo`.

## Diagnose with read-only commands first
- Service: `systemctl status NAME`, `journalctl -u NAME -n 50 --no-pager`
- Disk: `df -h`, `du -sh /var/log`
- Memory/CPU: `free -h`, `uptime`
- Network: `ip addr`, `ss -tlnp`, `ping -c 3 HOST`, `getent hosts HOST`
- Docker: `docker ps -a`, `docker logs --tail 50 NAME`, `docker inspect NAME`, `docker system df`

Run one command at a time and read its output before choosing the next. At most 5 commands.

## Then
State the most likely cause with the evidence (quote the relevant output lines) and propose the fix as commands for the user to run or approve. Never run destructive commands (`rm`, `docker system prune`, `kill`, restarting services) unless the user explicitly asked for that exact action.
