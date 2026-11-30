"""Provider registry and name parameterization: an injected provider never leaks agy names."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_tui.providers import DEFAULT_PROVIDER, get_provider, provider_names  # noqa: E402


class RegistryTests(unittest.TestCase):
    def test_default_provider_is_agy_and_is_registered(self) -> None:
        self.assertEqual(DEFAULT_PROVIDER, "agy")
        self.assertIn(DEFAULT_PROVIDER, provider_names())
        self.assertEqual(get_provider().name, "agy")
        self.assertEqual(get_provider(DEFAULT_PROVIDER).name, "agy")

    def test_unknown_name_is_a_value_error_that_lists_the_known_names(self) -> None:
        with self.assertRaises(ValueError) as caught:
            get_provider("nope")
        self.assertIn("'nope'", str(caught.exception))
        self.assertIn("agy", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
