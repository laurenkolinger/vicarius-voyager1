"""
Module:  tests/headless/read_chunks.py (test harness; run by Metashape, never by VICARIUS)
Purpose: Read what every chunk of a project holds, read only, and write it as JSON so a test can
         compare it before and after a rebuild: key, label, cameras, aligned cameras, faces,
         models, textures, transform, region, markers, scale bars, and whether depth maps and an elevation
         model are there.
Inputs:  argv: <psx> <output json>. The psx is opened read only with the lock ignored.
Outputs: the JSON file: {"chunks": [ {...}, ... ]} in project order.
Launch:  metashape -r read_chunks.py <psx> <out.json> -platform offscreen

Python 3.9 (Metashape's).
"""
import json
import os
import sys

import Metashape

ROUND_DIGITS = 9


def numbers(sequence):
    """A Metashape Vector or Matrix as a flat list of rounded floats."""
    flat = []
    for row in sequence:
        try:
            flat.extend(list(row))
        except TypeError:
            flat.append(row)
    return [round(float(x), ROUND_DIGITS) for x in flat]


def read_marker(marker):
    """The key, label, position and projection count of a marker."""
    position = marker.position
    return {"key": marker.key, "label": marker.label,
            "position": numbers([position]) if position is not None else None,
            "projections": sum(1 for _ in marker.projections.keys())}


def read_chunk(chunk):
    """Everything the comparison reads from one chunk."""
    model = chunk.model
    region = chunk.region
    matrix = chunk.transform.matrix
    return {
        "key": chunk.key, "label": chunk.label, "cameras": len(chunk.cameras),
        "aligned": len([c for c in chunk.cameras if c.transform]),
        "faces": len(model.faces) if model else None, "textures": len(model.textures) if model else 0,
        "models": len(chunk.models),
        "transform": numbers([list(matrix.row(i)) for i in range(4)]) if matrix else None,
        "region": {"center": numbers([region.center]), "size": numbers([region.size]),
                   "rot": numbers([list(region.rot.row(i)) for i in range(3)])},
        "markers": [read_marker(m) for m in chunk.markers],
        "scale_bars": [{"markers": [bar.point0.key, bar.point1.key], "distance_m": bar.reference.distance}
                       for bar in chunk.scalebars],
        "depth_maps": bool(getattr(chunk, "depth_maps", None) or getattr(chunk, "depth_maps_sets", None)),
        "elevation": chunk.elevation is not None,
        "tie_points": len(chunk.tie_points.points) if chunk.tie_points else 0,
    }


def main(argv):
    """Open argv[1] read only and write the chunks to argv[2].

    Raises:
        ValueError: for bad arguments.
    """
    if len(argv) != 3 or not os.path.isabs(argv[1]) or not os.path.isabs(argv[2]):
        raise ValueError("expected <absolute psx> <absolute output json>, got %r" % (argv[1:],))
    Metashape.app.gpu_mask = 0
    doc = Metashape.Document()
    doc.open(argv[1], read_only=True, ignore_lock=True)
    with open(argv[2], "w", encoding="utf-8") as fh:
        json.dump({"chunks": [read_chunk(c) for c in doc.chunks]}, fh, indent=1)


if __name__ == "__main__":
    main(sys.argv)
