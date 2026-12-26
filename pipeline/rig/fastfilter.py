"""PIL's MinFilter/MaxFilter, pixel for pixel, 30x faster.

PIL computes a square rank filter of size k by ranking all k*k pixels around each pixel; the render did that on every
frame for every arm, hand and body part (a 17-pixel MinFilter on an arm mask: 0.16 s, 73% of a frame on 2026-12-26).
A square min (or max) is separable: the min over rows of width k, then over columns of height k. The edges are
padded by repeating the edge pixel, as PIL's Image.expand does before its rank filter, so the result is identical
(tests/test_fastfilter.py compares them).
"""
from __future__ import annotations

import numpy as np
from PIL import Image
from numpy.lib.stride_tricks import sliding_window_view


def _rank(img: Image.Image, size: int, op) -> Image.Image:
    if img.mode not in ('L', '1') or size <= 1 or size % 2 == 0:
        from PIL import ImageFilter                      # anything else as PIL does it (PIL refuses even sizes)
        f = ImageFilter.MinFilter if op is np.min else ImageFilter.MaxFilter
        return img.filter(f(size))
    a = np.asarray(img.convert('L') if img.mode == '1' else img)
    r = size // 2
    p = np.pad(a, r, mode='edge')
    out = op(sliding_window_view(op(sliding_window_view(p, size, axis=1), axis=-1), size, axis=0), axis=-1)
    out = Image.fromarray(np.ascontiguousarray(out, dtype=np.uint8), 'L')
    return out.convert('1') if img.mode == '1' else out


def min_filter(img: Image.Image, size: int) -> Image.Image:
    """img.filter(ImageFilter.MinFilter(size)), the same pixels."""
    return _rank(img, size, np.min)


def max_filter(img: Image.Image, size: int) -> Image.Image:
    """img.filter(ImageFilter.MaxFilter(size)), the same pixels."""
    return _rank(img, size, np.max)
