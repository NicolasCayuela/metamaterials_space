"""Generate optimized static assets from the raw files in data/:
  1. data/tiles/index.json + data/tiles/top.txt + data/tiles/NNN.txt
     Balanced spatial quadtree tiles combining title + DOI per paper so
     hovering/clicking a zoomed-in neighborhood hits one small (~55 KB gz)
     tile instead of multiple ~870 KB citation-ordered title chunks + 14 MB dois.txt.
  2. data/contours.bin
     Compact binary isolines (Uint16 quantized to bbox), ~4.1x smaller than
     contours.json and uploaded directly as binary attributes to deck.gl PathLayer.
  3. data/cits16.bin
     Lossless Uint16 citation counts (when max citations <= 65535), 2x smaller
     than cits.bin.

Re-run after re-baking raw data:
    python tools/optimize_assets.py
"""
import json
import os
import struct
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
TILES_DIR = os.path.join(DATA, "tiles")

MAX_LEAF = 3000
MAX_DEPTH = 8
TOP_N = 1200


def build_spatial_tiles(meta):
    os.makedirs(TILES_DIR, exist_ok=True)
    n = meta["count"]
    rec = meta.get("record_bytes", 16)
    x0, y0, x1, y1 = meta["bbox"]
    w, h = x1 - x0, y1 - y0

    raw = open(os.path.join(DATA, meta["chunks"][0]), "rb").read()
    assert len(raw) == n * rec, f"Expected {n*rec} bytes, got {len(raw)}"

    # Extract uint16 x, y and compute exact Float32 round-tripped u16 coordinates
    # matching what the browser computes from Float32Array positions.
    arr = np.frombuffer(raw, dtype=np.uint8).reshape(n, rec)
    u16 = np.frombuffer(arr[:, :4].tobytes(), dtype="<u2").reshape(n, 2)
    px_f32 = (x0 + (u16[:, 0].astype(np.float64) / 65535.0) * w).astype(np.float32)
    py_f32 = (y0 + (u16[:, 1].astype(np.float64) / 65535.0) * h).astype(np.float32)
    ux_rt = np.clip(np.rint(((px_f32.astype(np.float64) - x0) / w) * 65535.0), 0, 65535).astype(np.int32)
    uy_rt = np.clip(np.rint(((py_f32.astype(np.float64) - y0) / h) * 65535.0), 0, 65535).astype(np.int32)
    # Build the quadtree on the Float32 round-tripped coordinates so client-side
    # lookup from Float32Array `positions` is guaranteed 100.00% exact.
    xs = ux_rt
    ys = uy_rt

    nodes = []  # flat [mx, my, c0, c1, c2, c3, ...]
    leaves = []  # list of numpy index arrays

    def split(idxs, bx0, by0, bx1, by1, depth):
        if len(idxs) <= MAX_LEAF or depth >= MAX_DEPTH:
            tid = len(leaves)
            leaves.append(idxs)
            return -tid - 2  # leaf sentinel: tileId = -val - 2
        node_idx = len(nodes) // 6
        nodes.extend([0, 0, -1, -1, -1, -1])
        mx = (bx0 + bx1) // 2
        my = (by0 + by1) // 2
        nodes[node_idx * 6] = int(mx)
        nodes[node_idx * 6 + 1] = int(my)

        gx = xs[idxs] >= mx
        gy = ys[idxs] >= my
        boxes = [
            (bx0, by0, mx, my),
            (mx, by0, bx1, my),
            (bx0, my, mx, by1),
            (mx, my, bx1, by1),
        ]
        masks = [(~gx) & (~gy), gx & (~gy), (~gx) & gy, gx & gy]
        for q in range(4):
            sub = idxs[masks[q]]
            if len(sub) > 0:
                child = split(sub, *boxes[q], depth + 1)
                nodes[node_idx * 6 + 2 + q] = child
        return node_idx

    root = split(np.arange(n, dtype=np.int32), 0, 0, 65536, 65536, 0)
    assert root == 0

    titles = open(os.path.join(DATA, "titles.txt"), encoding="utf-8", newline="\n").read().split("\n")
    dois = open(os.path.join(DATA, "dois.txt"), encoding="utf-8", newline="\n").read().split("\n")
    assert len(titles) >= n and len(dois) >= n

    def fmt_line(i):
        t = titles[i].replace("\t", " ").replace("\r", "")
        d = dois[i].strip().replace("\t", "").replace("\r", "")
        return f"{i}\t{t}\t{d}" if d else f"{i}\t{t}"

    # Remove any old tile txt files if re-running with a different tile count
    for fn in os.listdir(TILES_DIR):
        if fn.endswith(".txt"):
            os.remove(os.path.join(TILES_DIR, fn))

    # Write top-cited papers file (covers all beacons + top papers)
    top_count = min(TOP_N, n)
    top_path = os.path.join(TILES_DIR, "top.txt")
    with open(top_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(fmt_line(i) for i in range(top_count)))

    # Write spatial tiles
    total_bytes = 0
    sizes = []
    for tid, idxs in enumerate(leaves):
        p = os.path.join(TILES_DIR, f"{tid:03d}.txt")
        content = "\n".join(fmt_line(int(i)) for i in idxs)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        sz = os.path.getsize(p)
        total_bytes += sz
        sizes.append(sz)

    idx_path = os.path.join(TILES_DIR, "index.json")
    with open(idx_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"v": 1, "top": top_count, "tiles": len(leaves), "nodes": nodes}, f, separators=(",", ":"))

    # Self-verify 100% lookup accuracy on all 614,939 points
    for i in range(0, n, 1):
        ux, uy = int(xs[i]), int(ys[i])
        nd = 0
        while nd >= 0:
            b = nd * 6
            q = (1 if ux >= nodes[b] else 0) | (2 if uy >= nodes[b + 1] else 0)
            nd = nodes[b + 2 + q]
        tid = -nd - 2
        assert 0 <= tid < len(leaves), f"Bad tile {tid} for point {i}"

    sizes.sort()
    print(
        f"Tiles: {len(leaves)} spatial tiles, index={os.path.getsize(idx_path)} B, "
        f"top.txt={os.path.getsize(top_path)/1024:.1f} KB, "
        f"tile median={sizes[len(sizes)//2]/1024:.1f} KB, max={sizes[-1]/1024:.1f} KB, "
        f"verified 100% of {n} points"
    )


def build_contours_bin(meta):
    src = os.path.join(DATA, "contours.json")
    if not os.path.exists(src):
        return
    contours = json.load(open(src, encoding="utf-8"))
    x0, y0, x1, y1 = meta["bbox"]
    w, h = x1 - x0, y1 - y0

    n_paths = len(contours)
    start_indices = np.empty(n_paths + 1, dtype="<u4")
    levels = np.empty(n_paths, dtype=np.uint8)
    verts_list = []
    cur = 0
    for i, c in enumerate(contours):
        pts = c["p"]
        start_indices[i] = cur
        levels[i] = min(255, max(0, int(c.get("l", 0))))
        cur += len(pts)
        verts_list.append(pts)
    start_indices[n_paths] = cur

    all_pts = np.array([pt for pts in verts_list for pt in pts], dtype=np.float64)
    ux = np.clip(np.rint(((all_pts[:, 0] - x0) / w) * 65535.0), 0, 65535).astype("<u2")
    uy = np.clip(np.rint(((all_pts[:, 1] - y0) / h) * 65535.0), 0, 65535).astype("<u2")
    verts = np.empty((cur, 2), dtype="<u2")
    verts[:, 0] = ux
    verts[:, 1] = uy

    # Pad levels to 4-byte boundary so verts stays 2/4-byte aligned
    pad_len = (-n_paths) & 3
    out_path = os.path.join(DATA, "contours.bin")
    with open(out_path, "wb") as f:
        f.write(struct.pack("<4sIIffff", b"CNTR", n_paths, cur, x0, y0, x1, y1))
        f.write(start_indices.tobytes())
        f.write(levels.tobytes())
        if pad_len:
            f.write(b"\x00" * pad_len)
        f.write(verts.tobytes())

    print(
        f"Contours: {n_paths} paths, {cur} verts -> {os.path.getsize(out_path)/1024:.1f} KB "
        f"(was {os.path.getsize(src)/1024:.1f} KB JSON)"
    )


def build_cits16():
    src = os.path.join(DATA, "cits.bin")
    if not os.path.exists(src):
        return
    arr = np.fromfile(src, dtype="<u4")
    mx = int(arr.max()) if len(arr) else 0
    if mx > 65535:
        print(f"cits16 skipped: max={mx} > 65535")
        return
    out_path = os.path.join(DATA, "cits16.bin")
    arr.astype("<u2").tofile(out_path)
    print(
        f"cits16.bin: {len(arr)} entries (max={mx}) -> {os.path.getsize(out_path)/1024:.1f} KB "
        f"(was {os.path.getsize(src)/1024:.1f} KB)"
    )


def main():
    meta = json.load(open(os.path.join(DATA, "meta.json"), encoding="utf-8"))
    build_spatial_tiles(meta)
    build_contours_bin(meta)
    build_cits16()


if __name__ == "__main__":
    main()
