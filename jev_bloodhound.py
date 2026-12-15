"""
jev_bloodhound.py: find the @typesafeai logo with Jev, by sniffing instead of scanning.

No sliding window, no template matching, no CV model. Jev is the only thing
that ever looks at pixels. Code never looks at the picture; it only keeps a
probability map and decides where Jev should look next.

How it works
  1. Show Jev the target in the haystack's own two colors, measured from the images.
  2. Sweep: cover the field in overlapping close-up tiles and ask one Noul per
     tile ("is the logo here?"), sent as several requests in parallel.
  3. Rank tiles against each other (Jev's scores shift with context, so code
     never trusts a fixed cutoff) and push the hot ones onto a best-first frontier.
  4. Zoom: split the hottest tile into smaller tiles and sniff again. A tile's
     score is its parent's score times how much hotter it is than its siblings,
     so the scent gets stronger along the right trail.
  5. When the region is small, ask a Box for exact bounds on a square crop.
  6. Police lineup: Jev judges the crop next to 5 random crops from the same
     image. The candidate must clearly beat them all, or the dog backtracks to
     the next-hottest tile on the frontier.

Judgments from Jev, decisions in code: every threshold and branch lives here.

Usage
  pip install typesafe-sdk pillow
  export TYPESAFE_API_KEY=...
  python jev_bloodhound.py haystack.png logo.jpg
"""

from __future__ import annotations

import heapq
import random
from concurrent.futures import ThreadPoolExecutor
import io
import json
import sys
import time
from dataclasses import dataclass, field

from PIL import Image, ImageDraw
from typesafe_sdk import Box, Image as TSImage, Noul, TypeSafeClient

# ---------------------------------------------------------------- questions
# All wording lives here so it can be audited and tuned in one place.

# Nothing here describes the logo or the puzzle. Jev only ever gets the
# reference image and generic wording, so the same code works for any
# logo hidden in any image.

def q_contains(tile_key: str) -> Noul:
    return Noul(
        instructions=f"Does `{tile_key}` contain the logo shown in `reference`?",
        criteria={
            "true": f"the exact logo from `reference` appears somewhere in `{tile_key}`, at any size",
            "false": f"`{tile_key}` only has other shapes, even ones that look similar",
        },
    )

def q_locate(ref: TSImage) -> Box:
    return Box(instructions=["The logo shown in this picture:", ref])

def q_verify(key: str) -> Noul:
    return Noul(
        instructions=f"Is `{key}` the same logo as `reference`?",
        criteria={
            "true": f"`{key}` is the exact logo from `reference`",
            "false": f"`{key}` is a different shape that only looks similar",
        },
    )

# ------------------------------------------------------------------ knobs
KEEP_RATIO = 0.75           # keep tiles scoring at least 75% of the round's best
VERIFY_HALF = 40            # half-size of the verification crop, in image px
LINEUP = 5                  # random look-alike crops the candidate must beat
LINEUP_MARGIN = 0.12        # how far ahead of the best stranger it must be
LEAF_SIZE = 200             # region side (px) at which we stop zooming and Box it
BOX_SIDE = 300              # Box is most accurate on a square crop about this size
GRID = (3, 2)               # tiles per region (cols, rows)
OVERLAP = 0.25              # tiles overlap so the logo never gets cut in half
TILE_PX = 784               # long side each tile is sent at (API allows 280..1568)
MAX_CALLS = 24
SWEEP_TILE = (267, 307)      # first-pass tile size: close enough that Jev can see a small logo
BATCH = 6                   # tiles per request (keeps each request under the token limit)

# ------------------------------------------------------------------ helpers
@dataclass(order=True)
class Region:
    neg_score: float
    box: tuple[int, int, int, int] = field(compare=False)   # x0, y0, x1, y1
    depth: int = field(compare=False, default=0)

def to_asset(img: Image.Image, long_side: int = TILE_PX) -> TSImage:
    w, h = img.size
    s = long_side / max(w, h)
    nw, nh = max(280, round(w * s)), max(280, round(h * s))
    buf = io.BytesIO()
    img.resize((nw, nh), Image.LANCZOS).convert("RGB").save(buf, "PNG")
    return TSImage(buf.getvalue())

def reference_in_haystack_palette(logo: Image.Image, haystack: Image.Image) -> Image.Image:
    """Repaint the logo in the haystack's two dominant colors, measured from the images.

    Logo: its most common color is background, the rest is the mark.
    Haystack: its most common color is background, the second is foreground.
    No colors or thresholds are assumed.
    """
    def two_colors(img):
        q = img.convert("RGB").quantize(colors=2, method=Image.Quantize.MEDIANCUT)
        counts = sorted(q.getcolors(), reverse=True)                # [(count, idx), ...]
        pal = q.getpalette()
        rgb = [tuple(pal[i * 3:i * 3 + 3]) for _, i in counts]
        return q, [i for _, i in counts], rgb

    lq, lidx, _ = two_colors(logo)
    _, _, (hay_bg, hay_fg) = two_colors(haystack)
    mask = lq.point(lambda v: 255 if v == lidx[1] else 0, mode="L")  # the logo's minority color
    out = Image.new("RGB", logo.size, hay_bg)
    out.paste(Image.new("RGB", logo.size, hay_fg), mask=mask)
    return out

def split(box, cols, rows, overlap):
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    tw, th = w / (cols - (cols - 1) * overlap), h / (rows - (rows - 1) * overlap)
    tiles = []
    for r in range(rows):
        for c in range(cols):
            tx = x0 + c * tw * (1 - overlap)
            ty = y0 + r * th * (1 - overlap)
            tiles.append((round(tx), round(ty), round(min(tx + tw, x1)), round(min(ty + th, y1))))
    return tiles

# ------------------------------------------------------------------ search
class Bloodhound:
    def __init__(self, haystack: Image.Image, logo: Image.Image, client: TypeSafeClient):
        self.hay = haystack.convert("RGB")
        self.ref_img = reference_in_haystack_palette(logo, self.hay)
        self.ref = to_asset(self.ref_img, 400)
        self.client = client
        self.calls = 0
        self.log: list[dict] = []

    def ask(self, state, questions):
        self.calls += 1
        t = time.perf_counter()
        res = self.client.system_one(
            state=state, questions=questions, model="jev-latest",
            extra_headers={"TypeSafe-Danger-Zone-Images": "true"},
        )
        ms = (time.perf_counter() - t) * 1000
        return res, ms

    def sweep(self) -> list[Region]:
        """First pass over the whole field: many tiles, several requests at once."""
        W, H = self.hay.size
        tw, th = SWEEP_TILE
        cols = max(1, round((W - tw * OVERLAP) / (tw * (1 - OVERLAP))))
        rows = max(1, round((H - th * OVERLAP) / (th * (1 - OVERLAP))))
        tiles = split((0, 0, W, H), cols, rows, OVERLAP)
        batches = [tiles[i:i + BATCH] for i in range(0, len(tiles), BATCH)]

        def one(batch):
            state = {"reference": self.ref, "tiles": {f"t{i}": to_asset(self.hay.crop(t)) for i, t in enumerate(batch)}}
            res, ms = self.ask(state, {f"t{i}": q_contains(f"tiles.t{i}") for i in range(len(batch))})
            return [res.answers[f"t{i}"].noul for i in range(len(batch))], ms

        t = time.perf_counter()
        with ThreadPoolExecutor(len(batches)) as pool:
            out = list(pool.map(one, batches))
        p = [x for ps, _ in out for x in ps]
        self.log.append({"step": "sniff", "region": (0, 0, W, H), "tiles": tiles, "noul": [round(x, 3) for x in p],
                         "ms": round((time.perf_counter() - t) * 1000), "requests": len(batches)})
        mean = sum(p) / len(p)
        keep = max(p) * KEEP_RATIO
        return [Region(-(pi / mean), tiles[i], 1) for i, pi in enumerate(p) if pi >= keep]

    def sniff(self, region: Region) -> list[Region]:
        """One request: a Noul per tile. Returns child regions scored by posterior."""
        tiles = split(region.box, *GRID, OVERLAP)
        state = {"reference": self.ref}
        qs = {}
        for i, t in enumerate(tiles):
            key = f"tiles.t{i}"
            state.setdefault("tiles", {})[f"t{i}"] = to_asset(self.hay.crop(t))
            qs[f"t{i}"] = q_contains(key)
        res, ms = self.ask(state, qs)
        p = [res.answers[f"t{i}"].noul for i in range(len(tiles))]

        # Evidence update: a tile's score is its parent's score times how much hotter
        # it is than the round's average. Hot trails get stronger as the dog goes
        # deeper; cold ones fade, so best-first search follows the scent.
        mean = sum(p) / len(p) or 1e-9
        post = [-region.neg_score * (pi / mean) for pi in p]

        self.log.append({"step": "sniff", "region": region.box, "tiles": tiles,
                         "noul": [round(x, 3) for x in p], "ms": round(ms)})
        # Wide views give weak, flat probabilities, so rank tiles against each other
        # instead of using a fixed cutoff. Keep the hot ones; the frontier keeps the
        # rest of the ranking for backtracking.
        keep = max(p) * KEEP_RATIO
        return [Region(-post[i], tiles[i], region.depth + 1) for i in range(len(tiles)) if p[i] >= keep]

    def pinpoint(self, region: Region):
        """Box the logo inside a small region, then verify the crop."""
        # Box on a square around the region's center: Box is most accurate there.
        W, H = self.hay.size
        cx, cy = (region.box[0] + region.box[2]) / 2, (region.box[1] + region.box[3]) / 2
        side = max(BOX_SIDE, region.box[2] - region.box[0], region.box[3] - region.box[1])
        x0 = round(min(max(cx - side / 2, 0), W - side)); y0 = round(min(max(cy - side / 2, 0), H - side))
        x1, y1 = x0 + side, y0 + side
        res, ms = self.ask(to_asset(self.hay.crop((x0, y0, x1, y1))), {"logo": q_locate(self.ref)})
        b = res.answers["logo"].box
        w, h = x1 - x0, y1 - y0
        hit = (x0 + b.left * w, y0 + b.top * h, x0 + b.right * w, y0 + b.bottom * h)

        # Check an 80px-or-larger square around the box: tight crops lose context.
        hx, hy = (hit[0] + hit[2]) / 2, (hit[1] + hit[3]) / 2
        r = max(VERIFY_HALF, 0.75 * max(hit[2] - hit[0], hit[3] - hit[1]))
        crop = self.hay.crop((round(hx - r), round(hy - r), round(hx + r), round(hy + r)))

        # Police lineup: the candidate and a few random crops of the same size from the
        # same image, all judged in one request. Jev's scores shift with context, so
        # the candidate has to beat the strangers, not a fixed number.
        rng = random.Random(f"{hx:.0f},{hy:.0f}")
        lineup = {"candidate": to_asset(crop, 400)}
        for i in range(LINEUP):
            sx, sy = rng.uniform(r, W - r), rng.uniform(r, H - r)
            lineup[f"s{i}"] = to_asset(self.hay.crop((round(sx - r), round(sy - r), round(sx + r), round(sy + r))), 400)
        res2, ms2 = self.ask({"reference": self.ref, "lineup": lineup},
                             {k: q_verify(f"lineup.{k}") for k in lineup})
        v = res2.answers["candidate"].noul
        best_stranger = max(res2.answers[f"s{i}"].noul for i in range(LINEUP))
        passed = v >= best_stranger + LINEUP_MARGIN
        self.log.append({"step": "pinpoint", "region": (x0, y0, x1, y1), "box": [round(x) for x in hit],
                         "verify": round(v, 3), "stranger": round(best_stranger, 3), "pass": passed, "ms": round(ms + ms2)})
        return hit, (v if passed else 0.0)

    def hunt(self):
        W, H = self.hay.size
        frontier = self.sweep()
        heapq.heapify(frontier)
        while frontier and self.calls < MAX_CALLS:
            region = heapq.heappop(frontier)
            x0, y0, x1, y1 = region.box
            if max(x1 - x0, y1 - y0) <= LEAF_SIZE:
                hit, v = self.pinpoint(region)
                if v > 0:
                    return hit, v
                continue                       # decoy: backtrack to next-hottest region
            for child in self.sniff(region):
                heapq.heappush(frontier, child)
        return None, 0.0

# ------------------------------------------------------------------ main
def main(hay_path: str, logo_path: str):
    hay, logo = Image.open(hay_path), Image.open(logo_path)
    with TypeSafeClient() as client:
        dog = Bloodhound(hay, logo, client)
        t = time.perf_counter()
        hit, v = dog.hunt()
        total = time.perf_counter() - t

    for row in dog.log:
        print(json.dumps(row))
    if not hit:
        print("lost the scent")
        return 1
    cx, cy = (hit[0] + hit[2]) / 2, (hit[1] + hit[3]) / 2
    print(f"\nfound @typesafeai at ({cx:.0f}, {cy:.0f})  verify={v:.2f}  "
          f"jev_calls={dog.calls}  wall={total:.2f}s")

    out = hay.convert("RGB")
    d = ImageDraw.Draw(out)
    for row in dog.log:                       # the scent trail
        d.rectangle(row["region"], outline=(90, 90, 90), width=1)
    d.ellipse((cx - 40, cy - 40, cx + 40, cy + 40), outline=(0, 255, 140), width=4)
    out.save("found.png")
    with open("trail.json", "w") as f:           # replay this in dog.html
        json.dump({"size": hay.size, "log": dog.log, "found": [cx, cy], "verify": v}, f)
    print("wrote found.png and trail.json")
    return 0

if __name__ == "__main__":
    sys.exit(main(*(sys.argv[1:3] or ["haystack.png", "logo.jpg"])))
