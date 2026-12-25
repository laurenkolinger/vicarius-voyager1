"""
Module:  src/reference_seasons.py
Purpose: The reference step of a Voyager 1 build of its own project: after
         step 1 has built the job's seasons, append one or two finished
         seasons of the same transect into the job's project as reference
         chunks, so the person in Start manual edit aligns the new season to
         them by markers. Each reference is appended oldest first (the newest
         finished season is the last chunk), keeps its cameras, tie points,
         markers, scale bars and chunk transform, and loses every dense part
         (depth maps, point clouds, models, tiled models, elevations,
         orthomosaics), so a reference adds its tie points and little else to
         the project. Its photos are pointed at frames/<short id>/ beside the
         project (the relink pass); no frame is copied. It is then labelled
         "<short id> reference" with the two metadata keys Start manual edit
         reads (vicarius_role, vicarius_reference_of). The calls are the
         shared season calls of vicarius/_METADATA/3d/seasons/psx_seasons.py.
Inputs:  --psx <the job's project, built by step 1>
         --references <JSON file: a list of {short_id, copy_id, psx, place}>
         --report <JSON file this step writes>
         Each reference's psx is the fetched copy of its finished season
         project on this machine; place names the finished place it came from.
Outputs: the job's project with the reference chunks; the report JSON (ok,
         error, psx, appended, already, own_chunks, seconds).
Run:     <metashape bin> -r src/reference_seasons.py --psx ... --references ... --report ...
         Exit 0 when every reference is in the project and checked, 1 when the
         step refused or failed (the report says why), 2 for bad arguments.
         The graphics cards are switched off (Metashape.app.gpu_mask = 0).
parse_reference_projects() runs under any Python 3.9 or newer and imports no
Metashape, so run_phase1.py validates the driver's list before any work.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import sys
import time
from typing import List, Mapping, Optional, Sequence

LIBRARY_ENV = "VICARIUS_ROOT"
DEFAULT_ROOT = "/mnt/rip/vicarius_drive/vicarius"
SEASONS_DIR = os.path.join("_METADATA", "3d", "seasons")
REFERENCE_FIELDS = ("short_id", "copy_id", "psx", "place")
MAX_REFERENCES = 2              # her words: "pull in 1 or 2 time points"
MAX_FIELD_CHARS = 4096
# The dense parts a Metashape 2.2 chunk keeps as lists; a reference chunk keeps none of them.
DENSE_PARTS = ("depth_maps_sets", "point_clouds", "models", "tiled_models", "elevations", "orthomosaics")
# A season short id such as SCP_T2_2025_pbl (naming3d.ID_PATTERN; psx_seasons holds the same pattern).
SHORT_ID_PATTERN = re.compile(r"^(?P<site>[A-Za-z0-9]+)_(?P<transect>T[0-9]+)_(?P<year>[0-9]{4})(?P<token>_pbl|ann)\Z")
SEASON_ORDER = {"_pbl": 0, "ann": 1}   # within one year the _pbl survey comes first (layout3d.season_key)
PLACE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,62}\Z")   # layout3d's place name rule
PSX_SUFFIX = ".psx"
REPORT_FORMAT = 1
SECONDS_DECIMALS = 1
EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2


class ReferenceSeasonError(ValueError):
    """The reference step refused or failed; the message names the project, the season and the reason."""


def season_order(short_id: str):
    """(year, 0 for _pbl, 1 for ann) of a short id: the order references are appended in.

    Raises:
        ReferenceSeasonError: for a value that is not a short id.
    """
    match = SHORT_ID_PATTERN.match(short_id) if isinstance(short_id, str) else None
    if match is None:
        raise ReferenceSeasonError(f"{short_id!r} is not a season short id such as SCP_T2_2025_pbl")
    return int(match.group("year")), SEASON_ORDER[match.group("token")]


def transect_of(short_id: str) -> str:
    """"SCP_T2" for "SCP_T2_2025_pbl"."""
    season_order(short_id)
    match = SHORT_ID_PATTERN.match(short_id)
    return f"{match.group('site')}_{match.group('transect')}"


def _text_field(entry: Mapping, field: str, index: int) -> str:
    """One field of a reference entry as printable text.

    Raises:
        ReferenceSeasonError: naming the entry and the field.
    """
    value = entry.get(field)
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_FIELD_CHARS \
            or any(ord(ch) < 32 for ch in value):
        raise ReferenceSeasonError(f"reference {index + 1} needs {field} as one line of text, got {value!r}")
    return value


def check_references(references) -> List[dict]:
    """The reference list in append order (oldest season first), each entry checked for its shape.

    Every entry is a mapping with exactly the keys short_id, copy_id, psx
    (an absolute .psx path named <short id>.psx) and place (a place name of
    the places settings); at most MAX_REFERENCES entries, all of one
    transect, no short id twice. Files are not read here.

    Raises:
        ReferenceSeasonError: naming the entry and what is wrong with it.
    """
    if not isinstance(references, list):
        raise ReferenceSeasonError(f"the reference seasons must be a list, got {type(references).__name__}")
    if len(references) > MAX_REFERENCES:
        raise ReferenceSeasonError(f"{len(references)} reference seasons were named; at most {MAX_REFERENCES} "
                                   f"are appended into one project")
    checked, seen = [], set()
    for index, entry in enumerate(references):
        if not isinstance(entry, Mapping):
            raise ReferenceSeasonError(f"reference {index + 1} must be an object, got {type(entry).__name__}")
        extra = sorted(set(entry) - set(REFERENCE_FIELDS))
        if extra:
            raise ReferenceSeasonError(f"reference {index + 1} carries unknown keys {', '.join(map(str, extra))}")
        clean = {field: _text_field(entry, field, index) for field in REFERENCE_FIELDS}
        season_order(clean["short_id"])
        if clean["short_id"] in seen:
            raise ReferenceSeasonError(f"reference season {clean['short_id']} is named twice")
        seen.add(clean["short_id"])
        if not PLACE_PATTERN.match(clean["place"]):
            raise ReferenceSeasonError(f"reference {clean['short_id']} names the place {clean['place']!r}, "
                                       f"which is not a place name of the places settings")
        psx = clean["psx"]
        if not os.path.isabs(psx) or os.path.basename(psx) != clean["short_id"] + PSX_SUFFIX:
            raise ReferenceSeasonError(f"reference {clean['short_id']} must name its fetched project as an "
                                       f"absolute path ending in {clean['short_id']}{PSX_SUFFIX}, got {psx!r}")
        checked.append(clean)
    if len({transect_of(entry["short_id"]) for entry in checked}) > 1:
        raise ReferenceSeasonError("the reference seasons are of more than one transect: "
                                   + ", ".join(entry["short_id"] for entry in checked))
    return sorted(checked, key=lambda entry: season_order(entry["short_id"]))


def parse_reference_projects(text) -> List[dict]:
    """The driver's --reference-projects JSON text as a checked list, oldest season first.

    Raises:
        ReferenceSeasonError: for text that is not JSON or a list that check_references refuses.
    """
    if not isinstance(text, str) or not text.strip():
        raise ReferenceSeasonError("the reference seasons were given as empty text")
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise ReferenceSeasonError(f"the reference seasons are not readable JSON: {exc}") from exc
    return check_references(value)


def _psx_seasons():
    """The shared season calls, from vicarius/_METADATA/3d/seasons beside the registry library."""
    folder = os.path.join(os.environ.get(LIBRARY_ENV, DEFAULT_ROOT), SEASONS_DIR)
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import psx_seasons  # noqa: E402 - found only once the folder is on the path
    return psx_seasons


def strip_dense_parts(chunk) -> List[str]:
    """Remove every dense part from `chunk` (Chunk.remove) and return the names of the lists emptied.

    Cameras, tie points, markers, scale bars and the chunk transform stay.
    """
    emptied = []
    for name in DENSE_PARTS:
        parts = list(getattr(chunk, name, None) or [])
        if parts:
            chunk.remove(parts)
            emptied.append(name)
    left = [name for name in DENSE_PARTS if list(getattr(chunk, name, None) or [])]
    if left:
        raise ReferenceSeasonError(f"chunk {chunk.label!r} still holds {', '.join(left)} after the removal")
    return emptied


def _own_and_references(ps, doc):
    """({label: summary} of the project's own chunks, {short id: copy id} of its reference chunks)."""
    own, references = {}, {}
    for chunk in doc.chunks:
        if ps.chunk_role(chunk) == ps.REFERENCE_ROLE:
            label = str(chunk.label)
            short_id = label[:-len(ps.REFERENCE_LABEL_SUFFIX)] if label.endswith(ps.REFERENCE_LABEL_SUFFIX) else label
            meta = chunk.meta
            references[short_id] = meta[ps.REFERENCE_OF_KEY] if ps.REFERENCE_OF_KEY in list(meta.keys()) else ""
        else:
            own[str(chunk.label)] = ps.summarize_chunk(chunk)
    return own, references


def _plan(own: Mapping, present: Mapping, references: Sequence[dict], psx_path: str):
    """(references to append, short ids already appended), after the refusals.

    Raises:
        ReferenceSeasonError: a project with no season of its own, a reference
            of another transect, a short id that is one of the project's own
            seasons, or one already appended from another copy.
    """
    own_ids = [label for label in own if SHORT_ID_PATTERN.match(label)]
    if not own_ids:
        raise ReferenceSeasonError(f"{psx_path} holds no season of its own labelled with a short id, so there "
                                   f"is nothing to align a reference season to")
    transects = {transect_of(label) for label in own_ids}
    to_append, already = [], []
    for entry in references:
        short_id = entry["short_id"]
        if transect_of(short_id) not in transects:
            raise ReferenceSeasonError(f"reference {short_id} is of another transect than {psx_path} "
                                       f"({', '.join(sorted(transects))})")
        if short_id in own:
            raise ReferenceSeasonError(f"{psx_path} already holds {short_id} as a season of its own; a season is "
                                       f"never its own reference")
        if short_id in present:
            if present[short_id] != entry["copy_id"]:
                raise ReferenceSeasonError(f"{psx_path} already holds {short_id} as a reference from copy "
                                           f"{present[short_id]!r}, not {entry['copy_id']!r}")
            already.append(short_id)
            continue
        to_append.append(entry)
    return to_append, already


def _source_chunk(ps, metashape, entry: dict):
    """(the opened reference document, its one chunk labelled with the short id, that chunk's summary).

    Raises:
        ReferenceSeasonError: a missing project, a project of more than one
            chunk, a chunk whose label is not its short id, or a chunk that is
            itself a reference.
    """
    short_id, psx = entry["short_id"], entry["psx"]
    if not os.path.isfile(psx):
        raise ReferenceSeasonError(f"the fetched project of reference {short_id}, {psx}, does not exist")
    other = metashape.Document()
    other.open(psx, read_only=True, ignore_lock=True)
    labels = [str(chunk.label) for chunk in other.chunks]
    if len(labels) != 1:
        raise ReferenceSeasonError(f"the reference project {psx} holds {len(labels)} chunks; a finished season "
                                   f"project holds one")
    chunk = other.chunks[0]
    if labels[0] != short_id:
        raise ReferenceSeasonError(f"the chunk of {psx} is labelled {labels[0]!r}, not its short id {short_id}")
    if ps.chunk_role(chunk) == ps.REFERENCE_ROLE:
        raise ReferenceSeasonError(f"the chunk of {psx} is itself a reference chunk; only a finished season is "
                                   f"appended as a reference")
    return other, chunk, ps.summarize_chunk(chunk)


def _expected(ps, summary, short_id: str):
    """What a reference chunk must show after the step: new label and role, no model, the rest unchanged."""
    return dataclasses.replace(summary, label=short_id + ps.REFERENCE_LABEL_SUFFIX, role=ps.REFERENCE_ROLE,
                               has_model=False, has_texture=False)


def _append_one(ps, metashape, doc, project_dir: str, entry: dict) -> dict:
    """Append one reference into `doc`, strip it, relink it, mark it and check it; return its report entry."""
    other, chunk, summary = _source_chunk(ps, metashape, entry)
    before = len(doc.chunks)
    doc.append(other, chunks=[chunk])
    added = list(doc.chunks[before:])
    if len(added) != 1:
        raise ReferenceSeasonError(f"appending {entry['psx']} added {len(added)} chunks, not 1")
    appended = added[0]
    emptied = strip_dense_parts(appended)
    relinked = ps.relink_chunk(appended, project_dir, entry["short_id"])
    ps.mark_reference(appended, entry["short_id"], entry["copy_id"])
    differences = ps.compare_summaries(_expected(ps, summary, entry["short_id"]), ps.summarize_chunk(appended))
    if differences:
        raise ReferenceSeasonError(f"reference {entry['short_id']} changed in the append: {', '.join(differences)}")
    return {"short_id": entry["short_id"], "copy_id": entry["copy_id"], "place": entry["place"],
            "source_psx": entry["psx"], "label": str(appended.label), "cameras": summary.cameras,
            "aligned": summary.aligned, "markers": summary.markers, "scale_bars": summary.scale_bars,
            "relinked": relinked, "removed": emptied, "expected": _expected(ps, summary, entry["short_id"])}


def _check_saved(ps, metashape, psx_path: str, own_before: Mapping, appended: Sequence[dict]) -> None:
    """Reopen the project read only: its own chunks unchanged, every appended reference as expected.

    Raises:
        ReferenceSeasonError: naming the chunk and the properties that differ.
    """
    check = metashape.Document()
    check.open(psx_path, read_only=True, ignore_lock=True)
    by_label = {str(chunk.label): chunk for chunk in check.chunks}
    for label, summary in own_before.items():
        if label not in by_label:
            raise ReferenceSeasonError(f"the season {label} of {psx_path} is missing after the reference step")
        differences = ps.compare_summaries(summary, ps.summarize_chunk(by_label[label]))
        if differences:
            raise ReferenceSeasonError(f"the season {label} of {psx_path} changed in the reference step: "
                                       f"{', '.join(differences)}")
    for entry in appended:
        chunk = by_label.get(entry["label"])
        if chunk is None:
            raise ReferenceSeasonError(f"{psx_path} holds no chunk {entry['label']!r} after the save")
        differences = ps.compare_summaries(entry["expected"], ps.summarize_chunk(chunk))
        if differences:
            raise ReferenceSeasonError(f"reference {entry['short_id']} of {psx_path} differs after the save in "
                                       f"{', '.join(differences)}")


def append_references(psx_path: str, references: list, metashape=None) -> dict:
    """Append `references` into the project at `psx_path` as reference chunks, oldest first; return the report.

    A reference already in the project from the same copy is left as it is
    (a resumed build runs this step again). Nothing is saved unless every
    reference was appended and checked; after the save the project is
    reopened read only and its own seasons compared with what they were.

    Args:
        psx_path: the job's project, absolute, built by step 1.
        references: entries {short_id, copy_id, psx, place} (check_references).
        metashape: the Metashape module or a stand-in; None imports Metashape.

    Raises:
        ReferenceSeasonError: for every refusal, naming the project and the season.
    """
    started = time.monotonic()
    if not isinstance(psx_path, str) or not os.path.isabs(psx_path) or not psx_path.lower().endswith(PSX_SUFFIX):
        raise ReferenceSeasonError(f"the project must be an absolute {PSX_SUFFIX} path, got {psx_path!r}")
    if not os.path.isfile(psx_path):
        raise ReferenceSeasonError(f"the project {psx_path} does not exist")
    ordered = check_references(references)
    if metashape is None:
        import Metashape as metashape  # noqa: N813 - only present under the Metashape binary
    ps = _psx_seasons()
    doc = metashape.Document()
    doc.open(psx_path, read_only=False)
    own_before, present = _own_and_references(ps, doc)
    to_append, already = _plan(own_before, present, ordered, psx_path)
    appended = [_append_one(ps, metashape, doc, os.path.dirname(psx_path), entry) for entry in to_append]
    if appended:
        doc.save()
    doc = None
    _check_saved(ps, metashape, psx_path, own_before, appended)
    for entry in appended:
        entry.pop("expected")
    return {"format": REPORT_FORMAT, "ok": True, "error": "", "psx": psx_path, "appended": appended,
            "already": already, "own_chunks": sorted(own_before),
            "seconds": round(time.monotonic() - started, SECONDS_DECIMALS)}


def write_report(report: dict, path: str) -> None:
    """Write the report JSON to `path` through a temporary file beside it.

    Raises:
        OSError: naming the path, when it cannot be written.
    """
    temporary = path + ".writing"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=1, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, path)
    except OSError as exc:
        raise OSError(f"the reference step report {path} could not be written: {exc}") from exc


def read_references_file(path: str) -> List[dict]:
    """The checked reference list from a JSON file.

    Raises:
        ReferenceSeasonError: for a missing, unreadable or refused file.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read(MAX_FIELD_CHARS * MAX_REFERENCES * len(REFERENCE_FIELDS) + 1)
    except OSError as exc:
        raise ReferenceSeasonError(f"the reference list {path} could not be read: {exc}") from exc
    return parse_reference_projects(text)


def build_parser() -> argparse.ArgumentParser:
    """The command line of the reference step."""
    parser = argparse.ArgumentParser(prog="reference_seasons.py",
                                     description="Append finished seasons into a project as reference chunks.")
    parser.add_argument("--psx", required=True, help="the job's project, built by step 1")
    parser.add_argument("--references", required=True, help="JSON file: [{short_id, copy_id, psx, place}]")
    parser.add_argument("--report", required=True, help="where the JSON report is written")
    return parser


def main(argv: Optional[Sequence[str]] = None, metashape=None) -> int:
    """Parse, append, write the report; return the exit code.

    Args:
        argv: the arguments (default sys.argv[1:]).
        metashape: the Metashape module or a stand-in; None imports the real one.
    """
    try:
        args = build_parser().parse_args(argv)
    except SystemExit:
        return EXIT_USAGE
    for flag, value in (("--psx", args.psx), ("--references", args.references), ("--report", args.report)):
        if not os.path.isabs(value):
            print(f"reference_seasons: {flag} {value} must be an absolute path", file=sys.stderr)
            return EXIT_USAGE
    if metashape is None:
        import Metashape as metashape  # noqa: N813 - only present under the Metashape binary
    metashape.app.gpu_mask = 0
    try:
        report = append_references(args.psx, read_references_file(args.references), metashape=metashape)
        code = EXIT_OK
    except Exception as exc:  # noqa: BLE001 - every failure is written to the report and printed, never swallowed
        report = {"format": REPORT_FORMAT, "ok": False, "error": f"{type(exc).__name__}: {exc}", "psx": args.psx}
        print(f"reference_seasons: {report['error']}", file=sys.stderr)
        code = EXIT_FAILED
    write_report(report, args.report)
    return code


if __name__ == "__main__":
    sys.exit(main())
