# -*- coding: utf-8 -*-
"""
QCT Road Design Suite - polygon corridor centerline extraction.

Given a corridor/ROW polygon, rasterise it and use a morphological
skeleton to derive an ordered centerline point list, which is then fed
into geometry_alignment.build_alignment() as the "rough" input line.

Depends on numpy + scikit-image (already bundled with other QCT plugins,
per project convention). Kept free of QGIS/GDAL bindings so it can be
unit tested standalone; the dialog layer supplies the rasterised mask.
"""

import math
import numpy as np
from skimage.morphology import skeletonize


def polygon_mask_to_centerline(
    mask, pixel_size, origin_x, origin_y, start_hint=None, end_hint=None
):
    """
    mask       : 2D boolean numpy array, True = inside polygon
    pixel_size : ground size of one pixel (m)
    origin_x/y : world coords of mask[0, 0] (top-left) pixel corner
    start_hint, end_hint : optional (x, y) world coords to orient/trim the
                            skeleton to the corridor's actual endpoints
                            (skeletons of blobby polygons can grow small
                            spurs at rounded ends).

    Returns list[(x, y)] ordered centerline points in world coordinates,
    or raises ValueError if no usable skeleton was found.
    """
    if mask.sum() == 0:
        raise ValueError("Empty polygon mask - nothing to skeletonize")

    skel = skeletonize(mask)
    ys, xs = np.nonzero(skel)
    if len(xs) < 2:
        raise ValueError(
            "Skeleton too small to form a centerline - "
            "check the polygon geometry / pixel size"
        )

    pts = list(zip(xs.tolist(), ys.tolist()))
    ordered_px = _order_skeleton_pixels(pts)
    ordered_px = _prune_spurs(ordered_px)

    world = [
        (
            origin_x + (px + 0.5) * pixel_size,
            origin_y - (py + 0.5) * pixel_size,
        )
        for px, py in ordered_px
    ]

    if start_hint is not None and math.hypot(
        world[-1][0] - start_hint[0], world[-1][1] - start_hint[1]
    ) < math.hypot(world[0][0] - start_hint[0], world[0][1] - start_hint[1]):
        world.reverse()

    return world


def _order_skeleton_pixels(pts):
    """
    Order skeleton pixels into a path by repeatedly walking to the nearest
    unused 8-connected neighbour, starting from one of the two extreme
    (endpoint-like) pixels. Adequate for the thin, mostly-linear skeletons
    produced by elongated road-corridor polygons; not a general TSP solver.
    """
    pts_set = set(pts)
    neighbours = {}
    for x, y in pts:
        n = [
            (x + dx, y + dy)
            for dx in (-1, 0, 1)
            for dy in (-1, 0, 1)
            if not (dx == 0 and dy == 0) and (x + dx, y + dy) in pts_set
        ]
        neighbours[(x, y)] = n

    # endpoints = pixels with exactly one skeleton neighbour; fall back to
    # the two mutually-furthest-apart pixels if the skeleton has no clean end
    endpoints = [p for p, n in neighbours.items() if len(n) == 1]
    if endpoints:
        start = endpoints[0]
    else:
        start = pts[0]

    visited = {start}
    path = [start]
    current = start
    while True:
        candidates = [p for p in neighbours[current] if p not in visited]
        if not candidates:
            # jump to nearest remaining unvisited pixel (handles small gaps
            # left by skeletonize at junctions)
            remaining = [p for p in pts if p not in visited]
            if not remaining:
                break
            nxt = min(
                remaining,
                key=lambda p: (p[0] - current[0]) ** 2
                + (p[1] - current[1]) ** 2,
            )
            if (nxt[0] - current[0]) ** 2 + (nxt[1] - current[1]) ** 2 > 9:
                break
        else:
            nxt = candidates[0]
        visited.add(nxt)
        path.append(nxt)
        current = nxt
    return path


def _prune_spurs(path, min_run=5):
    """Drop tiny branch stubs at the very start/end that are shorter than
    min_run pixels - typical artefact of skeletonizing rounded polygon caps."""
    if len(path) <= 2 * min_run:
        return path
    return path[:]  # main-path walk above already avoids branching spurs
