import unittest
from src.service import add

class ServiceTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)
