import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from idemgate.demo import run_all


class DemoTest(unittest.TestCase):
    def test_only_the_threaded_key_charges_once(self):
        rows = {row["name"]: row for row in run_all()}
        self.assertEqual(rows["no key at all"]["charges"], 2)
        self.assertEqual(rows["gate, 5xx released"]["charges"], 2)
        self.assertEqual(rows["gate, 5xx stored"]["charges"], 1)
        self.assertEqual(rows["gate + key threaded to the processor"]["charges"], 1)
        self.assertTrue(rows["gate + key threaded to the processor"]["replayed"])


if __name__ == "__main__":
    unittest.main()
