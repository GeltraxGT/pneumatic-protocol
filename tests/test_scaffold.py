import unittest

class ScaffoldTest(unittest.TestCase):
    def test_contract_present(self):
        import os
        self.assertTrue(os.path.exists(os.path.join(os.path.dirname(__file__), "..", "CONTRACT.md")))

if __name__ == "__main__":
    unittest.main()
