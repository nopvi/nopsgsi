import unittest

from modules.build_manager import BuildError, display_name, safe_name


class BuildManagerTests(unittest.TestCase):
    def test_safe_name_accepts_build_names(self):
        self.assertEqual(safe_name("pixel-16_test"), "pixel-16_test")

    def test_safe_name_rejects_paths(self):
        with self.assertRaises(BuildError):
            safe_name("../outside")

    def test_display_name_removes_unsafe_characters(self):
        self.assertEqual(display_name("Pixel 16/Debug"), "Pixel_16_Debug")


if __name__ == "__main__":
    unittest.main()
