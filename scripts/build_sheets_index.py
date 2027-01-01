#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Auto-generate sheets/index.json for skybox-youzi/skyboxrelease.
Zero third-party dependencies (pure Python 3 standard library).

Conventions:
  - Put .mid / .midi / .json files inside sheets/ or sheets/<Category>/
  - Subfolder name becomes the category tag (root files default to "玩家分享")
  - Optional filename format: "曲名@分享者.mid" -> splits title & author
  - Trailing Skybox export stamp like "_20753" is automatically stripped from display title
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHEETS_DIR = ROOT / "sheets"
INDEX_PATH = SHEETS_DIR / "index.json"
DEFAULT_CAT = "玩家分享"
VALID_EXTS = {".mid", ".midi", ".json"}
STAMP_RE = re.compile(r"_\d{4,6}$")


def parse_midi_meta(data: bytes) -> tuple[int, int, int]:
    """Lightweight SMF parser returning (tracks_with_notes, note_on_count, duration_ms)."""
    idx = data.find(b"MThd")
    if idx < 0 or idx + 14 > len(data):
        return (1, 0, 0)
    hdr_len = struct.unpack(">I", data[idx + 4 : idx + 8])[0]
    if hdr_len < 6 or idx + 8 + hdr_len > len(data):
        return (1, 0, 0)
    _fmt, ntrks, division = struct.unpack(">HHH", data[idx + 8 : idx + 14])
    if division & 0x8000:
        ticks_per_beat = 480
    else:
        ticks_per_beat = max(1, division)

    pos = idx + 8 + hdr_len
    tempo_events: list[tuple[int, int]] = [(0, 500000)]  # (tick, us_per_beat)
    max_tick = 0
    total_notes = 0
    active_tracks = 0

    for _ in range(min(ntrks, 128)):
        if pos + 8 > len(data) or data[pos : pos + 4] != b"MTrk":
            break
        trk_len = struct.unpack(">I", data[pos + 4 : pos + 8])[0]
        pos += 8
        end = min(len(data), pos + trk_len)
        p = pos
        tick = 0
        running = 0
        trk_notes = 0

        while p < end:
            # VLQ delta
            delta = 0
            for _i in range(4):
                if p >= end:
                    break
                b = data[p]
                p += 1
                delta = (delta << 7) | (b & 0x7F)
                if not (b & 0x80):
                    break
            tick += delta
            if p >= end:
                break
            status = data[p]
            if status < 0x80:
                status = running
            else:
                p += 1
                if status < 0xF0:
                    running = status

            if status == 0xFF:
                if p >= end:
                    break
                meta_type = data[p]
                p += 1
                mlen = 0
                for _i in range(4):
                    if p >= end:
                        break
                    b = data[p]
                    p += 1
                    mlen = (mlen << 7) | (b & 0x7F)
                    if not (b & 0x80):
                        break
                if meta_type == 0x51 and mlen == 3 and p + 3 <= end:
                    us = (data[p] << 16) | (data[p + 1] << 8) | data[p + 2]
                    if us > 0:
                        tempo_events.append((tick, us))
                p += mlen
            elif status in (0xF0, 0xF7):
                slen = 0
                for _i in range(4):
                    if p >= end:
                        break
                    b = data[p]
                    p += 1
                    slen = (slen << 7) | (b & 0x7F)
                    if not (b & 0x80):
                        break
                p += slen
            else:
                hi = status & 0xF0
                if hi in (0xC0, 0xD0):
                    p += 1
                elif hi in (0x80, 0x90, 0xA0, 0xB0, 0xE0):
                    if hi == 0x90 and p + 1 < end and data[p + 1] > 0:
                        trk_notes += 1
                    p += 2
                else:
                    break

        if trk_notes > 0:
            active_tracks += 1
            total_notes += trk_notes
        if tick > max_tick:
            max_tick = tick
        pos = end

    # Convert max_tick to ms via tempo map
    tempo_events.sort(key=lambda x: x[0])
    total_us = 0.0
    cur_tick = 0
    cur_us = 500000
    for t_tick, t_us in tempo_events:
        if t_tick > max_tick:
            break
        if t_tick > cur_tick:
            total_us += (t_tick - cur_tick) * (cur_us / ticks_per_beat)
            cur_tick = t_tick
        cur_us = t_us
    if max_tick > cur_tick:
        total_us += (max_tick - cur_tick) * (cur_us / ticks_per_beat)

    dur_ms = int(total_us / 1000.0)
    return (max(1, active_tracks), total_notes, max(0, dur_ms))


def decode_text(data: bytes) -> str:
    if data.startswith(b"\xff\xfe"):
        return data[2:].decode("utf-16-le", errors="ignore")
    if data.startswith(b"\xfe\xff"):
        return data[2:].decode("utf-16-be", errors="ignore")
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="ignore")
    return data.decode("utf-8", errors="ignore")


def parse_json_meta(data: bytes) -> tuple[int, int, int, str]:
    """Returns (tracks, notes, duration_ms, author_hint)."""
    try:
        obj = json.loads(decode_text(data))
        if isinstance(obj, list) and obj:
            obj = obj[0]
        if not isinstance(obj, dict):
            return (1, 0, 0, "")
        notes = obj.get("songNotes")
        if not isinstance(notes, list):
            notes = obj.get("notes") if isinstance(obj.get("notes"), list) else []
        max_ms = 0
        for n in notes:
            if isinstance(n, dict):
                t = n.get("time", 0)
                if isinstance(t, (int, float)) and t > max_ms:
                    max_ms = int(t)
        insts = obj.get("instruments")
        tracks = len(insts) if isinstance(insts, list) and insts else 1
        author = str(obj.get("transcribedBy") or obj.get("author") or "").strip()
        if author.lower() in ("unknown", "none", "null"):
            author = ""
        return (max(1, tracks), len(notes), max(0, max_ms), author[:24])
    except Exception:
        return (1, 0, 0, "")


def git_last_commit_time(rel_posix: str) -> int:
    try:
        out = subprocess.check_output(
            ["git", "log", "-1", "--format=%ct", "--", rel_posix],
            cwd=str(ROOT),
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if out.isdigit():
            return int(out)
    except Exception:
        pass
    return 0


def load_previous_times() -> dict[str, int]:
    """Preserve original upload timestamps across shallow checkouts."""
    prev: dict[str, int] = {}
    if not INDEX_PATH.is_file():
        return prev
    try:
        data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        for it in data.get("items", []):
            key = f"{it.get('path','')}|{it.get('id','')}"
            t = it.get("time", 0)
            if isinstance(t, int) and t > 0:
                prev[key] = t
    except Exception:
        pass
    return prev


def split_name_author(stem: str) -> tuple[str, str]:
    clean = STAMP_RE.sub("", stem).strip()
    if "@" in clean:
        left, right = clean.rsplit("@", 1)
        left, right = left.strip(), right.strip()
        if left and right:
            return left, right[:24]
    return (clean or stem), ""


def main() -> None:
    SHEETS_DIR.mkdir(parents=True, exist_ok=True)
    prev_times = load_previous_times()
    now_ts = int(time.time())
    items = []
    cats_set: list[str] = []

    for root, dirs, files in os.walk(SHEETS_DIR):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for fn in sorted(files):
            if fn.startswith(".") or fn.lower() == "index.json":
                continue
            p = Path(root) / fn
            ext = p.suffix.lower()
            if ext not in VALID_EXTS:
                continue
            raw = p.read_bytes()
            if len(raw) < 14:
                continue

            rel_from_root = p.relative_to(ROOT).as_posix()
            rel_from_sheets = p.relative_to(SHEETS_DIR)
            cat = rel_from_sheets.parts[0] if len(rel_from_sheets.parts) > 1 else DEFAULT_CAT
            if cat not in cats_set:
                cats_set.append(cat)

            sha12 = hashlib.sha1(raw).hexdigest()[:12]
            name, author = split_name_author(p.stem)
            fmt = "json" if ext == ".json" else "mid"

            if fmt == "mid":
                tracks, notes, dur_ms = parse_midi_meta(raw)
            else:
                tracks, notes, dur_ms, json_author = parse_json_meta(raw)
                if not author and json_author:
                    author = json_author

            prev_key = f"{rel_from_root}|{sha12}"
            ts = prev_times.get(prev_key, 0)
            if ts <= 0:
                ts = git_last_commit_time(rel_from_root)
            if ts <= 0:
                ts = int(p.stat().st_mtime) or now_ts

            item = {
                "id": sha12,
                "name": name,
                "cat": cat,
                "ext": fmt,
                "size": len(raw),
                "path": rel_from_root,
                "tracks": tracks,
                "notes": notes,
                "ms": dur_ms,
                "time": ts,
            }
            if author:
                item["author"] = author
            items.append(item)

    items.sort(key=lambda x: (-x["time"], x["name"]))
    payload = {
        "ver": 1,
        "updated": now_ts,
        "count": len(items),
        "categories": cats_set,
        "items": items,
    }

    # Avoid noisy commits if items list didn't change
    if INDEX_PATH.is_file():
        try:
            old = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
            if old.get("items") == items and old.get("ver") == 1:
                print(f"No sheet changes detected ({len(items)} items); keeping index.json as-is.")
                return
        except Exception:
            pass

    INDEX_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    print(f"Generated {INDEX_PATH} with {len(items)} items across {len(cats_set)} categories.")


if __name__ == "__main__":
    main()
