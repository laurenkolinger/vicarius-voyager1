"""
Module:  tests/metashape_standin.py
Purpose: A recording stand-in for the Metashape module, so step 1 can run end to
         end in a test without Metashape, a graphics card or a photo. Every call
         on a chunk, a document, a tie point filter, a model and the app (each
         gpu_mask and cpu_enable set included) is appended to a log as
         [name, args, kwargs], in order. A progress callback is written as
         "<progress>", a Metashape constant as its name, a time as "<time>" and
         the project folder as "<project>". A ChunkScript says what the stand-in
         chunk holds after each call, so a test decides what the "build" yields.
Inputs:  install(log) puts the stand-in in sys.modules["Metashape"] and returns it;
         record_side_effects(step1, log, project_dir) routes the registry client,
         the tracking CSV writer and the manifest writer of an imported step1
         into the same log.
Outputs: entries appended to the caller's list. Nothing is written outside the
         folders the test hands in (documents are small marker files).

Python 3.9 valid, like the code it stands in for.
"""
import contextlib
import copy
import json
import os
import re
import sys
import types
from unittest import mock

TIME_MASK = "<time>"
PROJECT_MASK = "<project>"
PROGRESS_MASK = "<progress>"
TIME_PATTERNS = (re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"), re.compile(r"\d{8}_\d{6}"))
# Keys whose value is a wall-clock duration or stamp, never a deterministic fact.
MASKED_VALUE_KEYS = frozenset({
    "Step 1 processing time (s)", "seconds", "step1_seconds", "Step 1 start time", "Step 1 end time",
    "step1_started", "step1_finished", "sizes_verified"})
MATRIX_DECIMALS = 9
DEFAULT_MARKERS = (
    ("target 1000", (0.0, 0.0, 0.0)), ("target 1010", (0.75, 0.0, 0.0)),
    ("target 1020", (0.0, 1.0, 0.0)), ("target 1030", (0.75, 1.0, 0.0)),
    ("target 9", (5.0, 5.0, 0.0)))
# A stage name (rebuild_stages.POST_ALIGNMENT_STAGES) to the first Metashape call it makes.
STAGE_FIRST_CALL = {
    "filtering": "optimizeCameras", "depth_maps": "buildDepthMaps", "mesh": "buildModel",
    "scaling": "detectMarkers", "dem": "buildDem", "delete_depth_maps": "remove:depth_maps",
    "decimating": "decimateModel", "texturing": "buildTexture"}
# "remove:<item>" fails only the call that removes that item (a clear before the stages also calls remove).
WRITE_BLOCK_BYTES = 64 * 1024   # a product written by write_at goes to the disk in blocks of this size


class Const(str):
    """A Metashape constant (Metashape.DepthMapsData, Metashape.Model.DiffuseMap): a string of its name."""


class _ConstMeta(type):
    """Class attribute access on a capitalised name answers a Const named prefix.name."""

    def __getattr__(cls, name):
        if name[:1].isupper():
            return Const(f"{cls._prefix}.{name}" if cls._prefix else name)
        raise AttributeError(name)


class ChunkScript(object):
    """What the stand-in chunk holds after each call a build makes."""

    def __init__(self, cameras=6, aligned=5, tie_points=200, model_faces=10000, textures=1,
                 elevation_resolution=0.0012, markers=DEFAULT_MARKERS, fail_at=None, no_model=False,
                 area=4.0, fail_with=None, write_at=None, write_bytes=0):
        """Describe one chunk's build.

        Parameters:
            cameras: photos the chunk gets from addPhotos (the stand-in ignores the real count).
            aligned: how many of them alignCameras leaves with a transform.
            tie_points: points alignCameras leaves in the cloud.
            model_faces: faces buildModel makes.
            textures: textures buildTexture adds.
            elevation_resolution: metres per pixel the DEM reports.
            markers: (label, (x, y, z)) pairs detectMarkers finds; () finds none.
            fail_at: a Metashape method name or a stage name; the call raises RuntimeError.
            no_model: buildModel leaves chunk.model None.
            area: square metres the model reports.
            fail_with: the exception the call named by fail_at raises, in place of the stand-in RuntimeError.
            write_at: a Metashape method name or a stage name; the call writes write_bytes real bytes into the
                project's .files folder first, as a build writes its products there (a full disk then fails it).
            write_bytes: how many bytes that call writes.
        """
        self.cameras, self.aligned, self.tie_points = cameras, aligned, tie_points
        self.model_faces, self.textures = model_faces, textures
        self.elevation_resolution, self.markers = elevation_resolution, tuple(markers)
        self.fail_at = STAGE_FIRST_CALL.get(fail_at, fail_at)
        self.no_model, self.area = no_model, area
        self.fail_with = fail_with
        self.write_at, self.write_bytes = STAGE_FIRST_CALL.get(write_at, write_at), write_bytes


class Vector(object):
    """A 2 or 3 component vector with the few operations step 1 uses."""

    def __init__(self, *values):
        self.v = tuple(float(x) for x in (values[0] if len(values) == 1 else values))

    x = property(lambda self: self.v[0])
    y = property(lambda self: self.v[1])
    z = property(lambda self: self.v[2])

    def __getitem__(self, i):
        return self.v[i]

    def __sub__(self, other):
        return Vector(tuple(a - b for a, b in zip(self.v, other.v)))

    def norm(self):
        return sum(a * a for a in self.v) ** 0.5


class Matrix(object):
    """A square matrix of floats: identity by default, Diag, product, inverse, index by (row, column)."""

    def __init__(self, rows=None):
        self.rows = [[float(x) for x in row] for row in rows] if rows else \
            [[1.0 if i == j else 0.0 for j in range(4)] for i in range(4)]

    def Diag(self, values):
        n = len(values)
        return Matrix([[float(values[i]) if i == j else 0.0 for j in range(n)] for i in range(n)])

    def __getitem__(self, key):
        return self.rows[key[0]][key[1]]

    def __bool__(self):
        return True

    def __mul__(self, other):
        n = len(self.rows)
        return Matrix([[sum(self.rows[i][k] * other.rows[k][j] for k in range(n)) for j in range(n)]
                       for i in range(n)])

    def inv(self):
        n = len(self.rows)
        a = [row[:] + [1.0 if i == j else 0.0 for j in range(n)] for i, row in enumerate(self.rows)]
        for col in range(n):
            pivot = max(range(col, n), key=lambda r: abs(a[r][col]))
            a[col], a[pivot] = a[pivot], a[col]
            lead = a[col][col]
            a[col] = [x / lead for x in a[col]]
            for r in range(n):
                if r != col:
                    factor = a[r][col]
                    a[r] = [x - factor * y for x, y in zip(a[r], a[col])]
        return Matrix([row[n:] for row in a])

    def mulp(self, point):
        return point

    def tolist(self):
        return [[round(x, MATRIX_DECIMALS) for x in row] for row in self.rows]


class _Recorder(object):
    """The shared log and the masking of a recorded value."""

    def __init__(self, log):
        self.log = log
        self.project = None

    def __deepcopy__(self, memo):
        """Copies of a chunk (a saved document) keep writing to the one log."""
        return self

    def mask(self, value):
        """A JSON friendly, deterministic copy of `value` (constants by name, callbacks, times, paths masked)."""
        if isinstance(value, Const):
            return str(value)
        if isinstance(value, str):
            if self.project:
                value = value.replace(self.project, PROJECT_MASK)
            for pattern in TIME_PATTERNS:
                value = pattern.sub(TIME_MASK, value)
            return value
        if isinstance(value, (bool, int, float)) or value is None:
            return value
        if isinstance(value, Matrix):
            return value.tolist()
        if isinstance(value, Vector):
            return list(value.v)
        if isinstance(value, dict):
            return {str(k): (TIME_MASK if k in MASKED_VALUE_KEYS else self.mask(v)) for k, v in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            items = [self.mask(v) for v in value]
            return sorted(items, key=repr) if isinstance(value, (set, frozenset)) else items
        if hasattr(value, "strftime"):
            return TIME_MASK
        if callable(value) and not isinstance(value, type):
            return PROGRESS_MASK
        return self.mask(getattr(value, "label", None) or repr(value))

    def add(self, name, args=(), kwargs=None):
        self.log.append([name, self.mask(list(args)), self.mask(dict(kwargs or {}))])


class _Obj(object):
    """A bare attribute holder."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


class Camera(object):
    """A photo: path and a transform that is None until the chunk is aligned."""

    def __init__(self, path):
        self.path, self.transform = path, None


class Marker(object):
    """A detected target."""

    def __init__(self, label, position, key):
        self.label, self.position, self.key = label, Vector(position), key
        self.projections = {}


class Scalebar(object):
    """A distance between two markers."""

    def __init__(self, start, end):
        self.point0, self.point1 = start, end
        self.reference = _Obj(distance=None, accuracy=None, enabled=False)


class TiePoints(object):
    """The sparse cloud: a list of points and the one removal that shortens it."""

    def __init__(self, count, rec):
        self.points = [_Obj(selected=False) for _ in range(count)]
        self._rec = rec

    def removeSelectedPoints(self):
        self._rec.add("tie_points.removeSelectedPoints")
        self.points = [p for p in self.points if not p.selected]


def _tie_points_class(rec):
    """TiePoints.Filter with constants for its criteria, recording into `rec`."""

    class Filter(object, metaclass=_ConstMeta):
        _prefix = "TiePoints.Filter"

        def init(self, chunk, criterion, *args, **kwargs):
            self.chunk = chunk
            rec.add("filter.init", [chunk, criterion])

        def selectPoints(self, threshold):
            rec.add("filter.selectPoints", [threshold])
            points = self.chunk.tie_points.points
            for i, point in enumerate(points):
                point.selected = i < max(1, len(points) // 50)

        def removePoints(self, threshold):
            rec.add("filter.removePoints", [threshold])
            points = self.chunk.tie_points.points
            self.chunk.tie_points.points = points[max(1, len(points) // 100):]

    return type("TiePointsNS", (object,), {"Filter": Filter})


class Model(object):
    """A mesh: faces, textures and the calls step 1 makes on it."""

    def __init__(self, faces, textures, area, rec, key):
        self.faces, self.textures, self._area, self._rec, self.key = list(range(faces)), textures, area, rec, key

    def statistics(self):
        return _Obj(faces=len(self.faces))

    def area(self):
        return self._area

    def removeComponents(self, size):
        self._rec.add("model.removeComponents", [size])


class Chunk(object):
    """A chunk whose calls are recorded and whose contents follow its ChunkScript."""

    def __init__(self, standin, doc):
        object.__setattr__(self, "_standin", standin)
        object.__setattr__(self, "_doc", doc)
        self.key = standin.next_chunk_key()
        object.__setattr__(self, "label", "Chunk")
        self.cameras, self.tie_points = [], None
        self.region = _Obj(rot=Matrix([[1, 0, 0], [0, 1, 0], [0, 0, 1]]), center=Vector(0, 0, 0))
        self.transform = _Obj(matrix=Matrix())
        self.model, self.depth_maps, self.elevation = None, None, None
        self.markers, self.scalebars = [], []

    @property
    def _script(self):
        return self._standin.scripts.get(self.label, self._standin.default_script)

    @property
    def models(self):
        return [self.model] if self.model else []

    def __setattr__(self, name, value):
        if name == "label" and hasattr(self, "_standin"):
            self._standin.rec.add("chunk.label=", [value])
        object.__setattr__(self, name, value)

    def __deepcopy__(self, memo):
        clone = Chunk.__new__(Chunk)
        for name, value in self.__dict__.items():
            if name == "_doc":
                object.__setattr__(clone, name, None)
            elif name == "_standin":
                object.__setattr__(clone, name, value)
            else:
                object.__setattr__(clone, name, copy.deepcopy(value, memo))
        return clone

    def _call(self, name, args=(), kwargs=None):
        """Record the call; raise when the script says this call fails."""
        self._standin.rec.add("chunk." + name, args, kwargs)
        if self._script.write_at == name and self._script.write_bytes:
            self._write_products(name, self._script.write_bytes)
        if self._script.fail_at == name:
            if self._script.fail_with is not None:
                raise self._script.fail_with
            raise RuntimeError("stand-in failure at " + name)

    def _write_products(self, name, count):
        """Write `count` real bytes into <project>.files/<label>_<call>.bin, in blocks, as a build writes its products."""
        folder = self._doc.path[:-len(".psx")] + ".files"
        os.makedirs(folder, exist_ok=True)
        block = b"\0" * WRITE_BLOCK_BYTES
        with open(os.path.join(folder, "%s_%s.bin" % (self.label, name)), "wb") as fh:
            written = 0
            while written < count:
                fh.write(block[:count - written])
                fh.flush()
                written += min(WRITE_BLOCK_BYTES, count - written)

    def addPhotos(self, paths, **kw):
        self._call("addPhotos", [sorted(paths)], kw)
        self.cameras = [Camera(p) for p in paths[:self._script.cameras]]

    def matchPhotos(self, **kw):
        self._call("matchPhotos", [], kw)

    def alignCameras(self, **kw):
        self._call("alignCameras", [], kw)
        for camera in self.cameras[:self._script.aligned]:
            camera.transform = Matrix()
        self.tie_points = TiePoints(self._script.tie_points, self._standin.rec)

    def resetRegion(self):
        self._call("resetRegion")

    def optimizeCameras(self, **kw):
        self._call("optimizeCameras", [], kw)

    def buildDepthMaps(self, **kw):
        self._call("buildDepthMaps", [], kw)
        self.depth_maps = _Obj(kind="depth_maps")

    def buildModel(self, **kw):
        self._call("buildModel", [], kw)
        if not self._script.no_model:
            self.model = Model(self._script.model_faces, [], self._script.area, self._standin.rec,
                               self._standin.next_chunk_key())

    def detectMarkers(self, **kw):
        self._call("detectMarkers", [], kw)
        found = [Marker(label, pos, len(self.markers) + i + 1) for i, (label, pos) in enumerate(self._script.markers)]
        self.markers = self.markers + found

    def addScalebar(self, start, end):
        self._call("addScalebar", [start.label, end.label])
        bar = Scalebar(start, end)
        self.scalebars.append(bar)
        return bar

    def updateTransform(self):
        self._call("updateTransform")

    def buildDem(self, **kw):
        self._call("buildDem", [], kw)
        self.elevation = _Obj(kind="elevation", resolution=self._script.elevation_resolution)

    def remove(self, items):
        described = [self._describe(i) for i in items]
        self._call("remove", [described])
        if any(self._script.fail_at == "remove:" + d for d in described):
            raise RuntimeError("stand-in failure at remove")
        for item in items:
            if isinstance(item, Marker):
                self.markers = [m for m in self.markers if m is not item]
            elif item is self.depth_maps:
                self.depth_maps = None
            elif item is self.elevation:
                self.elevation = None
            elif isinstance(item, Scalebar):
                self.scalebars = [b for b in self.scalebars if b is not item]
            elif isinstance(item, Model):
                self.model = None

    @staticmethod
    def _describe(item):
        if isinstance(item, Marker):
            return "marker:" + item.label
        if isinstance(item, Scalebar):
            return "scalebar:%s-%s" % (item.point0.label, item.point1.label)
        if isinstance(item, Model):
            return "model"
        return getattr(item, "kind", "unknown")

    def decimateModel(self, **kw):
        self._call("decimateModel", [], kw)
        self.model.faces = list(range(kw["face_count"]))

    def smoothModel(self, **kw):
        self._call("smoothModel", [], kw)

    def buildUV(self, **kw):
        self._call("buildUV", [], kw)

    def buildTexture(self, **kw):
        self._call("buildTexture", [], kw)
        self.model.textures = list(range(self._script.textures))

    def exportReport(self, path, **kw):
        self._call("exportReport", [path], kw)


class Document(object):
    """A project: chunks in memory, small marker files on disk, a saved copy per file id."""

    def __init__(self, standin):
        self._standin = standin
        self.chunks, self.path, self.read_only = [], None, False

    def adopt(self, chunk):
        """Attach a chunk made by StandIn.make_chunk to this document, as if it had been added."""
        object.__setattr__(chunk, "_doc", self)
        self.chunks.append(chunk)
        return chunk

    def open(self, path, read_only=False, ignore_lock=False):
        self._standin.rec.add("document.open", [path], {"read_only": read_only, "ignore_lock": ignore_lock})
        if self._standin.open_fails and not read_only:
            raise RuntimeError("Can't open project: stand-in refuses to open it")
        self.read_only = bool(read_only or (self._standin.window_holds_project and not ignore_lock))
        try:
            with open(path, encoding="utf-8") as fh:
                saved = self._standin.disk[json.load(fh)["id"]]
        except (OSError, ValueError, KeyError) as exc:
            raise RuntimeError("Empty XML data: %s" % exc)
        self.chunks, self.path = [copy.deepcopy(c) for c in saved], path
        for chunk in self.chunks:
            object.__setattr__(chunk, "_doc", self)

    def save(self, path=None):
        self._standin.rec.add("document.save", [path or self.path])
        path = path or self.path
        marker_id = self._standin.next_chunk_key()
        self._standin.disk[marker_id] = [copy.deepcopy(c) for c in self.chunks]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"id": marker_id}, fh)
        os.makedirs(path[:-len(".psx")] + ".files", exist_ok=True)
        self.path = path

    def addChunk(self):
        chunk = Chunk(self._standin, self)
        self._standin.rec.add("document.addChunk")
        self.chunks.append(chunk)
        return chunk

    def remove(self, chunks):
        self._standin.rec.add("document.remove", [[c.label for c in chunks]])
        self.chunks = [c for c in self.chunks if c not in chunks]


class _App(object):
    """Metashape.app: the two gpu settings, recorded when set, and the no-card device list."""

    def __init__(self, rec):
        object.__setattr__(self, "_rec", rec)
        object.__setattr__(self, "_values", {"gpu_mask": 0, "cpu_enable": True})

    def __getattr__(self, name):
        try:
            return self._values[name]
        except KeyError:
            raise AttributeError(name)

    def __setattr__(self, name, value):
        self._rec.add("app." + name + "=", [value])
        self._values[name] = value

    def enumGPUDevices(self):
        self._rec.add("app.enumGPUDevices")
        return []

    def update(self):
        self._rec.add("app.update")


class StandIn(types.ModuleType):
    """The Metashape stand-in module: constants answer their own name."""

    def __init__(self, log):
        super().__init__("Metashape")
        self.rec = _Recorder(log)
        self.scripts, self.default_script = {}, ChunkScript()
        self.disk, self._key = {}, 0
        # A test sets these to make a project that will not open, or that a window holds read only.
        self.open_fails, self.window_holds_project = False, False
        # What the stood-in gap fill reports (gap_fill.gap_fill_alignment's counts).
        self.gap_fill_result = {"total": 3, "aligned_before": 3, "rounds": [], "aligned_after": 3, "gained": 0}
        self.Document = lambda: Document(self)
        self.Matrix, self.Vector = Matrix, Vector
        self.app = _App(self.rec)
        self.TiePoints = _tie_points_class(self.rec)
        for ns in ("Model", "TargetType"):
            setattr(self, ns, _ConstMeta(ns, (object,), {"_prefix": ns}))

    def make_chunk(self, label, tie_points=0, depth_maps=False, model_faces=0, textures=0,
                   elevation_resolution=None, markers=(), script=None, cameras=0, aligned=0):
        """A chunk that already holds products, as a rebuild finds one; no call is recorded.

        Parameters:
            label: the chunk label (also the key of its script).
            tie_points: points in the sparse cloud (0 leaves it None).
            depth_maps: True when the chunk holds depth maps.
            model_faces: faces of the model (0 for no model).
            textures: textures on the model.
            elevation_resolution: metres per pixel of an elevation model, or None for none.
            markers: (label, (x, y, z)) pairs already placed on the chunk.
            cameras: photos in the chunk; the first `aligned` of them carry a transform.
            script: the ChunkScript later calls follow; the default script when None.

        Returns:
            The chunk, not attached to any document.
        """
        if script is not None:
            self.scripts[label] = script
        chunk = Chunk(self, None)
        object.__setattr__(chunk, "label", label)
        if tie_points:
            chunk.tie_points = TiePoints(tie_points, self.rec)
        if depth_maps:
            chunk.depth_maps = _Obj(kind="depth_maps")
        if model_faces:
            chunk.model = Model(model_faces, list(range(textures)), (script or self.default_script).area,
                                self.rec, self.next_chunk_key())
        if elevation_resolution is not None:
            chunk.elevation = _Obj(kind="elevation", resolution=elevation_resolution)
        chunk.markers = [Marker(m_label, pos, i + 1) for i, (m_label, pos) in enumerate(markers)]
        chunk.cameras = [Camera("camera%d.jpg" % i) for i in range(cameras)]
        for camera in chunk.cameras[:aligned]:
            camera.transform = Matrix()
        return chunk

    def next_chunk_key(self):
        self._key += 1
        return self._key

    def __getattr__(self, name):
        if name[:1].isupper():
            return Const(name)
        raise AttributeError(name)


def install(log):
    """Put a recording Metashape in sys.modules and return it.

    Parameters:
        log: the list every call is appended to, as [name, args, kwargs].
    """
    module = StandIn(log)
    sys.modules["Metashape"] = module
    return module


def record_side_effects(step1, log, project_dir, standin, registry_rows=None):
    """Route the registry client, the tracking CSV writer and the manifest writer of `step1` into `log`.

    The registry client becomes an enabled recorder (stage, update, facts and
    snapshot are appended; row answers from `registry_rows`); update_tracking
    still writes the throwaway status.csv, because step 1 reads it back.

    Parameters:
        step1: the imported step1 module.
        log: the list the calls are appended to (the same one install() got).
        project_dir: the throwaway project folder, masked as "<project>".
        standin: the module install() returned.
        registry_rows: {readable_id: row dict} for registry_client.row; None for no rows.

    Returns:
        A contextlib.ExitStack; close it to undo every patch.
    """
    rec = standin.rec
    rec.project = project_dir
    rows = registry_rows or {}
    stack = contextlib.ExitStack()
    client = step1.registry_client
    real_update_tracking = step1.update_tracking

    def recorded(name, result=None):
        def call(*args, **kwargs):
            rec.add("registry_client." + name, args, kwargs)
            return result
        return call

    def update_tracking(model_id, data):
        rec.add("update_tracking", [model_id, data])
        return real_update_tracking(model_id, data)

    def append_event(*args, **kwargs):
        rec.add("manifest.append_event", args, kwargs)

    patches = {"configure": lambda params: rec.add("registry_client.configure", ["<params>"]), "enabled": lambda: True,
               "stage": recorded("stage"), "update": recorded("update"), "facts": recorded("facts"),
               "snapshot": recorded("snapshot"), "record_rebuild": recorded("record_rebuild"), "row": lambda rid: rows.get(rid, {}),
               "rows_for": lambda **kw: [], "manual_edit_rebuild_refusal": lambda status, force: ""}
    for name, fn in patches.items():
        stack.enter_context(mock.patch.object(client, name, fn))
    stack.enter_context(mock.patch.object(step1, "update_tracking", update_tracking))
    stack.enter_context(mock.patch.object(step1.manifest, "append_event", append_event))
    def fill_alignment_gaps(tid, chunk):
        rec.add("fill_alignment_gaps", [tid])
        return standin.gap_fill_result

    stack.enter_context(mock.patch.object(step1, "fill_alignment_gaps", fill_alignment_gaps))
    stack.enter_context(mock.patch.object(step1, "registry",
                                          lambda: _Obj(tally_size_gb=lambda folder: 1.5)))
    return stack
