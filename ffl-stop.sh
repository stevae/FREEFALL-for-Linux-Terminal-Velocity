#!/usr/bin/env bash
pkill -f "ffl.py daemon"; pkill -f "ffl.py orb"; pkill -f "ffl.py hotkey"; pkill -f "Freefall-linux-x86_64.* brain"
for p in $(ss -ltnpH "sport = :8878" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2); do kill "$p" 2>/dev/null; done; echo stopped
