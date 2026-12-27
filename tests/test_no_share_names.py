"""Tests that no code of this repository names a share of the storage server.

Module: tests.test_no_share_names
Purpose: which share of the storage server holds the working copies, the
    finished seasons and the products is decided in one place, the places
    settings (places3d.json beside the 3D path library), and read through that
    library. A share name typed into code pins the code to one drive, and the
    code breaks or writes to the wrong drive when a drive is added or replaced.
    The shared scanner (share_names.py beside the library) reads the strings of
    every code file here (Python, JavaScript, shell, templates) and never
    comments, docstrings, tests, fixtures, documents or settings, which may
    rightly name a share; it also lists every code file it could not read.
Inputs: this repository's code (read only); share_names.py and places3d.json in
    <VICARIUS_ROOT>/_METADATA/3d (read only), VICARIUS_ROOT from the
    environment or the Drive's default.
Outputs: none. A failure names each file and line and the share it names.
Run: python3 -B tests/test_no_share_names.py (or under pytest).
"""
from __future__ import annotations

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
VICARIUS_ROOT_DEFAULT = "/mnt/rip/vicarius_drive/vicarius"
LIBRARY_PARTS = ("_METADATA", "3d")
SCANNER_FILE = "share_names.py"
SETTINGS_FILE = "places3d.json"
SCANNER_MODULES = ("share_names", "layout3d")   # the modules the scanner's import adds
PATTERN_SHAPED_SHARE = "Archive" + "77_77TB"      # a made-up share of the scanner's own pattern, built at run time


def library_dir() -> Path:
    """The folder of the 3D path library that holds the scanner: under VICARIUS_ROOT, else the Drive's default.

    Raises:
        AssertionError: neither folder holds share_names.py, so the check cannot run.
    """
    roots = [os.environ.get("VICARIUS_ROOT") or "", VICARIUS_ROOT_DEFAULT]
    candidates = [Path(root, *LIBRARY_PARTS) for root in roots if root]
    for folder in candidates:
        if (folder / SCANNER_FILE).is_file():
            return folder
    raise AssertionError(f"the share-name scanner {SCANNER_FILE} is in none of {[str(c) for c in candidates]}")


def load_scanner():
    """The shared scanner module, imported from the library folder; sys.path and sys.modules are left as found.

    Other tests of a suite may import a layout3d of their own (a fixture copy),
    so the names this import adds are taken out of sys.modules again.
    """
    folder = str(library_dir())
    before = set(sys.modules)
    sys.path.insert(0, folder)
    try:
        return importlib.import_module("share_names")
    finally:
        sys.path.remove(folder)
        for name in SCANNER_MODULES:
            if name not in before:
                sys.modules.pop(name, None)


def settings_file():
    """The shipped places settings, whose shares are the real ones; None leaves the library's own default."""
    path = library_dir() / SETTINGS_FILE
    return str(path) if path.is_file() else None


def listing(entries) -> str:
    """One readable line per finding or per (file, reason) pair."""
    return "; ".join(":".join(str(part) for part in entry) for entry in entries)


class NoShareNamesTest(unittest.TestCase):
    """The code of this repository names no share; the check itself can fail."""

    @classmethod
    def setUpClass(cls) -> None:
        """Import the scanner once and read which shares the settings name."""
        cls.scanner = load_scanner()
        cls.settings = settings_file()
        cls.shares = cls.scanner.settings_shares(cls.settings)

    def test_the_check_fails_on_a_planted_share_name(self) -> None:
        """A made-up repository naming a share of the settings and a pattern-shaped share in its code gives two findings."""
        beyond_pattern = [s for s in self.shares if not self.scanner.SHARE_PATTERN.search(s)]
        planted = (beyond_pattern or list(self.shares) or [PATTERN_SHAPED_SHARE])[0]
        with tempfile.TemporaryDirectory(prefix="planted_share_") as tmp:
            root = Path(tmp)
            (root / "tool.py").write_text(f'ROOT = "/volume1/{planted}/x"\n', encoding="utf-8")
            (root / "probe.sh").write_text(f'ls "/volume2/{PATTERN_SHAPED_SHARE}"\n', encoding="utf-8")
            found = self.scanner.scan(root, self.settings, unreadable=[], left_out=[])
        self.assertEqual(found, [("probe.sh", 1, PATTERN_SHAPED_SHARE), ("tool.py", 1, planted)])

    def test_loading_the_scanner_leaves_sys_path_and_modules_as_found(self) -> None:
        """Loading the scanner adds no folder to sys.path and leaves no module it added in sys.modules."""
        saved = {name: sys.modules.pop(name) for name in SCANNER_MODULES if name in sys.modules}
        path_before = list(sys.path)
        try:
            load_scanner()
            self.assertEqual(sys.path, path_before)
            self.assertEqual([name for name in SCANNER_MODULES if name in sys.modules], [])
        finally:
            for name in SCANNER_MODULES:
                sys.modules.pop(name, None)
            sys.modules.update(saved)

    def test_no_share_names_in_code(self) -> None:
        """No code file names a share, none could not be read, and no code was left out of the scan."""
        report = self.scanner.scan_report(REPO, self.settings)
        self.assertGreater(report.files_scanned, 0, f"the scanner opened no code file under {REPO}")
        self.assertEqual(report.findings, (), "a share is named in code (read it from the places settings "
                                              "through the 3D path library instead): " + listing(report.findings))
        self.assertEqual(report.unreadable, (), "code the scanner could not read: " + listing(report.unreadable))
        self.assertEqual(report.left_out_code, (), "code the scanner left out: " + ", ".join(report.left_out_code))


if __name__ == "__main__":
    unittest.main()
