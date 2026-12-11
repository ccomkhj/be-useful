import unittest

from textkit import slugify, truncate, word_count


class SlugifyTest(unittest.TestCase):
    def test_lowercases(self):
        self.assertEqual(slugify("Hello, World!"), "hello-world")

    def test_strips(self):
        self.assertEqual(slugify("  Night Shift  "), "night-shift")


class WordCountTest(unittest.TestCase):
    def test_simple(self):
        self.assertEqual(word_count("one two three"), 3)

    def test_extra_whitespace(self):
        self.assertEqual(word_count("one  two\nthree "), 3)

    def test_empty(self):
        self.assertEqual(word_count(""), 0)


class TruncateTest(unittest.TestCase):
    def test_short_is_untouched(self):
        self.assertEqual(truncate("short", 10), "short")

    def test_result_fits_limit(self):
        self.assertEqual(truncate("a long sentence here", 10), "a long ...")
        self.assertLessEqual(len(truncate("a long sentence here", 10)), 10)


if __name__ == "__main__":
    unittest.main()
