"""Add elevation to map-data.json (run after add_signals.py, before pack_map.py).

Elevation comes from the Terrain Tiles on AWS Open Data (Terrarium PNGs, z13: about 15 m a pixel; SRTM,
EU-DEM and Canada's CDEM underneath), sampled bilinearly every SAMPLE_M along each edge.

Bridges: a DEM has the river under a bridge, not the deck. Nodes inside water polygons take the average
elevation of their neighbours (relaxed until it settles), and edges that cross water run straight from
one end's elevation to the other's instead of following the ground.

    python3 add_elevation.py map-data.json [tile cache dir]

Writes into the JSON: "elev": per node, elevation in decimetres; "climb": per edge, [up, down] in
decimetres going from the edge's first node to its second (the page swaps them the other way).
"""
import sys, os, json, math, io, collections
import numpy as np
import requests
from PIL import Image

MAP = sys.argv[1]
CACHE = sys.argv[2] if len(sys.argv) > 2 else "/tmp/terrarium"
Z = 13
SAMPLE_M = 10
NOISE_M = 1.0  # changes smaller than this, back and forth, are DEM noise, not hills
URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"

d = json.load(open(MAP, encoding="utf-8"))
LON0, LAT0 = d["origin"]
Q = d["scale"]
MX, MY = 111320 * math.cos(math.radians(d.get("lat0", 45.46))), 110540
os.makedirs(CACHE, exist_ok=True)


def tile_xy(lon, lat):
    n = 2 ** Z
    x = (lon + 180) / 360 * n
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return x, y


tiles = {}


def tile(tx, ty):
    if (tx, ty) not in tiles:
        path = f"{CACHE}/{Z}_{tx}_{ty}.png"
        if not os.path.exists(path):
            r = requests.get(URL.format(z=Z, x=tx, y=ty), timeout=60)
            r.raise_for_status()
            open(path, "wb").write(r.content)
        a = np.asarray(Image.open(path).convert("RGB"), dtype=np.float64)
        tiles[(tx, ty)] = a[:, :, 0] * 256 + a[:, :, 1] + a[:, :, 2] / 256 - 32768
    return tiles[(tx, ty)]


def px(gx, gy):
    """Elevation at global pixel (gx, gy) of zoom Z."""
    tx, ty = gx // 256, gy // 256
    return tile(tx, ty)[gy % 256, gx % 256]


def elev(qx, qy):
    """Bilinear elevation (m) at map units (1e-5 degree from the origin)."""
    x, y = tile_xy(LON0 + qx / Q, LAT0 + qy / Q)
    x, y = x * 256 - 0.5, y * 256 - 0.5
    x0, y0 = int(math.floor(x)), int(math.floor(y))
    fx, fy = x - x0, y - y0
    return ((px(x0, y0) * (1 - fx) + px(x0 + 1, y0) * fx) * (1 - fy)
            + (px(x0, y0 + 1) * (1 - fx) + px(x0 + 1, y0 + 1) * fx) * fy)


# --- water polygons (to spot bridges), as shapely geometry in map units
import shapely
from shapely.geometry import Polygon, LineString, Point
from shapely.strtree import STRtree


def rings(p):
    out = []
    for r in p:
        x = y = 0
        pts = []
        for i in range(0, len(r), 2):
            x += r[i]; y += r[i + 1]
            pts.append((x, y))
        out.append(pts)
    return out


water = []
for p in d["water"]:
    rs = rings(p)
    if len(rs[0]) >= 3:
        g = Polygon(rs[0], [r for r in rs[1:] if len(r) >= 3]).buffer(0)
        if not g.is_empty:
            water.append(g)
wtree = STRtree(water)


def in_water(g):
    return any(water[i].intersects(g) for i in wtree.query(g))


# --- nodes
nodes = np.asarray(d["nodes"], dtype=np.int64).reshape(-1, 2)
n = len(nodes)
ne = np.array([elev(x, y) for x, y in nodes])
wet = np.array([in_water(Point(x, y)) for x, y in nodes])
print(n, "nodes,", int(wet.sum()), "in water (bridges)")

E = d["edges"]
m = len(E) // 5
ea, eb = E[0::5], E[1::5]
nbrs = collections.defaultdict(list)
for a, b in zip(ea, eb):
    if a != b:
        nbrs[a].append(b); nbrs[b].append(a)
# Fill bridge nodes from their neighbours (Laplace relaxation, dry nodes fixed).
wi = np.nonzero(wet)[0]
if len(wi):
    dry = ne[~wet]
    ne[wet] = float(np.median(dry)) if len(dry) else 0
    for _ in range(400):
        delta = 0
        for i in wi:
            nb = nbrs.get(int(i))
            if nb:
                v = float(np.mean(ne[nb]))
                delta = max(delta, abs(v - ne[i])); ne[i] = v
        if delta < 0.05:
            break


# --- edges: profile along the geometry, climb in each direction
def profile(e):
    a, b = ea[e], eb[e]
    x, y = int(nodes[a][0]), int(nodes[a][1])
    pts = [(x, y)]
    g = d["geom"][e]
    for i in range(0, len(g), 2):
        x += g[i]; y += g[i + 1]
        pts.append((x, y))
    pts.append((int(nodes[b][0]), int(nodes[b][1])))
    if len(pts) >= 2 and in_water(LineString(pts) if len(set(pts)) > 1 else Point(pts[0])):
        return [ne[a], ne[b]]  # bridge: straight from one end to the other
    zs = [ne[a]]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        L = math.hypot((x1 - x0) / Q * MX, (y1 - y0) / Q * MY)
        k = max(1, int(L // SAMPLE_M))
        for j in range(1, k + 1):
            t = j / k
            zs.append(elev(x0 + (x1 - x0) * t, y0 + (y1 - y0) * t))
    zs[-1] = ne[b]
    return zs


def climb(zs):
    """Total up and down (m), ignoring wiggles smaller than NOISE_M."""
    up = dn = 0.0
    ref = zs[0]
    for z in zs[1:]:
        if z - ref >= NOISE_M:
            up += z - ref; ref = z
        elif ref - z >= NOISE_M:
            dn += ref - z; ref = z
    last = zs[-1] - ref  # what's left below the threshold at the end still counts, so a->b nets out
    if last > 0: up += last
    else: dn -= last
    return up, dn


cl = []
for e in range(m):
    up, dn = climb(profile(e))
    cl += [min(65535, round(up * 10)), min(65535, round(dn * 10))]
    if e % 50000 == 0:
        print(f"edge {e}/{m}")

d["elev"] = [int(round(z * 10)) for z in ne]
d["climb"] = cl
d["source"] = d["source"].split("; elevation")[0] + "; elevation from Terrain Tiles on AWS (SRTM, EU-DEM, CDEM)"
with open(MAP, "w", encoding="utf-8") as f:
    json.dump(d, f, separators=(",", ":"), ensure_ascii=False)
print(f"wrote {MAP}: elevation {ne.min():.0f}–{ne.max():.0f} m, {len(tiles)} tiles")
