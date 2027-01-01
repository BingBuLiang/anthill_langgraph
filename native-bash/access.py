"""Collect only candidate files accessed during one DSH command inside Linux."""

import ctypes
import json
import os
import struct
import sys

# Linux inotify.h. Watch authorized source directories, never private work files.
ACCESS, OVERFLOW, IGNORED, DIRECTORY = 1, 0x4000, 0x8000, 0x40000000


def collect():
    libc = ctypes.CDLL(None)
    fd = libc.inotify_init1(os.O_NONBLOCK)
    if fd < 0:
        return None
    devices = {}
    for entry in os.scandir("/workspace/observations"):
        if entry.is_dir(follow_symlinks=False):
            wd = libc.inotify_add_watch(fd, os.fsencode(entry.path), ACCESS)
            if wd < 0:
                return None
            devices[wd] = entry.name
    # Watch the directory so atomic replacements do not invalidate the watch.
    evidence = "/workspace/evidence"
    if os.path.isdir(evidence):
        wd = libc.inotify_add_watch(fd, os.fsencode(evidence), ACCESS)
        if wd < 0:
            return None
        devices[wd] = evidence
    print("ready", flush=True)
    sys.stdin.readline()
    paths = set()
    while True:
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return sorted(paths)
        offset = 0
        while offset < len(data):
            wd, mask, _, size = struct.unpack_from("iIII", data, offset)
            offset += 16
            name = data[offset : offset + size].rstrip(b"\0")
            offset += size
            if mask & (OVERFLOW | IGNORED) or wd not in devices:
                return None
            if name and not mask & DIRECTORY:
                if devices[wd] == evidence and name != b"evidence.json":
                    continue
                paths.add(devices[wd] + "/" + os.fsdecode(name))
                if len(paths) > 64:
                    return None


print(json.dumps(collect()))
