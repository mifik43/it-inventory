"""Generate and read labels locally. A scanned URL is data, never a redirect target."""
from io import BytesIO
import re
from urllib.parse import urlsplit

import zxingcpp
from flask import current_app, request, url_for
from PIL import Image, ImageOps

MAX_IMAGE_BYTES = 10 * 1024 * 1024


def tag(number):
    return f'IT-{number:06d}'


def origin():
    return (current_app.config.get('PUBLIC_ORIGIN') or request.host_url).rstrip('/')


def label_image(number, kind):
    if kind == 'qr':
        address = origin() + url_for('inventory.device', device_id=number)
        code = zxingcpp.create_barcode(address, zxingcpp.BarcodeFormat.QRCode, ec_level='M')
    else:
        code = zxingcpp.create_barcode(tag(number), zxingcpp.BarcodeFormat.Code128)
    output = BytesIO()
    Image.fromarray(code.to_image(scale=6)).save(output, 'PNG')
    output.seek(0)
    return output


def decode_photo(upload):
    data = upload.stream.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError('Размер снимка превышает 10 МБ.')
    try:
        with Image.open(BytesIO(data), formats=('JPEG', 'PNG', 'WEBP')) as image:
            if image.width * image.height > 25000000:
                raise ValueError('Слишком большое разрешение.')
            image.draft('L', (1600, 1600))
            image.thumbnail((1800, 1800))
            codes = zxingcpp.read_barcodes(
                ImageOps.exif_transpose(image).convert('L'),
                formats=(zxingcpp.BarcodeFormat.QRCode, zxingcpp.BarcodeFormat.Code128),
            )
    except (OSError, ValueError, Image.DecompressionBombError, RuntimeError):
        codes = []
    if len(codes) != 1:
        raise ValueError('Нужен снимок одной наклейки с QR-кодом или штрихкодом Code 128. Можно ввести номер вручную.')
    return codes[0].text


def scanned_device(query):
    photo = request.files.get('photo')
    raw = request.form.get('code', '').strip()
    if photo and photo.filename:
        if raw:
            raise ValueError('Оставьте один способ ввода — номер или снимок.')
        raw = decode_photo(photo).strip()
    if not raw or len(raw) > 1024 or not raw.isprintable():
        raise ValueError('Введите номер наклейки или серийный номер.')
    match = re.fullmatch(r'IT-([0-9]{1,10})', raw, re.IGNORECASE)
    if '://' in raw:
        try:
            address, base = urlsplit(raw), urlsplit(origin())
        except ValueError:
            raise ValueError('Некорректная ссылка QR-кода.') from None
        match = re.fullmatch(r'/inventory/d/([0-9]{1,10})', address.path)
        if not match or (address.scheme, address.netloc) != (base.scheme, base.netloc):
            raise ValueError('Нужен QR-код устройства с этого сайта.')
    if match:
        device = query.filter_by(id=int(match[1])).first()
    else:
        device = query.filter_by(serial_number=raw).first()
    if not device:
        raise ValueError('Устройство не найдено в выбранной организации.')
    return device
