"""Batch photo adjustment; approximate controls, not Photoshop algorithms."""
import argparse
import io
import math
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageCms, ImageOps

EXTENSIONS = {'.jpg', '.jpeg', '.png', '.tif', '.tiff', '.webp'}


def adjust(im, brightness, contrast, vibrance, saturation):
    # Work in encoded sRGB. A soft S curve preserves black/white and reduces
    # clipping relative to a linear offset; controls are deliberately heuristic.
    a = np.asarray(im, dtype=np.float32) / 255.0
    rgb = a[..., :3]
    rgb = np.clip(rgb, 0, 1)
    rgb = np.power(rgb, 2 ** (-brightness / 100.0))
    # Logistic-shaped contrast curve with exact endpoints.
    k = 1.0 + contrast / 100.0
    lo = np.power(rgb, k)
    hi = np.power(1.0 - rgb, k)
    rgb = lo / np.maximum(lo + hi, 1e-8)
    maximum = rgb.max(axis=2, keepdims=True)
    minimum = rgb.min(axis=2, keepdims=True)
    chroma = maximum - minimum
    # Increase weak colors more than already-vivid colors. This approximation
    # intentionally does not claim Photoshop's skin-tone protection.
    amount = saturation / 100.0 + vibrance / 100.0 * (1.0 - chroma)
    gray = rgb @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
    rgb = gray[..., None] + (rgb - gray[..., None]) * (1.0 + amount)
    a[..., :3] = np.clip(rgb, 0, 1)
    return Image.fromarray(np.round(a * 255).astype(np.uint8))


def center_luma(image, fraction=0.5):
    """Mean sRGB luma of the central square, 0..1 (1 = white)."""
    if 'A' in image.getbands() or 'transparency' in image.info:
        rgba = image.convert('RGBA')
        background = Image.new('RGBA', rgba.size, (255, 255, 255, 255))
        image = Image.alpha_composite(background, rgba)
    image = image.convert('RGB')
    width, height = image.size
    side = max(1, int(min(width, height) * fraction))
    left = (width - side) // 2
    top = (height - side) // 2
    patch = image.crop((left, top, left + side, top + side))
    patch.thumbnail((128, 128))
    pixels = np.asarray(patch, dtype=np.float32) / 255.0
    return float((pixels @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)).mean())


def brightness_for_luma(luma, target=0.5):
    """Brightness control value that moves the center toward `target`.

    adjust() maps a pixel v to v ** 2**(-brightness/100); inverting that at the
    measured center gives the control value. Only brightening is possible, so
    photos already at or above target get 0.
    """
    luma = min(max(luma, 0.02), 0.98)
    target = min(max(target, 0.02), 0.98)
    exponent = math.log(target) / math.log(luma)
    return int(round(min(100.0, max(0.0, -100.0 * math.log2(exponent)))))


def process(source, destination, args):
    with Image.open(source) as img:
        if img.format == 'PNG':
            with source.open('rb') as f:
                header = f.read(25)
            if len(header) < 25 or header[24] > 8:
                raise ValueError('PNG bit depth above 8 is unsupported')
        if img.format == 'TIFF':
            bits = img.tag_v2.get(258, (1,))
            bits = (bits,) if isinstance(bits, int) else bits
            if any(x > 8 for x in bits):
                raise ValueError('TIFF bit depth above 8 is unsupported')
        if img.mode not in ('RGB', 'RGBA', 'L', 'LA', 'P'):
            raise ValueError(f'unsupported mode {img.mode}; use an 8-bit RGB image')
        if getattr(img, 'n_frames', 1) != 1:
            if img.format != 'MPO':
                raise ValueError('animated or multipage images are not supported')
            entries = img._getmp().get(0xB002, [])
            kinds = [x.get('Attribute', {}).get('MPType', '') for x in entries]
            if (len(entries) != img.n_frames or not entries[0]['Attribute'].get('RepresentativeImageFlag')
                    or kinds[0] != 'Baseline MP Primary Image'
                    or not all(k.startswith('Large Thumbnail') for k in kinds[1:])):
                raise ValueError('MPO is not a primary image with thumbnail frames')
            img.seek(0)
        img = ImageOps.exif_transpose(img)
        has_alpha = 'A' in img.getbands() or 'transparency' in img.info
        alpha = img.convert('RGBA').getchannel('A') if has_alpha else None
        icc = img.info.get('icc_profile')
        if icc:
            src_profile = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            srgb = ImageCms.createProfile('sRGB')
            img = ImageCms.profileToProfile(img.convert('RGB'), src_profile, srgb, outputMode='RGB')
            output_icc = ImageCms.ImageCmsProfile(srgb).tobytes()
        else:
            img = img.convert('RGB')
            output_icc = None  # untagged input is assumed sRGB
        if alpha is not None:
            img.putalpha(alpha)
        result = adjust(img, args.brightness, args.contrast, args.vibrance, args.saturation)
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive creation prevents accidentally replacing existing output.
        with destination.open('xb') as f:
            try:
                kwargs = {'icc_profile': output_icc} if output_icc else {}
                result.save(f, format='PNG', **kwargs)
            except Exception:
                f.close()
                destination.unlink(missing_ok=True)
                raise


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('input', type=Path, help='input file or folder')
    p.add_argument('output', type=Path, help='output folder')
    p.add_argument('--recursive', action='store_true')
    for name, default in [('brightness', 40), ('contrast', 20), ('vibrance', 20), ('saturation', 10)]:
        p.add_argument('--' + name, type=float, default=default)
    args = p.parse_args()
    if any(not 0 <= getattr(args, n) <= 100 for n in ('brightness', 'contrast', 'vibrance', 'saturation')):
        p.error('controls must be between 0 and 100')
    src, out = args.input.resolve(), args.output.resolve()
    if not src.exists():
        p.error('input does not exist')
    if src.is_dir() and (out == src or out.is_relative_to(src)):
        p.error('output folder must be outside the input folder')
    if src.is_file() and out == src.parent:
        p.error('output folder must differ from the input file folder')
    if src.is_file():
        files = [src] if src.suffix.lower() in EXTENSIONS else []
        root = src.parent
    else:
        files = sorted(x for x in (src.rglob('*') if args.recursive else src.iterdir()) if x.is_file() and x.suffix.lower() in EXTENSIONS)
        root = src
    if not files:
        print('No supported images found.', file=sys.stderr)
        return 1
    failures = 0
    for file in files:
        dest = out / file.relative_to(root).parent / (file.name + '.png')
        try:
            process(file, dest, args)
            print(f'OK {file} -> {dest}')
        except Exception as e:
            failures += 1
            print(f'ERROR {file}: {e}', file=sys.stderr)
    print(f'Processed {len(files) - failures}/{len(files)}; failed {failures}.')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
