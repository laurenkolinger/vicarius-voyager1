"""
Module:  tests/headless/synthetic_frames.py
Purpose: Make a few small made-up photos of a textured, gently bumpy patch of ground, seen by a pinhole
         camera from different places, so a real Metashape can align them. Nothing comes from a real
         survey: every pixel is computed from a seeded random texture. A different seed makes a different
         patch, so three chunks of one project do not hold the same scene.
Inputs:  make_frames(folder, seed, count): an empty or new folder, a whole-number seed, a photo count.
Outputs: <count> jpg files named frame_000001.jpg and up in the folder.
Launch:  imported by test_continuation_save_real.py and run by /usr/bin/python3 (numpy and Pillow).
"""
import pathlib

import numpy as np
from PIL import Image, ImageFilter

WIDTH, HEIGHT = 640, 480
FOCAL_PX = 520.0                    # a pinhole focal length in pixels: about 63 degrees across the frame
PATCH_HALF_M = 2.5                  # the patch spans -2.5 .. 2.5 m in x and y
CAMERA_HEIGHT_M = 3.0
RELIEF_M = 0.25                     # the patch is bumpy so the views are not one flat plane
TEXTURE_PX = 1536
MIN_COUNT, MAX_COUNT = 6, 64
FALLOFF = 0.25                      # strength lost per octave exponent; a low value keeps fine detail for feature matching
RAY_ITERATIONS = 8                  # fixed-point steps that find where each ray meets the bumpy patch
ROWS = 2                            # the camera passes over the patch in this many lines
TILT_JITTER_M = 0.15                # each look-at point is moved by up to this much, so no two views are alike


def _noise(seed, size, octaves):
    """A smooth random field in 0..1 made of `octaves` blurred layers of seeded noise, shaped (size, size)."""
    rng = np.random.default_rng(seed)
    field = np.zeros((size, size))
    for octave in range(octaves):
        cells = 8 * 2 ** octave
        layer = rng.random((cells, cells)) * 255
        image = Image.fromarray(layer.astype(np.uint8)).resize((size, size), Image.BICUBIC)
        field += np.asarray(image, dtype=float) / 255 / 2 ** (octave * FALLOFF)
    field -= field.min()
    return field / field.max()


def _sample(field, xs, ys):
    """Bilinear samples of `field` at patch coordinates (metres), clipped to the patch."""
    size = field.shape[0]
    u = np.clip((xs + PATCH_HALF_M) / (2 * PATCH_HALF_M), 0, 1) * (size - 1)
    v = np.clip((ys + PATCH_HALF_M) / (2 * PATCH_HALF_M), 0, 1) * (size - 1)
    u0, v0 = np.floor(u).astype(int), np.floor(v).astype(int)
    u1, v1 = np.minimum(u0 + 1, size - 1), np.minimum(v0 + 1, size - 1)
    fu, fv = u - u0, v - v0
    return (field[v0, u0] * (1 - fu) * (1 - fv) + field[v0, u1] * fu * (1 - fv)
            + field[v1, u0] * (1 - fu) * fv + field[v1, u1] * fu * fv)


def _camera(index, count, rng):
    """(centre, rotation matrix whose rows are the camera's right, down and forward axes) of photo `index`."""
    per_row = -(-count // ROWS)
    row, col = divmod(index, per_row)
    x = -1.5 + 3.0 * col / max(per_row - 1, 1)
    y = -0.8 + 1.6 * row / max(ROWS - 1, 1)
    centre = np.array([x, y, CAMERA_HEIGHT_M])
    target = np.array([x * 0.3, y * 0.3, 0.0]) + rng.uniform(-TILT_JITTER_M, TILT_JITTER_M, 3) * [1, 1, 0]
    forward = (target - centre) / np.linalg.norm(target - centre)
    right = np.cross(forward, [0.0, 1.0, 0.0])
    right /= np.linalg.norm(right)
    down = np.cross(forward, right)
    return centre, np.vstack([right, down, forward])


def _render(centre, rotation, height_field, texture):
    """One photo (uint8 HxWx3): each pixel's ray is followed to the bumpy patch and the texture read there."""
    px, py = np.meshgrid(np.arange(WIDTH) - WIDTH / 2 + 0.5, np.arange(HEIGHT) - HEIGHT / 2 + 0.5)
    rays = (px[..., None] * rotation[0] + py[..., None] * rotation[1] + FOCAL_PX * rotation[2])
    rays /= np.linalg.norm(rays, axis=-1, keepdims=True)
    t = (centre[2] - 0.0) / np.maximum(-rays[..., 2], 1e-6)
    for _ in range(RAY_ITERATIONS):
        point = centre + t[..., None] * rays
        ground = _sample(height_field, point[..., 0], point[..., 1]) * RELIEF_M
        t = (centre[2] - ground) / np.maximum(-rays[..., 2], 1e-6)
    point = centre + t[..., None] * rays
    shade = _sample(texture[0], point[..., 0], point[..., 1])
    channels = [_sample(texture[i], point[..., 0], point[..., 1]) for i in range(3)]
    image = np.stack([np.clip(0.25 + 0.75 * c * (0.7 + 0.3 * shade), 0, 1) for c in channels], axis=-1)
    return (image * 255).astype(np.uint8)


def make_frames(folder, seed, count):
    """Write `count` made-up photos of the patch for `seed` into `folder`; return the sorted list of their paths.

    Parameters:
        folder: a folder that does not exist yet or is empty; it is created.
        seed: a whole number; the same seed gives the same photos byte for byte.
        count: how many photos, MIN_COUNT to MAX_COUNT.

    Raises:
        ValueError: a count or seed of the wrong kind or size.
        FileExistsError: the folder already holds files; nothing is written over.
    """
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be a whole number, got %r" % (seed,))
    if isinstance(count, bool) or not isinstance(count, int) or not MIN_COUNT <= count <= MAX_COUNT:
        raise ValueError("count must be a whole number from %d to %d, got %r" % (MIN_COUNT, MAX_COUNT, count))
    target = pathlib.Path(folder)
    if target.exists() and any(target.iterdir()):
        raise FileExistsError("%s already holds files; synthetic photos are never written over them" % target)
    target.mkdir(parents=True, exist_ok=True)
    texture = [_noise(seed * 10 + i, TEXTURE_PX, 8) for i in range(3)]
    height_field = _noise(seed * 10 + 7, TEXTURE_PX, 3)
    rng = np.random.default_rng(seed)
    paths = []
    for index in range(count):
        centre, rotation = _camera(index, count, rng)
        path = target / ("frame_%06d.jpg" % (index + 1))
        Image.fromarray(_render(centre, rotation, height_field, texture)).filter(
            ImageFilter.GaussianBlur(0.4)).save(path, quality=92)
        paths.append(str(path))
    return paths
