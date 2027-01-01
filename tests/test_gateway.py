import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from idemgate.gateway import Gateway, Ledger, LostResponse


class GatewayTest(unittest.TestCase):
    def test_each_call_without_a_key_is_a_new_charge(self):
        gw = Gateway()
        gw.create_charge(100)
        gw.create_charge(100)
        self.assertEqual(gw.ledger.count(), 2)

    def test_same_key_returns_the_same_charge(self):
        gw = Gateway()
        first = gw.create_charge(100, idempotency_key="k1")
        second = gw.create_charge(100, idempotency_key="k1")
        self.assertEqual(first["id"], second["id"])
        self.assertTrue(second["replayed"])
        self.assertEqual(gw.ledger.count(), 1)

    def test_lost_response_still_charges(self):
        gw = Gateway(drop_response_on=(1,))
        with self.assertRaises(LostResponse):
            gw.create_charge(100)
        self.assertEqual(gw.ledger.count(), 1)

    def test_lost_response_then_retry_with_key_is_one_charge(self):
        gw = Gateway(drop_response_on=(1,))
        with self.assertRaises(LostResponse):
            gw.create_charge(100, idempotency_key="k1")
        again = gw.create_charge(100, idempotency_key="k1")
        self.assertTrue(again["replayed"])
        self.assertEqual(gw.ledger.count(), 1)


if __name__ == "__main__":
    unittest.main()
