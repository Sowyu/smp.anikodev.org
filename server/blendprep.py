#!/usr/bin/env python3
"""Prepare a Minecraft world for terrain regeneration that keeps builds.

Keeps every overworld chunk players have spent at least --ticks near (default
5 minutes), plus a ring of neighbours. Kept chunks get a `blending_data` tag so
the world generator fades new terrain into them instead of leaving a cliff. Every
other chunk is removed from the region files, together with its entity and POI
data, so the server regenerates it with whatever terrain mods are installed.

Usage:
  blendprep.py scan  <dimension_dir>                     # report only, changes nothing
  blendprep.py apply <dimension_dir> [--ticks N] [--ring R] [--sections MIN MAX] [--keep-radius C]

--sections is the dimension's section range for blending: -4 20 for the overworld
(y -64..320), 0 16 for the Nether and End (y 0..256).
--keep-radius always keeps chunks within C chunks of 0,0 (the End's main island).

<dimension_dir> is the folder that holds region/, entities/ and poi/.
Run it only on a copy of the world, with the server stopped.
"""
import io
import os
import struct
import sys
import zlib
import gzip
from collections import Counter

# ---------- NBT ----------
END, BYTE, SHORT, INT, LONG, FLOAT, DOUBLE, BYTE_ARRAY, STRING, LIST, COMPOUND, INT_ARRAY, LONG_ARRAY = range(13)


class Tag:
    __slots__ = ("type", "value", "list_type")

    def __init__(self, type_, value, list_type=END):
        self.type, self.value, self.list_type = type_, value, list_type


def _read_payload(f, t):
    if t == BYTE: return struct.unpack(">b", f.read(1))[0]
    if t == SHORT: return struct.unpack(">h", f.read(2))[0]
    if t == INT: return struct.unpack(">i", f.read(4))[0]
    if t == LONG: return struct.unpack(">q", f.read(8))[0]
    if t == FLOAT: return struct.unpack(">f", f.read(4))[0]
    if t == DOUBLE: return struct.unpack(">d", f.read(8))[0]
    if t == BYTE_ARRAY:
        n = struct.unpack(">i", f.read(4))[0]; return f.read(n)
    if t == STRING:
        n = struct.unpack(">H", f.read(2))[0]; return f.read(n)  # kept as raw modified-UTF-8 bytes
    if t == LIST:
        lt = f.read(1)[0]; n = struct.unpack(">i", f.read(4))[0]
        return Tag(LIST, [Tag(lt, _read_payload(f, lt)) for _ in range(n)], lt)
    if t == COMPOUND:
        d = {}
        while True:
            ct = f.read(1)[0]
            if ct == END: return d
            n = struct.unpack(">H", f.read(2))[0]; name = f.read(n)
            d[name] = Tag(ct, _read_payload(f, ct))
    if t == INT_ARRAY:
        n = struct.unpack(">i", f.read(4))[0]; return f.read(4 * n)
    if t == LONG_ARRAY:
        n = struct.unpack(">i", f.read(4))[0]; return f.read(8 * n)
    raise ValueError(f"bad tag type {t}")


def _unwrap(v):
    return v.value if isinstance(v, Tag) and v.type == LIST else v


def read_nbt(data):
    f = io.BytesIO(data)
    t = f.read(1)[0]
    assert t == COMPOUND, t
    n = struct.unpack(">H", f.read(2))[0]; name = f.read(n)
    return name, _read_payload(f, COMPOUND)


def _write_payload(f, t, v):
    if t == BYTE: f.write(struct.pack(">b", v))
    elif t == SHORT: f.write(struct.pack(">h", v))
    elif t == INT: f.write(struct.pack(">i", v))
    elif t == LONG: f.write(struct.pack(">q", v))
    elif t == FLOAT: f.write(struct.pack(">f", v))
    elif t == DOUBLE: f.write(struct.pack(">d", v))
    elif t == BYTE_ARRAY: f.write(struct.pack(">i", len(v))); f.write(v)
    elif t == STRING: f.write(struct.pack(">H", len(v))); f.write(v)
    elif t == LIST:
        items = v.value
        f.write(bytes([v.list_type if items else (v.list_type or END)])); f.write(struct.pack(">i", len(items)))
        for it in items: _write_payload(f, v.list_type, it.value)
    elif t == COMPOUND:
        for name, tag in v.items():
            f.write(bytes([tag.type])); f.write(struct.pack(">H", len(name))); f.write(name)
            _write_payload(f, tag.type, tag.value)
        f.write(b"\x00")
    elif t == INT_ARRAY: f.write(struct.pack(">i", len(v) // 4)); f.write(v)
    elif t == LONG_ARRAY: f.write(struct.pack(">i", len(v) // 8)); f.write(v)
    else: raise ValueError(t)


def write_nbt(name, root):
    f = io.BytesIO()
    f.write(bytes([COMPOUND])); f.write(struct.pack(">H", len(name))); f.write(name)
    _write_payload(f, COMPOUND, root)
    return f.getvalue()


# ---------- region files ----------
def region_coords(fname):
    _, x, z, _ = fname.split(".")
    return int(x), int(z)


def read_region(path):
    """Returns {(local_x, local_z): (compression_type, raw_bytes)} and timestamps."""
    with open(path, "rb") as fh:
        buf = fh.read()
    chunks, stamps = {}, {}
    if len(buf) < 8192:
        return chunks, stamps
    for i in range(1024):
        loc = struct.unpack(">I", buf[i * 4:i * 4 + 4])[0]
        if loc == 0: continue
        off, cnt = (loc >> 8) * 4096, loc & 0xFF
        length = struct.unpack(">I", buf[off:off + 4])[0]
        ctype = buf[off + 4]
        if ctype & 0x80:
            raise SystemExit(f"{path}: chunk {i} is stored in an external .mcc file; not supported")
        chunks[(i % 32, i // 32)] = (ctype, buf[off + 5:off + 4 + length])
        stamps[(i % 32, i // 32)] = struct.unpack(">I", buf[4096 + i * 4:4096 + i * 4 + 4])[0]
    return chunks, stamps


def decompress(ctype, data):
    if ctype == 1: return gzip.decompress(data)
    if ctype == 2: return zlib.decompress(data)
    if ctype == 3: return data
    raise SystemExit(f"unsupported chunk compression type {ctype} (LZ4 needs region-file-compression=deflate)")


def write_region(path, chunks, stamps):
    """chunks: {(lx, lz): (ctype, compressed_bytes)}. Rewrites the file compactly."""
    header = bytearray(8192)
    body = bytearray()
    sector = 2
    for (lx, lz), (ctype, data) in sorted(chunks.items(), key=lambda kv: kv[0][1] * 32 + kv[0][0]):
        payload = struct.pack(">I", len(data) + 1) + bytes([ctype]) + data
        pad = (-len(payload)) % 4096
        count = (len(payload) + pad) // 4096
        assert count < 256, "chunk too large for one entry"
        i = lz * 32 + lx
        header[i * 4:i * 4 + 4] = struct.pack(">I", (sector << 8) | count)
        header[4096 + i * 4:4096 + i * 4 + 4] = struct.pack(">I", stamps.get((lx, lz), 0))
        body += payload + b"\x00" * pad
        sector += count
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(header); fh.write(body)
    os.replace(tmp, path)


def scan(dim):
    rdir = os.path.join(dim, "region")
    # Player-made blocks can't be told apart from generated ones (villages and ruins have beds,
    # furnaces, signs and pots), so time spent near a chunk is the only signal used.
    info = {}  # (cx, cz) -> (inhabited_ticks, status)
    for fn in sorted(os.listdir(rdir)):
        if not fn.endswith(".mca"): continue
        rx, rz = region_coords(fn)
        chunks, _ = read_region(os.path.join(rdir, fn))
        for (lx, lz), (ctype, data) in chunks.items():
            _, root = read_nbt(decompress(ctype, data))
            inhabited = root[b"InhabitedTime"].value if b"InhabitedTime" in root else 0
            status = root[b"Status"].value if b"Status" in root else b"?"
            info[(rx * 32 + lx, rz * 32 + lz)] = (inhabited, status)
    return info


def choose_keep(info, ticks, ring, keep_radius=0):
    core = {c for c, (inh, st) in info.items() if inh >= ticks}
    core |= {c for c in info if c[0] * c[0] + c[1] * c[1] <= keep_radius * keep_radius}
    keep = set()
    for (cx, cz) in core:
        for dx in range(-ring, ring + 1):
            for dz in range(-ring, ring + 1):
                keep.add((cx + dx, cz + dz))
    return core, keep & set(info)


def apply(dim, keep, min_section, max_section):
    stats = Counter()
    for sub in ("region", "entities", "poi"):
        d = os.path.join(dim, sub)
        if not os.path.isdir(d): continue
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".mca"): continue
            rx, rz = region_coords(fn)
            path = os.path.join(d, fn)
            chunks, stamps = read_region(path)
            out = {}
            for (lx, lz), (ctype, data) in chunks.items():
                c = (rx * 32 + lx, rz * 32 + lz)
                if c not in keep:
                    stats[f"{sub}_deleted"] += 1
                    continue
                if sub == "region":
                    name, root = read_nbt(decompress(ctype, data))
                    root[b"blending_data"] = Tag(COMPOUND, {
                        b"min_section": Tag(INT, min_section),
                        b"max_section": Tag(INT, max_section),
                    })
                    data, ctype = zlib.compress(write_nbt(name, root)), 2
                    stats["region_kept_blended"] += 1
                else:
                    stats[f"{sub}_kept"] += 1
                out[(lx, lz)] = (ctype, data)
            if out:
                write_region(path, out, stamps)
            else:
                os.remove(path); stats[f"{sub}_files_removed"] += 1
    return stats


def main():
    if len(sys.argv) < 3 or sys.argv[1] not in ("scan", "apply"):
        sys.exit(__doc__)
    cmd, dim = sys.argv[1], sys.argv[2]
    args = sys.argv[3:]
    ticks = int(args[args.index("--ticks") + 1]) if "--ticks" in args else 6000  # 5 min of a player nearby
    ring = int(args[args.index("--ring") + 1]) if "--ring" in args else 2
    keep_radius = int(args[args.index("--keep-radius") + 1]) if "--keep-radius" in args else 0
    if "--sections" in args:
        i = args.index("--sections"); min_section, max_section = int(args[i + 1]), int(args[i + 2])
    else:
        min_section, max_section = -4, 20
    info = scan(dim)
    core, keep = choose_keep(info, ticks, ring, keep_radius)
    xs = [c[0] for c in info]; zs = [c[1] for c in info]
    print(f"chunks on disk: {len(info)}  x {min(xs)}..{max(xs)}  z {min(zs)}..{max(zs)}")
    print(f"core (>= {ticks} ticks inhabited): {len(core)}  keep with ring {ring}: {len(keep)}  delete: {len(info) - len(keep)}")
    if cmd == "apply":
        stats = apply(dim, keep, min_section, max_section)
        for k, v in sorted(stats.items()): print(f"{k}: {v}")


if __name__ == "__main__":
    main()
