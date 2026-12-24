import unittest

import shop


class Shop(unittest.TestCase):
    def test_postage(self):
        self.assertEqual([shop.postage(grams) for grams in (0, 4, 5, 200, 201, 300)], [0, 0, 1, 40, 40, 40])

    def test_light(self):
        self.assertEqual(shop.postage(12), 2)
