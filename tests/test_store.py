import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from idemgate.store import CONFLICT, EXECUTE, IN_FLIGHT, REPLAY, Store


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = Store(":memory:", clock=self.clock)

    def tearDown(self):
        self.store.close()

    def test_new_key_executes(self):
        decision = self.store.begin("k1", "fp")
        self.assertEqual(decision.verdict, EXECUTE)
        self.assertTrue(decision.owner)

    def test_same_key_same_parameters_while_running_is_in_flight(self):
        self.store.begin("k1", "fp")
        second = self.store.begin("k1", "fp")
        self.assertEqual(second.verdict, IN_FLIGHT)
        self.assertGreaterEqual(second.retry_after, 1)

    def test_finished_key_replays(self):
        first = self.store.begin("k1", "fp")
        self.assertTrue(self.store.finish("k1", first.owner, 200, '{"id":"ch_1"}'))
        again = self.store.begin("k1", "fp")
        self.assertEqual(again.verdict, REPLAY)
        self.assertEqual(again.record.response_code, 200)
        self.assertEqual(again.record.response_body, '{"id":"ch_1"}')

    def test_different_parameters_conflict(self):
        first = self.store.begin("k1", "fp-a")
        self.store.finish("k1", first.owner, 200, "{}")
        clash = self.store.begin("k1", "fp-b")
        self.assertEqual(clash.verdict, CONFLICT)

    def test_key_expires_and_is_treated_as_new(self):
        first = self.store.begin("k1", "fp", ttl=10)
        self.store.finish("k1", first.owner, 200, "{}", ttl=10)
        self.clock.now += 11
        again = self.store.begin("k1", "fp", ttl=10)
        self.assertEqual(again.verdict, EXECUTE)

    def test_expired_lease_is_taken_over(self):
        self.store.begin("k1", "fp", lease=5)
        self.clock.now += 6
        again = self.store.begin("k1", "fp", lease=5)
        self.assertEqual(again.verdict, EXECUTE)
        self.assertIsNotNone(again.record)  # a previous attempt existed

    def test_release_lets_the_retry_run(self):
        first = self.store.begin("k1", "fp")
        self.assertTrue(self.store.release("k1", first.owner))
        again = self.store.begin("k1", "fp")
        self.assertEqual(again.verdict, EXECUTE)

    def test_finish_from_a_lost_lease_does_not_overwrite(self):
        self.store.begin("k1", "fp", lease=5)
        self.clock.now += 6
        takeover = self.store.begin("k1", "fp", lease=5)
        self.assertFalse(self.store.finish("k1", "not-the-owner", 200, "{}"))
        self.assertTrue(self.store.finish("k1", takeover.owner, 200, "{}"))

    def test_purge_expired(self):
        first = self.store.begin("k1", "fp", ttl=1)
        self.store.finish("k1", first.owner, 200, "{}", ttl=1)
        self.clock.now += 2
        self.assertEqual(self.store.purge_expired(), 1)
        self.assertEqual(self.store.count(), 0)


if __name__ == "__main__":
    unittest.main()
