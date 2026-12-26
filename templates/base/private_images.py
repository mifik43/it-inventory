"""Decode only bounded raster images and never serve uploaded bytes as active HTML."""
from io import BytesIO

from flask import abort, send_file
from PIL import Image, ImageOps, UnidentifiedImageError

MAX_BYTES = 16 * 1024 * 1024
MAX_PIXELS = 20_000_000


def jpeg_bytes(source):
    try:
        with Image.open(source, formats=['JPEG', 'PNG', 'WEBP', 'GIF', 'BMP']) as img:
            if img.width * img.height > MAX_PIXELS:
                raise ValueError('Изображение слишком большое')
            image = ImageOps.exif_transpose(img).convert('RGB')
            output = BytesIO()
            image.save(output, format='JPEG', quality=90)
            output.seek(0)
            return output
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise ValueError('Некорректное изображение') from exc


def private_image_response(path):
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        abort(404)
    try:
        output = jpeg_bytes(path)
    except ValueError:
        abort(404)
    response = send_file(output, mimetype='image/jpeg', max_age=0)
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response
