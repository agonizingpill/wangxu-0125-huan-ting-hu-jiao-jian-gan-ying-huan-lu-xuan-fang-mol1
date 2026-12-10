"""等值补登、契约暂停与恢复、生效份数统计和幂等重试。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest

from domain import contracts, hearing_features, loops, recommendations, rooms, samples
from runtime import dispatch
from runtime.errors import BusinessError
from tests.support import BusinessCase


def register_sample(conn, ref="story-sample", unit="dB", value=80, loop="loop-4"):
    return samples.apply(conn, {
        "ref": ref,
        "loop_key": loop,
        "unit": unit,
        "value": value,
        "loops": loop,
    }, "operator")


def recopy(conn, ref, unit, value, loop="loop-4"):
    current = samples.current(conn, ref)
    return samples.apply(conn, {
        "ref": ref,
        "loop_key": loop,
        "unit": unit,
        "value": value,
        "loops": loop,
        "expected_revision": current["revision"],
    }, "operator")


def sign_contract(conn, ref, sample_ref, version=3):
    return contracts.apply(conn, {
        "ref": ref,
        "version": version,
        "unit": "dB",
        "sample_key": sample_ref,
        "samples": sample_ref,
    }, "operator")


class EquivalentRecopyTests(BusinessCase):
    kind = "samples"

    def test_equivalent_recopies_keep_contract_live(self):
        register_sample(self.conn)
        sign_contract(self.conn, "story-contract", "story-sample")
        for unit, value in [("mV", 100), ("dB", 80)] * 4:
            recopy(self.conn, "story-sample", unit, value)
            self.assertIsNotNone(contracts.read_live(self.conn, "story-contract"))
        self.assertEqual(samples.current(self.conn, "story-sample")["revision"], 9)
        history = samples.history(self.conn, {"ref": "story-sample"}, "operator")
        self.assertEqual(len(history["revisions"]), 9)
        inspected = contracts.inspect(self.conn, {"ref": "story-contract"}, "viewer")
        self.assertEqual(inspected["status"], "current")
        self.assertEqual(inspected["samples_revision"], 1)
        self.assertEqual(inspected["signed_sample"]["value"], 80)

    def test_opening_survives_equivalent_recopies(self):
        rooms.apply(self.conn, {"ref": "room-north", "building": "北塔", "seats": 6}, "operator")
        loops.apply(self.conn, {
            "ref": "loop-north", "room_key": "room-north", "protocol": "IEC60118",
            "signal": 90, "rooms": "room-north",
        }, "operator")
        register_sample(self.conn, ref="sample-north", loop="loop-north")
        sign_contract(self.conn, "contract-north", "sample-north")
        recommendations.apply(self.conn, {
            "ref": "rec-north", "contract_key": "contract-north", "room_key": "room-north",
            "fallback": False, "contracts": "contract-north", "rooms": "room-north",
        }, "operator")
        for unit, value in [("mV", 100), ("dB", 80)] * 4:
            recopy(self.conn, "sample-north", unit, value, loop="loop-north")
        found = hearing_features.search_loops(
            self.conn, {"building": "北塔", "people": 4, "feature_version": 3}, "viewer")
        self.assertEqual(found["status"], "verified")
        self.assertEqual([item["room"] for item in found["confirmed"]], ["room-north"])
        self.assertEqual(found["confirmed"][0]["calibrated_level"], 80.0)

    def test_late_differing_record_pauses_and_retract_restores(self):
        register_sample(self.conn)
        sign_contract(self.conn, "story-contract", "story-sample")
        recopy(self.conn, "story-sample", "dB", 75)
        self.assertIsNotNone(samples.read_live(self.conn, "story-sample"))
        self.assertIsNone(contracts.read_live(self.conn, "story-contract"))
        inspected = contracts.inspect(self.conn, {"ref": "story-contract"}, "operator")
        self.assertEqual(inspected["status"], "unavailable")
        self.assertEqual(inspected["signed_sample"]["loop_key"], "loop-4")
        self.assertEqual(inspected["signed_sample"]["unit"], "dB")
        self.assertEqual(inspected["signed_sample"]["value"], 80)
        public = contracts.inspect(self.conn, {"ref": "story-contract"}, "viewer")
        self.assertEqual(public, {"ref": "story-contract", "revision": 1, "status": "unavailable"})
        gone = samples.withdraw(self.conn, {
            "ref": "story-sample", "expected_revision": 2, "reason": "错抄撤回",
        }, "admin")
        self.assertEqual((gone["revision"], gone["status"]), (1, "restored"))
        self.assertIsNotNone(contracts.read_live(self.conn, "story-contract"))
        restored = samples.inspect(self.conn, {"ref": "story-sample"}, "viewer")
        self.assertEqual((restored["revision"], restored["value"], restored["status"]), (1, 80, "current"))

    def test_withdrawing_first_registration_closes_reference(self):
        register_sample(self.conn)
        result = samples.withdraw(self.conn, {
            "ref": "story-sample", "expected_revision": 1, "reason": "source withdrawn",
        }, "admin")
        self.assertEqual((result["revision"], result["status"]), (2, "withdrawn"))
        self.assertIsNone(samples.read_live(self.conn, "story-sample"))
        with self.assertRaises(BusinessError) as failure:
            samples.apply(self.conn, {
                "ref": "story-sample", "loop_key": "loop-4", "unit": "dB",
                "value": 80, "loops": "loop-4", "expected_revision": 2,
            }, "operator")
        self.assertEqual(failure.exception.code, "withdrawn")

    def test_live_tally_counts_128_contracts_quickly(self):
        register_sample(self.conn)
        for index in range(128):
            sign_contract(self.conn, f"bulk-{index:03d}", "story-sample")
        tally = contracts.count(self.conn, {"samples": "story-sample"}, "viewer")
        self.assertEqual(tally, {"live": 128, "samples": "story-sample"})
        self.assertEqual(contracts.count(self.conn, {}, "viewer")["live"], 129)
        recopy(self.conn, "story-sample", "mV", 100)
        self.assertEqual(contracts.count(self.conn, {"samples": "story-sample"}, "viewer")["live"], 128)
        for _ in range(20):
            started = perf_counter()
            contracts.count(self.conn, {"samples": "story-sample"}, "viewer")
            self.assertLess(perf_counter() - started, 0.003)
        recopy(self.conn, "story-sample", "dB", 75)
        self.assertEqual(contracts.count(self.conn, {"samples": "story-sample"}, "viewer")["live"], 0)
        samples.withdraw(self.conn, {
            "ref": "story-sample", "expected_revision": 3, "reason": "错抄撤回",
        }, "admin")
        self.assertEqual(contracts.count(self.conn, {"samples": "story-sample"}, "viewer")["live"], 128)


class SigningRetryTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.path = Path(self.directory) / "test.sqlite3"

    def invoke(self, command, body, key=None):
        return dispatch.invoke(command, body, "operator", self.path, key)

    def test_contract_retry_with_same_key_does_not_duplicate(self):
        self.invoke("room", {"ref": "room-i", "building": "南塔", "seats": 6}, "k-room")
        self.invoke("loop", {
            "ref": "loop-i", "room_key": "room-i", "protocol": "IEC60118",
            "signal": 90, "rooms": "room-i",
        }, "k-loop")
        self.invoke("sample", {
            "ref": "sample-i", "loop_key": "loop-i", "unit": "dB",
            "value": 80, "loops": "loop-i",
        }, "k-sample")
        body = {
            "ref": "contract-i", "version": 3, "unit": "dB",
            "sample_key": "sample-i", "samples": "sample-i",
        }
        first = self.invoke("contract", body, "k-sign")
        second = self.invoke("contract", body, "k-sign")
        self.assertEqual(first, second)
        history = self.invoke("history-contract", {"ref": "contract-i"})
        self.assertEqual([entry["revision"] for entry in history["revisions"]], [1])
        tally = dispatch.invoke("count-contract", {"samples": "sample-i"}, "viewer", self.path)
        self.assertEqual(tally, {"live": 1, "samples": "sample-i"})
        with self.assertRaises(BusinessError) as failure:
            self.invoke("contract", body, "k-sign-2")
        self.assertEqual(failure.exception.code, "stale_revision")
        with self.assertRaises(BusinessError):
            self.invoke("contract", {**body, "unit": "db"}, "k-sign")
