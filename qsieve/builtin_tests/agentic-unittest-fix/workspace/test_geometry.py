import math
import unittest

from geometry import circle_area, hypotenuse, triangle_area


class TestGeometry(unittest.TestCase):
    def test_circle_area(self):
        self.assertAlmostEqual(circle_area(2), math.pi * 4, places=6)

    def test_circle_area_zero(self):
        self.assertAlmostEqual(circle_area(0), 0.0, places=6)

    def test_triangle_area(self):
        self.assertAlmostEqual(triangle_area(4, 3), 6.0, places=6)

    def test_triangle_area_zero_base(self):
        self.assertAlmostEqual(triangle_area(0, 5), 0.0, places=6)

    def test_hypotenuse(self):
        self.assertAlmostEqual(hypotenuse(3, 4), 5.0, places=6)

    def test_hypotenuse_isoceles(self):
        self.assertAlmostEqual(hypotenuse(1, 1), math.sqrt(2), places=6)


if __name__ == "__main__":
    unittest.main()
