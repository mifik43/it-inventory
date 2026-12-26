"""Private creative files. Original downloads are attachments; previews are re-encoded rasters."""
import hashlib
import re
from pathlib import Path
from uuid import uuid4

from flask import current_app
from PIL import Image, ImageOps, UnidentifiedImageError

from models import MarketingAssetVersion, MarketingContentAsset, db

MIB = 1024 * 1024
LIMITS = {'.png': ('image', 15*MIB), '.jpg': ('image', 15*MIB), '.jpeg': ('image', 15*MIB),
          '.webp': ('image', 15*MIB), '.pdf': ('pdf', 25*MIB), '.mp4': ('video', 50*MIB)}
IMAGE_FORMATS = {'.png': 'PNG', '.jpg': 'JPEG', '.jpeg': 'JPEG', '.webp': 'WEBP'}
MAX_PIXELS = 20_000_000
ORG_QUOTA = 2 * 1024 * MIB
CATEGORIES = {'logo': 'Логотип и бренд', 'photo': 'Фото', 'banner': 'Баннер и макет',
              'video': 'Видео', 'document': 'Документ', 'other': 'Другое'}


def folder():
    return Path(current_app.instance_path) / 'marketing-assets'


def has_assets(content_id):
    return MarketingContentAsset.query.filter_by(content_id=content_id).first() is not None


def copy_links(source, dest):
    for link in MarketingContentAsset.query.filter_by(content_id=source.id, organization_id=source.organization_id).all():
        db.session.add(MarketingContentAsset(content_id=dest.id, asset_id=link.asset_id,
            organization_id=dest.organization_id, version_id=link.version_id, attached_at=dest.created_at))


def used_bytes(org_id):
    return db.session.query(db.func.coalesce(db.func.sum(MarketingAssetVersion.size_bytes), 0)).filter_by(
        organization_id=org_id).scalar()


def cleanup(paths):
    for path in paths:
        path.unlink(missing_ok=True)


def valid_key(key):
    return isinstance(key, str) and re.fullmatch(r'[0-9a-f]{32}', key) is not None


def image_preview(source, destination, extension, paths):
    try:
        with Image.open(source, formats=[IMAGE_FORMATS[extension]]) as image:
            if (image.format != IMAGE_FORMATS[extension] or image.width * image.height > MAX_PIXELS
                    or getattr(image, 'is_animated', False)):
                raise ValueError('Изображение должно быть статическим и не более 20 мегапикселей.')
            image.verify()
        with Image.open(source, formats=[IMAGE_FORMATS[extension]]) as image:
            image = ImageOps.exif_transpose(image)
            image.thumbnail((360, 240))
            if image.mode in ('RGBA', 'LA') or 'transparency' in image.info:
                rgba = image.convert('RGBA')
                background = Image.new('RGB', rgba.size, 'white')
                background.paste(rgba, mask=rgba.getchannel('A'))
                image = background
            with destination.open('xb') as output:
                paths.append(destination)
                destination.chmod(0o600)
                image.convert('RGB').save(output, 'JPEG', quality=82)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError):
        raise ValueError('Файл не является корректным изображением.') from None


def write_upload(upload, remaining, paths):
    if not upload or not upload.filename:
        raise ValueError('Выберите файл.')
    filename = Path(upload.filename.replace('\\', '/')).name.strip()
    extension = Path(filename).suffix.lower()
    if not filename or len(filename) > 200 or not filename.isprintable() or extension not in LIMITS:
        raise ValueError('Допустимы PNG, JPEG, WebP, PDF и MP4.')
    kind, limit = LIMITS[extension]
    if remaining <= 0:
        raise ValueError('Организация достигла лимита медиатеки (2 ГБ).')
    root = folder()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = uuid4().hex
    source = root / key
    size = 0
    digest = hashlib.sha256()
    with source.open('xb') as output:
        paths.append(source)
        source.chmod(0o600)
        while chunk := upload.stream.read(65536):
            size += len(chunk)
            if size > limit or size > remaining:
                raise ValueError('Файл превышает лимит формата или свободного места организации.')
            digest.update(chunk)
            output.write(chunk)
    if not size:
        raise ValueError('Пустой файл.')
    if kind == 'image':
        preview = root / (key + '.preview.jpg')
        image_preview(source, preview, extension, paths)
    else:
        with source.open('rb') as data:
            head = data.read(32)
            if kind == 'pdf':
                data.seek(max(0, size-2048))
                if not head.startswith(b'%PDF-') or b'%%EOF' not in data.read():
                    raise ValueError('Файл не похож на PDF.')
            elif len(head) < 16 or head[4:8] != b'ftyp' or not 16 <= int.from_bytes(head[:4], 'big') <= size:
                raise ValueError('Файл не похож на MP4.')
    return {'filename': filename, 'kind': kind, 'storage_key': key, 'size_bytes': size, 'sha256': digest.hexdigest()}
