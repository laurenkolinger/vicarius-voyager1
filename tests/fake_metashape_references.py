"""
Module:  tests/fake_metashape_references.py
Purpose: A stand-in for the Metashape module deep enough for the reference
         step (src/reference_seasons.py) and the shared season calls it uses
         (vicarius/_METADATA/3d/seasons/psx_seasons.py). It behaves the way the
         proof of 2026-12-24 found Metashape Professional 2.2.2 behaving
         (/mnt/rip/vicarius_drive/.superpowers/sdd/2026-12-24-version-of-record-in-place/reports/storage_3drives/psx_split_append_proof.md):
           - Document.append(other, chunks=[...]) copies the chunk data into the
             target's <stem>.files folder at once, renumbers keys in append
             order, and raises "Null elevation" when the target was never saved;
           - setting camera.photo.path alone changes memory only: a save keeps
             a changed path only when a changed copy was assigned;
           - photo paths are stored relative to the project file, so a project
             that moves breaks them until the relink pass runs.
         Each chunk carries its data parts with a size in bytes (tie points,
         depth maps, point clouds, models, tiled models, elevations,
         orthomosaics), written as files of that size under <stem>.files/<key>/,
         so a test can measure what an appended reference adds on disk.
         Chunk.remove(items) drops parts; a save removes the folder of a chunk
         the project no longer holds and the files of removed parts.
Inputs:  projects made by make_project(); CALLS records every open, save,
         append and remove in order.
Outputs: <stem>.psx (JSON) and <stem>.files/ under the test's own temporary folder.

Python 3.9 valid, like the code it stands in for.
"""
from __future__ import annotations

import copy
import json
import os
import shutil

NULL_ELEVATION = "Null elevation"
FILES_SUFFIX = ".files"
FAKE_FORMAT = "fake-psx-references-1"
MATRIX_SIDE = 4
IDENTITY = tuple(1.0 if row == col else 0.0 for row in range(MATRIX_SIDE) for col in range(MATRIX_SIDE))
CHUNK_ROOT_FILE = "chunk.json"
# The proof's SCP_T1_2023ann chunk, divided by 100,000 and rounded: tie points
# 242,136,832 bytes, model 1,305,290,187, elevation 3,206,307,680, chunk root
# 141,354 (the proof's table "What changed between a source chunk and its copy").
SCALE = 100_000
PROOF_BYTES = {"tie_points": 242_136_832, "models": 1_305_290_187, "elevations": 3_206_307_680,
               "chunk_root": 141_354}
DEFAULT_BYTES = {name: max(1, value // SCALE) for name, value in PROOF_BYTES.items()}
# The asset lists a Metashape 2.2 chunk keeps, each list holding Part objects.
ASSET_LISTS = ("depth_maps_sets", "point_clouds", "models", "tiled_models", "elevations", "orthomosaics")

CALLS = []


def reset() -> None:
    """Clear the call record (each test starts clean)."""
    CALLS.clear()


class _App:
    """Metashape.app: the reference step sets gpu_mask to 0."""

    gpu_mask = 3
    version = "fake-2.2.2"


app = _App()


class MetaData:
    """Chunk.meta: string values under string keys, read through keys(); `in` is refused."""

    def __init__(self, values=None):
        """Hold a copy of `values`."""
        self._values = dict(values or {})

    def keys(self):
        """The keys in insertion order."""
        return list(self._values.keys())

    def __getitem__(self, key):
        """The value under `key`; KeyError when absent."""
        return self._values[key]

    def __setitem__(self, key, value):
        """Store a string under a string key, as Metashape's metadata does."""
        if not isinstance(key, str) or not isinstance(value, str):
            raise TypeError(f"metadata keys and values are strings, got {key!r}={value!r}")
        self._values[key] = value

    def __contains__(self, key):
        """Refused: Metashape's MetaData is not a dict, so code reads keys() first."""
        raise TypeError("the fake MetaData answers keys(), not 'in'")

    def as_dict(self):
        """A plain copy, for saving."""
        return dict(self._values)


class Photo:
    """Camera.photo: a path and copy()."""

    def __init__(self, path):
        """Hold the absolute path of the frame."""
        self.path = path

    def copy(self):
        """A separate Photo with the same path."""
        return Photo(self.path)


class Camera:
    """One camera: label, key, an alignment or none, and a photo."""

    def __init__(self, label, key, path, aligned):
        """A camera whose photo reads `path`."""
        self.label = label
        self.key = key
        self.transform = IDENTITY if aligned else None
        self._photo = Photo(path) if path else None
        self._stored = path

    @property
    def photo(self):
        """The live photo; changing its path alone is not saved."""
        return self._photo

    @photo.setter
    def photo(self, photo):
        """An assigned photo is kept by the next save."""
        self._photo = photo
        self._stored = photo.path if photo is not None else None


class Marker:
    """A marker: a label and a position."""

    def __init__(self, label, position=(0.0, 0.0, 0.0)):
        """Hold the label and the position."""
        self.label = label
        self.position = tuple(position)


class Scalebar:
    """A scale bar: a label."""

    def __init__(self, label):
        """Hold the label."""
        self.label = label


class Part:
    """One data part of a chunk (a model, an elevation, ...) and its size on disk."""

    def __init__(self, kind, size, textures=0):
        """Hold the kind, the bytes and, for a model, its texture count."""
        self.kind = kind
        self.size = int(size)
        self.textures = [object() for _ in range(textures)]


class TiePoints:
    """chunk.tie_points: a point list and its size on disk."""

    def __init__(self, count, size):
        """Hold `count` points worth `size` bytes."""
        self.points = list(range(count))
        self.size = int(size)


class Matrix:
    """A 4x4 matrix read as m[row, column]."""

    def __init__(self, numbers):
        """Hold 16 numbers in row order."""
        self.numbers = tuple(float(value) for value in numbers)

    def __getitem__(self, index):
        """One element by (row, column)."""
        row, col = index
        return self.numbers[row * MATRIX_SIDE + col]


class ChunkTransform:
    """chunk.transform: its matrix, or None."""

    def __init__(self, numbers):
        """Hold a Matrix of `numbers`, or None."""
        self.matrix = Matrix(numbers) if numbers is not None else None


class Chunk:
    """One chunk with the parts the reference step reads, keeps and drops."""

    def __init__(self, key=0, label="Chunk"):
        """An empty chunk."""
        self.key = key
        self.label = label
        self.enabled = True
        self.meta = MetaData()
        self.cameras = []
        self.markers = []
        self.scalebars = []
        self.tie_points = None
        self.transform = ChunkTransform(None)
        for name in ASSET_LISTS:
            setattr(self, name, [])

    @property
    def model(self):
        """The default model, or None."""
        return self.models[0] if self.models else None

    @property
    def elevation(self):
        """The default elevation, or None."""
        return self.elevations[0] if self.elevations else None

    def remove(self, items):
        """Drop the parts in `items` from their lists (Chunk.remove)."""
        CALLS.append(("remove", self.label, sorted({getattr(item, "kind", type(item).__name__) for item in items})))
        for name in ASSET_LISTS:
            setattr(self, name, [part for part in getattr(self, name) if part not in items])

    def data_bytes(self):
        """The bytes this chunk's data takes on disk."""
        parts = sum(part.size for name in ASSET_LISTS for part in getattr(self, name))
        tie = self.tie_points.size if self.tie_points is not None else 0
        return parts + tie + DEFAULT_BYTES["chunk_root"]


def _files_dir(psx):
    """<stem>.files of a psx path."""
    return os.path.splitext(psx)[0] + FILES_SUFFIX


def _write_chunk_data(psx, chunk):
    """Write the chunk's data parts as files of their size under <stem>.files/<key>/, replacing what was there."""
    folder = os.path.join(_files_dir(psx), str(chunk.key))
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    pieces = [(CHUNK_ROOT_FILE, DEFAULT_BYTES["chunk_root"])]
    if chunk.tie_points is not None:
        pieces.append(("tie_points.bin", chunk.tie_points.size))
    for name in ASSET_LISTS:
        pieces.extend((f"{name}_{index}.bin", part.size) for index, part in enumerate(getattr(chunk, name)))
    for file_name, size in pieces:
        with open(os.path.join(folder, file_name), "wb") as handle:
            handle.write(b"\0" * size)


def _chunk_record(chunk, psx):
    """A chunk as JSON; photo paths relative to the project's folder, as Metashape stores them."""
    base = os.path.dirname(psx)
    cameras = [{"label": c.label, "key": c.key, "aligned": c.transform is not None,
                "photo": os.path.relpath(c._stored, base) if c._stored else None} for c in chunk.cameras]
    matrix = chunk.transform.matrix if chunk.transform is not None else None
    return {"key": chunk.key, "label": chunk.label, "enabled": chunk.enabled, "meta": chunk.meta.as_dict(),
            "cameras": cameras, "markers": [[m.label, list(m.position)] for m in chunk.markers],
            "scalebars": [b.label for b in chunk.scalebars],
            "tie_points": None if chunk.tie_points is None else [len(chunk.tie_points.points), chunk.tie_points.size],
            "assets": {name: [[p.kind, p.size, len(p.textures)] for p in getattr(chunk, name)] for name in ASSET_LISTS},
            "transform": None if matrix is None else list(matrix.numbers)}


def _chunk_from_record(record, psx):
    """A Chunk from its JSON, photo paths resolved against the project's folder."""
    base = os.path.dirname(psx)
    chunk = Chunk(record["key"], record["label"])
    chunk.enabled = record["enabled"]
    chunk.meta = MetaData(record["meta"])
    for cam in record["cameras"]:
        path = os.path.normpath(os.path.join(base, cam["photo"])) if cam["photo"] else None
        chunk.cameras.append(Camera(cam["label"], cam["key"], path, cam["aligned"]))
    chunk.markers = [Marker(label, position) for label, position in record["markers"]]
    chunk.scalebars = [Scalebar(label) for label in record["scalebars"]]
    if record["tie_points"] is not None:
        chunk.tie_points = TiePoints(*record["tie_points"])
    for name in ASSET_LISTS:
        setattr(chunk, name, [Part(kind, size, textures) for kind, size, textures in record["assets"][name]])
    chunk.transform = ChunkTransform(record["transform"])
    return chunk


class Document:
    """A project: chunks, its path and whether it was opened read only."""

    def __init__(self):
        """An empty, unsaved document."""
        self.path = ""
        self.read_only = False
        self.chunks = []
        self._next_key = 0

    def addChunk(self):  # noqa: N802 - Metashape's own name
        """A new empty chunk with the next key."""
        chunk = Chunk(self._next_key, "Chunk %d" % (self._next_key + 1))
        self._next_key += 1
        self.chunks.append(chunk)
        return chunk

    def open(self, path, read_only=False, ignore_lock=False):
        """Read the project at `path`."""
        CALLS.append(("open", path, bool(read_only), bool(ignore_lock)))
        if not os.path.isfile(path):
            raise OSError("Can't open file: No such file or directory (%s)" % path)
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
        if payload.get("format") != FAKE_FORMAT:
            raise OSError("Can't open file: unknown project format (%s)" % path)
        self.chunks = [_chunk_from_record(record, path) for record in payload["chunks"]]
        self._next_key = payload["next_key"]
        self.path = path
        self.read_only = bool(read_only)

    def save(self, path=None, chunks=None):
        """Write the document (or `chunks` of it) to `path`, default its own file."""
        if path is None:
            if not self.path:
                raise RuntimeError("Document has no path; save(path) first")
            if self.read_only:
                raise RuntimeError("Document is opened in read-only mode")
            target = self.path
        else:
            target = path
        chosen = list(self.chunks if chunks is None else chunks)
        CALLS.append(("save", target, [c.label for c in chosen]))
        os.makedirs(_files_dir(target), exist_ok=True)
        keep = {str(c.key) for c in chosen}
        for name in os.listdir(_files_dir(target)):
            if name not in keep:
                shutil.rmtree(os.path.join(_files_dir(target), name))
        for chunk in chosen:
            _write_chunk_data(target, chunk)
        payload = {"format": FAKE_FORMAT, "next_key": self._next_key,
                   "chunks": [_chunk_record(chunk, target) for chunk in chosen]}
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        if chunks is None and path is not None:
            self.path = path
            self.read_only = False

    def append(self, document, chunks=None):
        """Copy the chunks of `document` (or the ones given) in, with new keys, writing their data at once."""
        if not self.path:
            raise Exception(NULL_ELEVATION)  # noqa: TRY002 - Metashape raises a bare Exception
        chosen = list(document.chunks if chunks is None else chunks)
        CALLS.append(("append", document.path, [c.label for c in chosen]))
        for chunk in chosen:
            twin = copy.deepcopy(chunk)
            twin.key = self._next_key
            self._next_key += 1
            self.chunks.append(twin)
            _write_chunk_data(self.path, twin)


def folder_bytes(folder):
    """Every byte under `folder` (0 when it does not exist)."""
    total = 0
    for root, _dirs, files in os.walk(folder):
        total += sum(os.path.getsize(os.path.join(root, name)) for name in files)
    return total


def project_bytes(psx):
    """The bytes of a project: its .psx file and its .files folder."""
    return os.path.getsize(psx) + folder_bytes(_files_dir(psx))


def make_project(psx, specs):
    """Write a project at `psx` from chunk specs and return the path.

    Args:
        psx: absolute path of the new project.
        specs: one dict per chunk: label (str), frames (absolute folder of its
            photos), cameras (int, default 3), aligned (default all), markers
            (int, default 4), scalebars (int, default 2), model (bool, default
            True), elevation (bool, default True), depth_maps (bool, default
            False), point_cloud (bool, default False), orthomosaic (bool,
            default False), tiled_model (bool, default False), meta (dict),
            transform (16 numbers, default the identity).
    """
    doc = Document()
    for spec in specs:
        chunk = doc.addChunk()
        chunk.label = spec["label"]
        count = spec.get("cameras", 3)
        aligned = spec.get("aligned", count)
        for index in range(count):
            name = "%s_%05d.tiff" % (spec["label"], index + 1)
            path = os.path.join(spec["frames"], name) if spec.get("frames") else None
            chunk.cameras.append(Camera("%s_%05d" % (spec["label"], index + 1), index, path, index < aligned))
        chunk.markers = [Marker("target %d" % (1000 + 10 * i), (float(i), 0.0, 0.0))
                         for i in range(spec.get("markers", 4))]
        chunk.scalebars = [Scalebar("bar %d" % i) for i in range(spec.get("scalebars", 2))]
        chunk.tie_points = TiePoints(200, DEFAULT_BYTES["tie_points"])
        if spec.get("model", True):
            chunk.models = [Part("model", DEFAULT_BYTES["models"], textures=1)]
        if spec.get("elevation", True):
            chunk.elevations = [Part("elevation", DEFAULT_BYTES["elevations"])]
        for flag, name, kind in (("depth_maps", "depth_maps_sets", "depth_maps"),
                                 ("point_cloud", "point_clouds", "point_cloud"),
                                 ("orthomosaic", "orthomosaics", "orthomosaic"),
                                 ("tiled_model", "tiled_models", "tiled_model")):
            if spec.get(flag, False):
                setattr(chunk, name, [Part(kind, DEFAULT_BYTES["models"])])
        chunk.transform = ChunkTransform(spec.get("transform", IDENTITY))
        for key, value in (spec.get("meta") or {}).items():
            chunk.meta[key] = value
    doc.save(psx)
    return psx
