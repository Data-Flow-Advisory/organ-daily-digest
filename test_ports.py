"""Tests for the connection-standard ports manifest (ports.json).

Mirrors ports_validate.py under unittest so the port checks run in the suite as
well as the standalone CI step. Includes negative-teeth: the validator must
REJECT an unknown type, an input port the organ never reads, and an output port
the organ never writes — proving the declared ports are TRUE connections, not
decorative name-coincidence.
"""
import importlib.util
import json
import unittest
from pathlib import Path

import ports_validate as pv

ROOT = Path(__file__).parent

ORGAN = ROOT / "organ.py"
_spec = importlib.util.spec_from_file_location("daily_digest_organ_pt", ORGAN)
organ = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(organ)


class TestPortsManifest(unittest.TestCase):
    def test_ports_json_parses_and_is_wellformed(self):
        ports = pv.load_ports()
        self.assertTrue(ports["inputs"] and ports["outputs"])
        for p in ports["inputs"] + ports["outputs"]:
            self.assertIsInstance(p["name"], str)
            self.assertTrue(p["name"])
            self.assertIsInstance(p["type"], str)
            self.assertTrue(p["type"])

    def test_every_declared_type_exists_in_vocabulary(self):
        pv.check_types_exist(pv.load_ports(), pv.load_vocabulary())

    def test_decide_reads_each_input_and_writes_each_output(self):
        pv.check_reads_and_writes(pv.load_ports(), organ)

    def test_validator_main_exits_zero(self):
        self.assertEqual(pv.main(), 0)

    def test_declared_ports_are_the_expected_names(self):
        ports = pv.load_ports()
        self.assertEqual(
            [(p["name"], p["type"]) for p in ports["inputs"]],
            [("subscriptions", "DigestSubscriptions")],
        )
        self.assertEqual(
            [(p["name"], p["type"]) for p in ports["outputs"]],
            [("due", "DigestDispatch")],
        )

    # -- negative teeth ----------------------------------------------------- #

    def test_unknown_type_is_rejected(self):
        bad = {"inputs": [{"name": "subscriptions", "type": "NotARealType"}],
               "outputs": [{"name": "due", "type": "DigestDispatch"}]}
        with self.assertRaises(ValueError):
            pv.check_types_exist(bad, pv.load_vocabulary())

    def test_unread_input_port_is_rejected(self):
        bad = {"inputs": [{"name": "never_read_key", "type": "DigestSubscriptions"}],
               "outputs": [{"name": "due", "type": "DigestDispatch"}]}
        with self.assertRaises(ValueError):
            pv.check_reads_and_writes(bad, organ)

    def test_unwritten_output_port_is_rejected(self):
        bad = {"inputs": [{"name": "subscriptions", "type": "DigestSubscriptions"}],
               "outputs": [{"name": "never_written_key", "type": "DigestDispatch"}]}
        with self.assertRaises(ValueError):
            pv.check_reads_and_writes(bad, organ)

    # -- the minted types are genuinely new (proposed upstream) ------------- #

    def test_minted_types_are_marked_proposed(self):
        vocab = json.loads((ROOT / "types.json").read_text())["types"]
        self.assertEqual(vocab["DigestSubscriptions"].get("_status"), "PROPOSED")
        self.assertEqual(vocab["DigestDispatch"].get("_status"), "PROPOSED")
        self.assertIn("organ-daily-digest", vocab["DigestDispatch"]["produced_by_eg"])


if __name__ == "__main__":
    unittest.main()
