"""Minimal standard-library smoke test for the offline package boundary."""

import importlib
import unittest


class BootstrapTest(unittest.TestCase):
    def test_offline_package_imports(self) -> None:
        for name in ("trading", "trading.domain", "trading.data", "trading.research"):
            with self.subTest(package=name):
                self.assertIsNotNone(importlib.import_module(name))


if __name__ == "__main__":
    unittest.main()
