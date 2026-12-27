"""Tests that no tracked file of this repository names the storage server or one of its shares.

This repository is public. The server's address of record is the `host` of the
driver's nas.yaml and is read through the server link
(tools/server_link/server_link.py); a place on the server is a share named only
in the places settings (vicarius/_METADATA/3d/places3d.json) and reached through
the 3D path library (layout3d.py). A file of this repository that types either one
pins the code to one machine and publishes it.

What is read: every file git tracks in this working copy (code, settings, tests,
documents). A failure names the file and the line, never the value found.

Run: nice -n 19 tools/sandbox/readonly.sh -- /usr/bin/python3 -B tests/test_no_server_address.py
"""
import ipaddress
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
VICARIUS_ROOT = Path(os.environ.get("VICARIUS_ROOT", "/mnt/rip/vicarius_drive/vicarius"))
LIBRARY = VICARIUS_ROOT / "_METADATA" / "3d"
PLACES_FILE = LIBRARY / "places3d.json"
NAS_YAML = VICARIUS_ROOT / "modules" / "driver" / "github_repo" / "config" / "nas.yaml"
MAX_FILE_BYTES = 2_000_000                  # a larger tracked file is data, not text to read
VERSION_PIN_FILES = ("requirements.txt",)   # a pinned package version has four dotted numbers
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
SHARE_LIKE = re.compile(r"\bArchive[0-9]+_[0-9]+TB\b")   # share_names.SHARE_PATTERN's first form
SAFE_NETWORKS = [ipaddress.ip_network(n) for n in
                 ("127.0.0.0/8", "0.0.0.0/32", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]


def tracked_files():
    """The files git tracks in this working copy, as absolute paths (a fresh walk when git is absent)."""
    result = subprocess.run(["/usr/bin/git", "-C", str(REPO), "ls-files", "-z"],
                            capture_output=True, text=True, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    if result.returncode != 0:
        raise RuntimeError(f"git could not list the files of {REPO}: {result.stderr.strip()}")
    return [REPO / name for name in result.stdout.split("\0") if name]


def read_lines(path):
    """The lines of one tracked text file; [] for a file that is large, binary or gone."""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return []
        data = path.read_bytes()
    except OSError:
        return []
    if b"\0" in data:
        return []
    return data.decode("utf-8", errors="replace").split("\n")


def lines_matching(predicate):
    """(file relative to the repository, line number) of every line where predicate(line, file name) is true."""
    found = []
    for path in tracked_files():
        for number, line in enumerate(read_lines(path), 1):
            if predicate(line, path.name):
                found.append((str(path.relative_to(REPO)), number))
    return found


def holds_public_address(line, file_name):
    """True when the line holds an IPv4 address that is not loopback or a documentation range."""
    if file_name in VERSION_PIN_FILES:
        return False
    for text in IPV4.findall(line):
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            continue
        if not any(address in net for net in SAFE_NETWORKS):
            return True
    return False


def live_address():
    """The server's address of record from the driver's nas.yaml, or None when that file is not on this machine."""
    if not NAS_YAML.is_file():
        return None
    import yaml
    host = (yaml.safe_load(NAS_YAML.read_text(encoding="utf-8")) or {}).get("host")
    return str(host) if host else None


def live_shares():
    """Every share the places settings name (any group), read through the path library; None when absent."""
    if not PLACES_FILE.is_file():
        return None
    saved = os.environ.pop("VICARIUS_3D_PLACES_FILE", None)
    sys.path.insert(0, str(LIBRARY))
    try:
        import layout3d
        settings = layout3d.load_settings(str(PLACES_FILE))
        shares = {p.share for p in settings.places if p.share}
        shares |= {p.share for p in getattr(settings, "raw_video", ()) if getattr(p, "share", "")}
        shares |= {p.share for p in getattr(settings, "old_places", ()) if getattr(p, "share", "")}
        return shares
    finally:
        sys.path.remove(str(LIBRARY))
        if saved is not None:
            os.environ["VICARIUS_3D_PLACES_FILE"] = saved


def report(found):
    """A failure message naming file and line only."""
    return "; ".join(f"{name} line {number}" for name, number in found)


class NoServerAddressTest(unittest.TestCase):
    """No tracked file holds the server's address, an address-shaped string or a share name."""

    def test_the_scanner_sees_an_address_and_a_documentation_address(self):
        """The check itself: a public address is caught, loopback and documentation ranges are not."""
        dotted = lambda *parts: ".".join(str(p) for p in parts)  # noqa: E731  (the test file holds no address itself)
        self.assertTrue(holds_public_address("host = " + dotted(8, 8, 8, 8) + ":/x", "a.py"))
        self.assertFalse(holds_public_address("host = " + dotted(192, 0, 2, 10) + ":/x", "a.py"))
        self.assertFalse(holds_public_address("bind " + dotted(127, 0, 0, 1), "a.py"))
        self.assertFalse(holds_public_address("pin==" + dotted(4, 9, 0, 80), "requirements.txt"))
        self.assertFalse(holds_public_address("version " + dotted(300, 1, 1, 1), "a.py"))

    def test_no_tracked_file_holds_a_public_address(self):
        found = lines_matching(holds_public_address)
        self.assertEqual(found, [], "an address-shaped string is written at: " + report(found))

    def test_no_tracked_file_holds_the_address_of_record(self):
        address = live_address()
        if address is None:
            self.skipTest("the driver's nas.yaml is not on this machine")
        found = lines_matching(lambda line, _name: address in line)
        self.assertEqual(found, [], "the server's address of record is written at: " + report(found))

    def test_no_tracked_file_names_a_share_of_the_places_settings(self):
        shares = live_shares()
        if shares is None:
            self.skipTest("the places settings are not on this machine")
        pattern = re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(s) for s in sorted(shares, key=len, reverse=True))
                             + r")(?![A-Za-z0-9_])", re.I) if shares else SHARE_LIKE
        found = lines_matching(lambda line, _name: bool(pattern.search(line) or SHARE_LIKE.search(line)))
        self.assertEqual(found, [], "a share name is written at: " + report(found))


if __name__ == "__main__":
    unittest.main()
