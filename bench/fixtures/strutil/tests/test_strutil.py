import unittest
import strutil


class StrutilTests(unittest.TestCase):
    def test_title(self):
        self.assertEqual(strutil.title("hello world"), "Hello World")

    def test_slugify_basic(self):
        self.assertEqual(strutil.slugify("Hello, World!"), "hello-world")

    def test_slugify_collapses_whitespace_and_dashes(self):
        self.assertEqual(strutil.slugify("  a  --  b "), "a-b")

    def test_slugify_empty(self):
        self.assertEqual(strutil.slugify("!!!"), "")
