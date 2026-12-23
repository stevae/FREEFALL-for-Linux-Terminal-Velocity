
# Freefall for Linux - Terminal Velocity

A voice and screen agent for Linux, built on the Freefall skeleton (the open-source Skydive-style computer-use agent). Tested on CachyOS with KDE Plasma on Wayland.

## Why this exists

I wanted Freefall on Linux. It was open source, the Mac version was getting all the attention, and a Linux version didn't seem to be coming any time soon. I got tired of waiting, so I built my own client for it with Claude, one working step at a time. Freefall's "brain" still does the thinking. It listens, decides, and sends back what it wants done. Terminal Velocity is the part that was missing on Linux: the part that actually hears me, sees my screen, moves the mouse, presses the keys, and talks back. I automated the brain and agent to open in two separate terminal windows, in the background so it's never seen on the desktops, unless I need it to be. 

## How it works

You press **Alt+Z** and talk. Speech goes through a local Whisper server, the Freefall brain (running against a local model in LM Studio) decides what to do, and Terminal Velocity carries it out on KDE Wayland. It takes screenshots through KWin, types and clicks through `/dev/uinput`, and speaks its replies with Piper. Everything runs on your own machine. Nothing goes to a cloud service unless you point the brain at one.

A small glowing color status orb floats on the screen so you always know what she is doing. Purple means starting up, green means ready, orange means listening, blue means thinking, teal means speaking, red means an error, and gray means stopped.

## Parts I added that the brain doesn't do

A lot of everyday commands are handled directly by the client, with no model involved, so they are instant and they don't go wrong when the model is slow or offline. Opening, closing, minimizing and maximizing apps and windows, switching virtual desktops, scrolling by amounts ("a bit", "more", "a half-page", "to the bottom"), opening drives and folders, and going to places like Documents, Downloads, Trash, Network and Recent Files all work this way. When I want to open a new drive or folder, she reuses the same Dolphin window I already have open on that desktop instead of piling up new windows and tabs.

## Why there is a memory (ChromaDB)

My setup is a lot to keep straight: more than a dozen drives, five virtual desktops, and multiple browser windows with 50 to 90 tabs each. Speech-to-text also mangles my own names constantly. So I added ChromaDB as persistent memory to allow her to learn from the corrections and praise. She remembers the names I teach her, which of my drives is which, and the last thing I had open, and she keeps it across restarts. I can tell her things like "remember that the Perseus drive is where I keep my Racing Pics folder", and when I need it later, she finds it from memory. "Open Racing Pics." And she looks on that drive first. Her memory lives in its own folder, separate from anything else.

## Commands versus things to learn from

A big part of making this usable was getting her to tell a command ("open Stevaura") from a statement she should learn from ("Stevaura is a drive") from plain conversation. A plain name never opens a file; if I want a file I say "file" in the name. If she doesn't understand something she asks a short question in plain words and keeps the microphone open for my answer, then learns it. Whatever I'm working on at the moment, is the most important thing, so the current drive, app or request wins over everything else until I clearly change the subject. It's structured focus. If I open a folder on another drive, focus goes completely on that drive, instead of always defaulting to the system drive. That makes events much quicker, and more common sense. 

## Safety rules I insisted on

She never types, clicks or presses keys into whatever window happens to be focused. What a command means decides where it goes, not what has focus. Text editors are protected. There are no popups, apart from an app's own save prompt. Windows and actions apply to the current virtual desktop only, so a command never reaches into another desktop, unless I make that clear. Only her own memory folder is ever clearned or updated, and nothing else of mine is touched.

## Install

You need the Freefall AppImage, LM Studio with a model loaded and its server running, a Whisper server (whisper.cpp), Piper with a voice model, Python 3 with PyQt6, and a KDE Plasma Wayland session. Put the Freefall AppImage in the folder of your choice, then run the installer. It asks for your password once, to give her access to `/dev/uinput` for mouse and keyboard.

```
bash ffl-install.sh
~/Myscripts/terminal-velocity/ffl-start.sh
```

The installer runs a self-test of the language rules and prints `ALL GOOD` when they all pass. Run it again after any change: `python3 ~/Myscripts/terminal-velocity/ffl-selftest.py`.

## Heads up

This is a hobby project and it is written around my own machine. My drive names and alias-name are written into `ffl.py` (look for `KNOWN_DRIVES`), so change those to your own drive names before you rely on it. It has only been tested on CachyOS with KDE Plasma on Wayland. If you get it working somewhere else, or you hit a snag on CachyOS, open an issue and tell me.
