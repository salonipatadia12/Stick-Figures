"""pipeline/rig/fastfilter.py gives PIL's MinFilter/MaxFilter pixel for pixel (the render's limbs, hands and parts)."""
import unittest

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from pipeline.rig.fastfilter import max_filter, min_filter


def shapes(w=301, h=257, seed=3):
    im = Image.new('L', (w, h), 0)
    d = ImageDraw.Draw(im)
    d.line([(10, 10), (200, 230), (290, 240)], fill=255, width=41)
    d.ellipse((0, 0, 40, 40), fill=180)                  # touching the corner: the edge padding must match PIL's
    d.rectangle((w - 30, 0, w - 1, 60), fill=90)
    noise = np.random.default_rng(seed).integers(0, 256, (h, w), dtype=np.uint8)
    return [im, Image.fromarray(noise)]


class SameAsPil(unittest.TestCase):
    def test_min_and_max_match_pil_for_every_size_the_render_uses(self):
        for im in shapes():
            for k in (3, 5, 9, 13, 17, 23, 41):
                self.assertTrue(np.array_equal(np.asarray(im.filter(ImageFilter.MinFilter(k))), np.asarray(min_filter(im, k))), k)
                self.assertTrue(np.array_equal(np.asarray(im.filter(ImageFilter.MaxFilter(k))), np.asarray(max_filter(im, k))), k)

    def test_other_modes_fall_back_to_pil(self):
        rgb = Image.merge('RGB', shapes()[1:] * 3)
        self.assertTrue(np.array_equal(np.asarray(rgb.filter(ImageFilter.MinFilter(5))), np.asarray(min_filter(rgb, 5))))
        self.assertEqual(min_filter(shapes()[0], 1).tobytes(), shapes()[0].tobytes())


if __name__ == '__main__':
    unittest.main()
