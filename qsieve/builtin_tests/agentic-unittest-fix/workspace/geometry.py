"""Simple geometry helpers (currently buggy)."""

import math


def circle_area(radius):
    """Area of a circle. BUG: returns pi*r instead of pi*r^2."""
    return math.pi * radius


def triangle_area(base, height):
    """Area of a triangle. BUG: missing the 1/2 factor."""
    return base * height


def hypotenuse(a, b):
    """Length of the hypotenuse. BUG: adds instead of using Pythagoras."""
    return a + b
