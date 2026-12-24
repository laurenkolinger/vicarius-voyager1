"""
Module:  tests/test_gpu_grant_this_machine.py
Purpose: Pin the whole path a graphics card grant takes into a VOYAGER 1 build, against the card
         listing of the machine that runs the batches. The path has three links: the desktop's
         answer to the right-of-way check (its "env" field), the launcher's child environment
         (gpu_claim.launch_env, run_phase1._check_gpu_right_of_way), and step 1's Metashape card
         mask (step1.setup_gpu). The rule the tests hold the path to: both cards granted gives the
         mask a build always had (every card, 3 on two cards); one card granted gives that card
         alone; no card named leaves no pin and every card; and no answer the desktop can send
         ends in a refusal to start.
Inputs:  VOYAGER1_CARD_LISTING (optional): a file holding what
         `nvidia-smi --query-gpu=index,uuid,pci.bus_id --format=csv` printed on the machine under
         test, with or without its header line. Without it the listing below is used: that
         command's output on the batch machine on 2026-12-24, the card identifiers replaced by
         made-up ones of the same shape, the bus addresses kept.
Outputs: the unittest result. No Metashape, no card, no nvidia-smi and no request to the desktop:
         subprocess.Popen and subprocess.run are stubbed before run_phase1 is imported, as in
         tests/test_gpu_traffic_env.py, and this file runs as its own process under
         tests/run_checks.sh.
"""
import itertools
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import subprocess

subprocess.Popen = mock.MagicMock(name="subprocess.Popen (stubbed for the card grant tests)")
subprocess.run = mock.MagicMock(name="subprocess.run (stubbed for the card grant tests)")

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)

import run_phase1  # noqa: E402
from test_progress_logging import MINIMAL_PARAMS, load_module  # noqa: E402  (step 1's stand-in loader)

CARD_LISTING_ENV = "VOYAGER1_CARD_LISTING"
LISTING_HEADER_START = "index"
LISTING_FIELDS = 3
DEFAULT_CARD_LISTING = (
    "index, uuid, pci.bus_id\n"
    "0, GPU-00000000-aaaa-bbbb-cccc-000000000041, 00000000:41:00.0\n"
    "1, GPU-00000000-aaaa-bbbb-cccc-0000000000a1, 00000000:A1:00.0\n"
)
# What Metashape 2.2.2's enumGPUDevices() listed on the same machine (a real run's log,
# 2026-11-14 21:09 AST): two devices, in this order, each naming its PCI bus as a whole number.
METASHAPE_DEVICES = [
    {"name": "NVIDIA GeForce RTX 5090", "vendor": "Nvidia Corporation", "version": "", "compute_units": 0,
     "mem_size": 34190917632, "clock": 0, "has_pci_extension": True, "pci_bus_id": 65, "pci_device_id": 0},
    {"name": "NVIDIA GeForce RTX 5090", "vendor": "Nvidia Corporation", "version": "", "compute_units": 170,
     "mem_size": 33668988928, "clock": 2407, "has_pci_extension": True, "pci_bus_id": 161, "pci_device_id": 0},
]
PIN = "CUDA_VISIBLE_DEVICES"
CARD_ORDER = "CUDA_DEVICE_ORDER"
LAUNCHER_CLAIM = "VICARIUS_GPU_LAUNCHER_CLAIM"
VOYAGER1_ROW = "voyager1"
FINISHED_TIMEPOINT = "CARD_T1_2024ann"


def read_card_listing():
    """The cards of the machine under test, as nvidia-smi listed them.

    Returns:
        (cards, lines): cards is a list of {"index": int, "uuid": str, "bus": str} in the
        listing's order; lines is the listing without its header, which is what step 1's own
        query (--format=csv,noheader) prints.

    Raises:
        ValueError: the listing holds no card line, or a line that is not three fields.
        OSError: the file VOYAGER1_CARD_LISTING names cannot be read.
    """
    path = os.environ.get(CARD_LISTING_ENV, "").strip()
    text = DEFAULT_CARD_LISTING
    if path:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    cards, kept = [], []
    for line in text.splitlines():
        if not line.strip() or line.strip().lower().startswith(LISTING_HEADER_START):
            continue
        fields = [field.strip() for field in line.split(",")]
        if len(fields) != LISTING_FIELDS:
            raise ValueError(f"card listing line is not index, uuid, pci.bus_id: {line!r}")
        cards.append({"index": int(fields[0]), "uuid": fields[1], "bus": fields[2]})
        kept.append(line.strip())
    if not cards:
        raise ValueError(f"the card listing {path or '(built in)'} names no card")
    return cards, "\n".join(kept) + "\n"


CARDS, LISTING_LINES = read_card_listing()


def desktop_answer(go_cards, decision="granted"):
    """The desktop's answer to a right-of-way check, in the shape it builds.

    The shape is the one vicarius_ui_os/gpu_claims.py gives every check and claim answer
    (_attach_traffic_fields): "cards" lists the granted cards, and "env" pins them by UUID in
    index order with CUDA_DEVICE_ORDER=PCI_BUS_ID, or is empty when the decision was made for
    the whole machine and no card is named.

    Parameters:
        go_cards: the granted cards, a sublist of CARDS; [] for an answer that names none.
        decision: the answer's decision word.

    Returns:
        dict: the answer.
    """
    answer = {"decision": decision, "row": VOYAGER1_ROW, "cards": [dict(card) for card in go_cards]}
    if go_cards:
        answer["env"] = {PIN: ",".join(card["uuid"] for card in go_cards), CARD_ORDER: "PCI_BUS_ID"}
        answer["device"] = ",".join(str(card["index"]) for card in go_cards)
    else:
        answer["env"] = {}
        answer["device"] = ""
    return answer


def mask_before_the_pin_was_read(devices):
    """The mask step 1 set before it read the pin: one bit per listed device, every card."""
    mask = 0
    for position in range(len(devices)):
        mask |= 1 << position
    return mask


def every_grant():
    """Every list of cards the desktop can grant: each non-empty subset, in index order."""
    for size in range(1, len(CARDS) + 1):
        for subset in itertools.combinations(CARDS, size):
            yield list(subset)


class _Done:
    """A stand-in for subprocess.run's CompletedProcess."""

    def __init__(self, stdout):
        self.stdout = stdout
        self.returncode = 0


def listing_run():
    """A stand-in nvidia-smi that prints the machine's listing; records each command it gets."""
    def run(cmd, **kwargs):
        run.calls.append(list(cmd))
        return _Done(LISTING_LINES)
    run.calls = []
    return run


def never_run(cmd, **kwargs):
    """A runner that fails the test if step 1 asks nvidia-smi anything."""
    raise AssertionError(f"nvidia-smi must not be asked here: {cmd}")


class RecordingApp:
    """A stand-in Metashape.app that lists the machine's devices and records what is set."""

    def __init__(self):
        self.__dict__.update(sets=[], listed=0, gpu_mask=0, cpu_enable=True)

    def enumGPUDevices(self):
        """The device list, a fresh copy on every call, counted."""
        self.__dict__["listed"] += 1
        return [dict(device) for device in METASHAPE_DEVICES]

    def __setattr__(self, name, value):
        self.sets.append((name, value))
        self.__dict__[name] = value


class GrantTestCase(unittest.TestCase):
    """Base: step 1 against a stand-in Metashape, card use on, and a clean card environment."""

    @classmethod
    def setUpClass(cls):
        cls.project = tempfile.mkdtemp(prefix="gpu_grant_cfg_")
        with open(os.path.join(cls.project, "analysis_params.yaml"), "w", encoding="utf-8") as fh:
            fh.write(MINIMAL_PARAMS)
        cls.step1 = load_module("step1", cls.project)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.project, ignore_errors=True)

    def setUp(self):
        self.app = RecordingApp()
        for patcher in (mock.patch.object(self.step1.Metashape, "app", self.app, create=True),
                        mock.patch.object(self.step1, "USE_GPU", True),
                        mock.patch.dict(os.environ)):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in (PIN, CARD_ORDER, LAUNCHER_CLAIM):
            os.environ.pop(name, None)
        run_phase1._GPU_TRAFFIC_NOTICE = None

    def launch_from_the_desktop(self, answer):
        """Put the environment the desktop's job runner gives run_phase1.py, then run its start check.

        The runner merges the answer's two card variables onto the child and marks the launch as
        already claimed, so run_phase1.py asks the desktop nothing itself.
        """
        os.environ.update(run_phase1.gpu_claim.launch_env(answer))
        if answer.get("decision") == "granted":
            os.environ[LAUNCHER_CLAIM] = "1"
        asked = mock.MagicMock(side_effect=AssertionError("a claimed launch asks the desktop nothing"))
        with mock.patch.object(run_phase1.gpu_claim, "check", asked):
            if answer.get("decision") == "granted":
                run_phase1._check_gpu_right_of_way()

    def launch_from_a_shell(self, answer):
        """Run run_phase1.py's own start check, as a launch from a plain shell does."""
        with mock.patch.object(run_phase1.gpu_claim, "check", return_value=answer):
            run_phase1._check_gpu_right_of_way()

    def launches(self):
        """The two ways a build is started, by name."""
        return (("the desktop", self.launch_from_the_desktop), ("a shell", self.launch_from_a_shell))


class TheListing(GrantTestCase):
    def test_every_listed_card_sits_on_a_bus_metashape_lists(self):
        pin = ",".join(card["uuid"] for card in CARDS)
        buses = self.step1.assigned_card_buses(pin, listing_run())
        self.assertEqual(buses, [device["pci_bus_id"] for device in METASHAPE_DEVICES])

    def test_an_index_names_the_same_card_as_its_uuid(self):
        for card in CARDS:
            with self.subTest(card=card["index"]):
                by_index = self.step1.assigned_card_buses(str(card["index"]), listing_run())
                self.assertEqual(by_index, self.step1.assigned_card_buses(card["uuid"], listing_run()))


class BothCardsGranted(GrantTestCase):
    def test_the_mask_is_the_one_a_build_always_had(self):
        expected = mask_before_the_pin_was_read(METASHAPE_DEVICES)
        self.assertEqual(expected, 3)
        for name, launch in self.launches():
            with self.subTest(started_from=name):
                os.environ.pop(PIN, None)
                os.environ.pop(LAUNCHER_CLAIM, None)
                launch(desktop_answer(CARDS))
                self.assertEqual(os.environ[PIN], ",".join(card["uuid"] for card in CARDS))
                self.assertTrue(self.step1.setup_gpu(run=listing_run()))
                self.assertEqual(self.app.gpu_mask, expected)
                self.assertFalse(self.app.cpu_enable)


class OneCardGranted(GrantTestCase):
    def test_only_the_granted_card_is_enabled(self):
        for position, card in enumerate(CARDS):
            for name, launch in self.launches():
                with self.subTest(card=card["index"], started_from=name):
                    os.environ.pop(PIN, None)
                    os.environ.pop(LAUNCHER_CLAIM, None)
                    launch(desktop_answer([card]))
                    self.assertEqual(os.environ[PIN], card["uuid"])
                    self.assertTrue(self.step1.setup_gpu(run=listing_run()))
                    self.assertEqual(self.app.gpu_mask, 1 << position)
                    self.assertEqual(bin(self.app.gpu_mask).count("1"), 1)


class NoCardNamed(GrantTestCase):
    def test_a_grant_that_names_no_card_leaves_no_pin_and_every_card(self):
        for name, launch in self.launches():
            with self.subTest(started_from=name):
                os.environ.pop(LAUNCHER_CLAIM, None)
                launch(desktop_answer([]))
                self.assertNotIn(PIN, os.environ)
                self.assertTrue(self.step1.setup_gpu(run=never_run))
                self.assertEqual(self.app.gpu_mask, mask_before_the_pin_was_read(METASHAPE_DEVICES))

    def test_a_desktop_that_cannot_be_reached_leaves_no_pin_and_every_card(self):
        self.launch_from_a_shell(desktop_answer([], decision="unregistered"))
        self.assertNotIn(PIN, os.environ)
        self.assertTrue(self.step1.setup_gpu(run=never_run))
        self.assertEqual(self.app.gpu_mask, mask_before_the_pin_was_read(METASHAPE_DEVICES))

    def test_the_empty_pin_the_checks_script_sets_is_no_pin(self):
        os.environ[PIN] = ""
        self.assertTrue(self.step1.setup_gpu(run=never_run))
        self.assertEqual(self.app.gpu_mask, mask_before_the_pin_was_read(METASHAPE_DEVICES))


class NothingTheDesktopSendsIsRefused(GrantTestCase):
    def start_step1(self):
        """Run step1.main() up to the point where it finds nothing left to build.

        Returns:
            None when main() returned; the exit code when it stopped the process.
        """
        finished = {"Step 1 complete": "True"}
        with mock.patch.multiple(self.step1,
                                 check_temp_free_space=mock.MagicMock(),
                                 acquire_project_lock=mock.MagicMock(),
                                 frame_model_dirs=mock.MagicMock(return_value=[FINISHED_TIMEPOINT]),
                                 get_transect_status=mock.MagicMock(return_value=finished)):
            with mock.patch.object(self.step1.registry_client, "configure", mock.MagicMock()):
                with mock.patch.object(self.step1.subprocess, "run", listing_run()):
                    try:
                        self.step1.main()
                    except SystemExit as stop:
                        return stop.code
        return None

    def test_step1_starts_on_every_grant(self):
        for go_cards in list(every_grant()) + [[]]:
            for name, launch in self.launches():
                with self.subTest(cards=[card["index"] for card in go_cards], started_from=name):
                    os.environ.pop(PIN, None)
                    os.environ.pop(LAUNCHER_CLAIM, None)
                    launch(desktop_answer(go_cards))
                    self.assertIsNone(self.start_step1())
                    wanted = sum(1 << CARDS.index(card) for card in go_cards) \
                        or mask_before_the_pin_was_read(METASHAPE_DEVICES)
                    self.assertEqual(self.app.gpu_mask, wanted)

    def test_a_card_that_is_not_on_the_machine_is_still_refused(self):
        os.environ[PIN] = "GPU-00000000-aaaa-bbbb-cccc-00000000dead"
        self.assertEqual(self.start_step1(), 1)
        self.assertEqual(self.app.gpu_mask, 0)


class TheCardSetupAtTheStart(GrantTestCase):
    def test_without_a_pin_it_sets_what_every_timepoint_sets_and_asks_nothing(self):
        with mock.patch.object(self.step1.subprocess, "run", never_run):
            self.assertTrue(self.step1.setup_gpu())
        at_start = list(self.app.sets)
        self.assertEqual(self.app.listed, 1)
        self.assertEqual(at_start, [("gpu_mask", 3), ("cpu_enable", False)])
        self.app.sets.clear()
        self.assertTrue(self.step1.setup_gpu(self.step1.enumerate_gpus(), run=never_run))
        self.assertEqual(self.app.sets, at_start)


if __name__ == "__main__":
    unittest.main()
