"""Recency weighting for observed interactions."""

import math

TAU = 180 * 86400.0


def decay(at, max_at):
    return math.exp(-(max_at - at) / TAU)
