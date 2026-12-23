#!/usr/bin/env bash
D="$HOME/Myscripts/terminal-velocity"
PORT=8878
killport() { for p in $(ss -ltnpH "sport = :$PORT" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2); do kill "$p" 2>/dev/null; done; }
pgrep -f "ffl.py hotkey" >/dev/null || { nohup python3 "$D/ffl.py" hotkey >>/tmp/ffl-hotkey.log 2>&1 & }
pgrep -f "ffl.py orb" >/dev/null || { QT_QPA_PLATFORM=xcb nohup python3 "$D/ffl.py" orb >/tmp/ffl-orb.log 2>&1 & }
if pgrep -f "ffl.py daemon" >/dev/null && [ "$1" != "--restart" ]; then exit 0; fi
pkill -f "ffl.py daemon" 2>/dev/null
pkill -f "Freefall-linux-x86_64.* brain" 2>/dev/null
killport; sleep 1
APP=$(ls -t "$HOME"/Myscripts/Freefall-linux-x86_64*.[aA]pp[iI]mage 2>/dev/null | head -1)
[ -n "$APP" ] || APP=$(ls -t "$HOME"/Myscripts/Freefall-linux-x86_64* 2>/dev/null | grep -v "tar.gz\|\.json$\|\.sh$" | head -1)
export FREEFALL_DRIVE_ALLOWED=1
export FREEFALL_LMSTUDIO_BASE_URL="${FREEFALL_LMSTUDIO_BASE_URL:-http://127.0.0.1:1234/v1}"
export FFL_SCREEN="${FFL_SCREEN:-DP-1}"
export FFL_BRAIN="ws://127.0.0.1:$PORT/v1/session"
PROVIDER="${FFL_PROVIDER:-lmstudio:qwen4-35b-a3b-gsq-rco}"
[ -n "$APP" ] || { echo "Freefall AppImage not found in ~/Myscripts"; exit 1; }
chmod +x "$APP"
nohup "$APP" brain --port $PORT --provider "$PROVIDER" --decider local --stt whisper-local >/tmp/ffl-brain.log 2>&1 &
for i in $(seq 80); do ss -ltn 2>/dev/null | grep -q ":$PORT " && break; sleep 0.5; done
# the brain turns speech into text through a local Whisper server on port 8178: start one if none is running
# a Whisper that is "listening" but dead (left over from the last session) counts as not running
if ss -ltn 2>/dev/null | grep -q ':8178 ' && ! curl -s -m 3 -o /dev/null http://127.0.0.1:8178/; then
  pkill -f whisper-server 2>/dev/null; sleep 1
fi
if ! ss -ltn 2>/dev/null | grep -q ':8178 '; then
  WBIN=""
  for c in "$HOME/Myscripts/whisper.cpp/build-vk/bin/whisper-server" "$HOME/Myscripts/whisper.cpp/build/bin/whisper-server" "$(command -v whisper-server)" "$(command -v whisper-cpp-server)"; do
    [ -n "$c" ] && [ -x "$c" ] && { WBIN="$c"; break; }
  done
  [ -z "$WBIN" ] && WBIN=$(find "$HOME/Myscripts" -maxdepth 5 -name whisper-server -type f -perm -u+x 2>/dev/null | head -1)
  WMODEL=""
  for pat in '*large-v3-turbo*' '*large*' '*medium*' '*small*' '*base*'; do
    WMODEL=$(find "$HOME/Myscripts" -maxdepth 4 -name "ggml-$pat.bin" -type f 2>/dev/null | head -1)
    [ -n "$WMODEL" ] && break
  done
  if [ -z "$WBIN" ] || [ -z "$WMODEL" ]; then
    echo "whisper-server binary: '${WBIN}'  model: '${WMODEL}'  (one is missing)" >/tmp/ffl-whisper.log
  else
    nohup "$WBIN" --host 127.0.0.1 --port 8178 --inference-path /v1/audio/transcriptions -l en -m "$WMODEL" >/tmp/ffl-whisper.log 2>&1 &
  fi
  for i in $(seq 40); do ss -ltn 2>/dev/null | grep -q ':8178 ' && break; sleep 0.5; done
fi
nohup python3 "$D/ffl.py" daemon >/tmp/ffl.out 2>&1 &
