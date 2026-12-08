---
name: system-diagnostics
description: Runs a fixed, read-only health check of this machine (full system report, active alerts, disk usage, top processes) without needing a language model. Use when the user asks for a system health check or diagnostics.
license: Apache-2.0
metadata:
  author: amadeus-ai
---

# System Diagnostics

A deterministic workflow: Amadeus runs these read-only checks in order and returns the combined report. It works even when no language model is loaded.

1. Full system report (CPU, memory, disk, network, uptime)
2. Active performance alerts
3. Disk usage of the root filesystem
4. Top processes by memory

Nothing is changed on the system. To act on the results (for example, stopping a process), ask separately; those actions need their own confirmation.
