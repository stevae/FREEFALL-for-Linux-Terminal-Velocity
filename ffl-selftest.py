#!/usr/bin/env python3
"""Terminal Velocity self-test: runs the things that have worked (and today's failures) through the client's own rules.
Run it after every update:  python3 ~/Myscripts/terminal-velocity/ffl-selftest.py"""
import importlib.util, os, sys
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("ffl", os.path.join(here, "ffl.py"))
m = importlib.util.module_from_spec(spec); sys.modules["ffl"] = m
spec.loader.exec_module(m)
bad = []
def check(label, got, want):
    ok = got == want
    print(("  ok   " if ok else "  FAIL ") + label + ("" if ok else f"   got {got!r}, want {want!r}"))
    if not ok: bad.append(label)

print("open requests")
for t, w in [("Open Chromium Browser.", "Chromium Browser"), ("open programs", "programs"), ("Navigate to the Brazarius drive.", "the Brazarius drive"),
             ("I've already told you to open bersarius!", "bersarius"),
             ("Yes! Brazarius from the disc list! It's a disc drive! Open the drive! Brazarius!", "Brazarius"),
             ("scroll down", ""), ("close console", ""), ("Cachyastic.", "Cachyastic"), ("the Cachyastic drive", "the Cachyastic drive"), ("Mausoleum!", "Mausoleum"),
             ("Open the folder. I told you fifty times now that Cachyastic is a drive and you keep searching for it", "")]:
    check(f"open target of {t[:50]!r}", m.extract_open_target(t), w)
print("app names")
for t, w in [("Chromium Browser", "Chromium"), ("Brave browser", "Brave"), ("the Vivaldi browser", "Vivaldi"), ("Firefox", "Firefox")]:
    check(f"strip {t!r}", m.strip_generic(t), w)
print("sound matching")
for w in ["Brazarius", "Rosarius", "bersarius", "Brizarius"]:
    check(f"{w} ~ Brizareus", m.similarity(w, "Brizareus") >= 0.8, True)
check("Brazarius !~ Mausoleum", m.similarity("Brazarius", "Mausoleum") < 0.6, True)
check("fix_names Stevara", m.fix_names("open Stevara"), "open Stevaura")
check("fix_names Brazarius", m.fix_names("close Brazarius"), "close Brizareus")
print("file rule: a plain name never opens a file")
for tg, ti, w in [("Cachyastic", "open Cachyastic", True), ("Cachyastic log file", "open Cachyastic log file", False), ("notes.txt", "open notes.txt", False),
                  ("the Cachyastic folder", "open the Cachyastic folder", True), ("programs", "open programs", True), ("my resume file", "open my resume file", False)]:
    check(f"folders only for {ti!r}", m.infer_want_dir(tg, ti), w)
print("built-in drives")
for nm, w in [("Cachyastic", "drive"), ("Cachy astic", "drive"), ("Stevaura", "drive"), ("Brazarius", "drive"), ("CachyOSassy", "drive"), ("Mausoleum", "drive"),
              ("programs", ""), ("Chromium", ""), ("Vivaldi", ""), ("Downloads", "")]:
    check(f"kind of {nm!r}", m.kind_of(nm), w)
print("teaching vs commands")
for ti, w in [("Cachyastic is a drive", ("Cachyastic", "drive")), ("it's a drive, not a file or a folder", ("", "drive")), ("No, it's a drive.", ("", "drive")),
              ("I said Cachyastic is a drive", ("Cachyastic", "drive")), ("open Cachyastic", None), ("search for the drive", None), ("scroll down", None)]:
    check(f"teaching {ti!r}", m.parse_teaching(ti), w)
print("drives")
real = m.drives
m.learn_alias = lambda *a, **k: None  # the test must never write to her memory
for label, mp in [("Mounted under /run/media", "/run/media/stevae/Brizareus"), ("Mounted at an fstab place", "/srv/Brizareus")]:
    m.drives = lambda mp=mp: [("Brizareus", "/dev/sdx1", mp), ("Mausoleum", "/dev/sdy1", "/run/media/stevae/Mausoleum"), ("Stevaura", "/dev/sdz1", "/run/media/stevae/Stevaura"),
                              ("Brizareus", "/dev/sdx1", mp), ("Cachyology", "/dev/nvme0n1p2", "/")]
    m.TITLE = "open Brazarius"
    got = m.drive_match("Brazarius")
    check(f"Brazarius finds the drive: {label}", got == mp, True)
m.drives = real
check("system root is not a drive", m.drive_mount_ok("/"), False)
check("fstab folder counts as a drive", m.drive_mount_ok("/srv/Brizareus"), True)
names = ["Brizareus", "Stevaura", "Mausoleum", "Perseus", "Stevallywood", "Omarchy", "Mint", "S Drive B", "Cachyastic", "Cachyology", "CachyOSassy", "Strata Table", "TV and Media", "SB Drive"]
m.drives = lambda: [(n, "/dev/x%d" % i, "/run/media/stevae/" + n) for i, n in enumerate(names)]
m.best_app_score = lambda w: 0.3  # no app on this machine sounds like a drive
for said, want in [("Brazarius", "Brizareus"), ("Rosarius", "Brizareus"), ("bersarius", "Brizareus"), ("Stevaura", "Stevaura"), ("Stevara", "Stevaura"), ("Stevora", "Stevaura"),
                   ("Steve aura", "Stevaura"), ("Stephora", "Stevaura"), ("Stevae", "Stevaura"), ("Mausoleum", "Mausoleum"), ("Mauseleum", "Mausoleum"), ("Perseus", "Perseus"),
                   ("Persius", "Perseus"), ("Stevallywood", "Stevallywood"), ("Omarchy", "Omarchy"), ("Cachyastic", "Cachyastic"), ("Cachyology", "Cachyology"), ("Mint", "Mint"),
                   ("Strata Table", "Strata Table"), ("TV and media", "TV and Media")]:
    for word in ("", " drive"):
        m.TITLE = "open " + said + word
        got = m.drive_match(said + word)
        check(f"drive {said + word!r}", got.split("/")[-1] if got else None, want)
for said, want in [("Cachyastic", "Cachyastic"), ("Cachy astic", "Cachyastic"), ("Cachyology", "Cachyology"), ("CachyOSassy", "CachyOSassy"), ("Cachy O S assy", "CachyOSassy")]:
    m.TITLE = "open " + said
    got = m.drive_match(said)
    check(f"drive {said!r}", got.split("/")[-1] if got else ("ASKS " + "/".join(m.DRIVE_ASK) if m.DRIVE_ASK else None), want)
m.drives = real
m.drives = lambda: [(n, "/dev/x%d" % i, "/run/media/stevae/" + n) for i, n in enumerate(["Brizareus", "Stevaura", "Mausoleum", "SdriveB"])]
for said in ["SB drive", "S B drive", "the SB drive"]:
    m.TITLE = "open " + said
    got = m.drive_match(said)
    check(f"drive {said!r}", got.split("/")[-1] if got else None, "SdriveB")
m.drives = real
print("scrolling")
check("scroll down = 5 clicks", m.scroll_plan("scroll down")[:1] + m.scroll_plan("scroll down")[2:], ("ticks", 5))
check("scroll down more = 10", m.scroll_plan("scroll down more")[2], 10)
check("scroll down a bit = 2", m.scroll_plan("scroll down a bit")[2], 2)
check("scroll down a page = 20", m.scroll_plan("scroll down a page")[2], 20)
check("scroll to the bottom", m.scroll_plan("scroll to the bottom")[0], "end")
check("scroll up goes up", m.scroll_plan("scroll up")[1], True)
check("more > plain", m.scroll_plan("scroll down more")[2] > m.scroll_plan("scroll down")[2], True)
print("conversation + keys")
for t in ["that's it for now", "that's all", "we're done", "goodbye"]:
    check(f"close phrase {t!r}", m.is_close_phrase(t), True)
check("'close the window' is not a close phrase", m.is_close_phrase("close the window"), False)
check("End key passes the guard", m.is_nav_key("press End"), True) if hasattr(m, "is_nav_key") else None
import re as _re
_src = open(m.__file__).read()
check("Dolphin path typing never presses Backspace after the path", 'act.press("delete")' in _src, False)
check("every drive name is spelled in KNOWN_DRIVES", all(n in m.KNOWN_DRIVES for n in ("Stevallywood", "Brizareus", "Stevaura", "Cachyastic", "Mausoleum", "Perseus")), True)
for n in m.KNOWN_DRIVES:
    check(f"learned alias never rewrites {n!r}", m.fix_names(n), n)
check("location bar is cleared before the path is typed", 'act.press("ctrl+a")' in _src, True)
_real = m.os.path.isdir
m.os.path.isdir = lambda q: q == "/run/media/stevae/S drive B" or _real(q)
for said in ("SB drive", "S drive B", "SB Drive", "S B drive"):
    check(f"{said!r} goes to the real S drive B folder", m.drive_match(said), "/run/media/stevae/S drive B")
m.os.path.isdir = _real
print("facts she is told")
m.mem_run = lambda *a: None
for said, want in [("Remember that Perseus is where I keep my Racing Pics folder", ("Racing Pics", "Perseus")),
                   ("remember that Perseus is where I keep my racing pics folder.", ("racing pics", "Perseus")),
                   ("Remember my racing pics are on Perseus", ("racing pics", "Perseus")),
                   ("I keep my tax files on Stevaura", ("tax files", "Stevaura")),
                   ("Remember that my taxes folder is on the Brizareus drive", ("taxes", "Brizareus"))]:
    check(f"fact {said!r}", m.parse_fact(said), want)
for said in ("open Perseus", "Perseus is a drive", "where do I keep my racing pics", "scroll down"):
    check(f"not a fact: {said!r}", m.parse_fact(said), None)
check("where question", m.parse_where("Where do I keep my Racing Pics folder?"), "Racing Pics folder")
check("where question 2", m.parse_where("where's my racing pics"), "racing pics")
check("open is no question", m.parse_where("open Perseus"), None)
m.learn_fact("Racing Pics", "Perseus")
check("fact found by its name", m.fact_for("my Racing Pics folder"), ("Perseus", "Racing Pics"))
check("fact found when misheard slightly", m.fact_for("racing pics"), ("Perseus", "Racing Pics"))
check("unknown thing has no fact", m.fact_for("holiday videos"), None)
check("facts never rewrite speech", m.fix_names("open racingpics"), "open racingpics")
print("desktop structure")
import os as _os
_h = _os.path.expanduser("~")
_real_isdir = m.os.path.isdir
m.os.path.isdir = lambda q: q in (_h + "/Documents", _h + "/Downloads", _h + "/Music") or _real_isdir(q)
m.SCOPE.clear()
check("documents -> Places Documents", (m.structure_place("documents") or ("",))[0], _h + "/Documents")
check("'the downloads folder'", (m.structure_place("the downloads folder") or ("",))[0], _h + "/Downloads")
check("trash", m.structure_place("the trash"), ("trash:/", "Trash"))
check("network", m.structure_place("network"), ("remote:/", "Network"))
check("recent files", m.structure_place("recent files"), ("recentdocuments:/", "Recent Files"))
check("recent locations", m.structure_place("recent locations"), ("recentlocations:/", "Recent Locations"))
check("home", m.structure_place("home"), (_h, "Home"))
check("a made-up place", m.structure_place("banana stand"), None)
m.os.path.isdir = _real_isdir
check("question: places list", "Places list is Home, Desktop, Documents" in m.describe_structure("what's on my places list"), True)
check("question: desktops", "5 virtual desktops" in m.describe_structure("how many desktops do I have"), True)
check("structure question matched", bool(m.STRUCT_Q.match("what's on the places list")), True)
check("'open Stevaura' is no structure question", bool(m.STRUCT_Q.match("open Stevaura")), False)
print()
print("ALL GOOD" if not bad else f"{len(bad)} FAILED: " + "; ".join(bad))
sys.exit(1 if bad else 0)
