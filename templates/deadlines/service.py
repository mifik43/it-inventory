import re
from datetime import date, datetime, timedelta, timezone

from cryptography import x509

KINDS = {'domain': 'Домен', 'tls': 'SSL-сертификат', 'maintenance': 'Техобслуживание',
         'warranty': 'Гарантия', 'replacement': 'Плановая замена'}
ASSET_KINDS = ('warranty', 'replacement')
HOST_KINDS = ('domain', 'tls')
RETIRED_STATUS = 'Списано'
MSK = timezone(timedelta(hours=3))


def today():
    return datetime.now(MSK).date()


def host_name(raw):
    try:
        name = raw.removesuffix('.').encode('idna').decode('ascii').lower()
    except UnicodeError:
        name = ''
    labels = name.split('.')
    if (len(labels) < 2 or len(name) > 200 or labels[-1].isdigit()
            or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels)):
        raise ValueError('Укажите доменное имя без протокола, пути и порта.')
    return name


def certificate_date(upload, name):
    data = upload.stream.read(65537)
    if len(data) > 65536 or b'PRIVATE KEY' in data:
        raise ValueError('Нужен один публичный сертификат до 64 КБ без закрытого ключа.')
    try:
        if data.strip().startswith(b'-----BEGIN CERTIFICATE-----'):
            if data.count(b'-----BEGIN') != 1 or not data.strip().endswith(b'-----END CERTIFICATE-----'):
                raise ValueError
            cert = x509.load_pem_x509_certificate(data)
        else:
            cert = x509.load_der_x509_certificate(data)
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = {dns.lower() for dns in san.get_values_for_type(x509.DNSName)}
        expiry = cert.not_valid_after_utc.astimezone(MSK).date()
    except (ValueError, x509.ExtensionNotFound, x509.DuplicateExtension, x509.UnsupportedGeneralNameType, OverflowError):
        raise ValueError('Нужен публичный сертификат PEM или DER с DNS-именами в SAN.') from None
    if name not in names and '*.' + name.split('.', 1)[1] not in names:
        raise ValueError('Сертификат не содержит указанное имя узла.')
    return expiry


def due_date(value, upload, kind, name):
    if upload and upload.filename:
        if kind != 'tls':
            raise ValueError('Загружать сертификат можно только для SSL.')
        return certificate_date(upload, name)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError('Укажите корректную дату.') from None


def next_service(row):
    if not row.interval_days:
        return None
    try:
        return today() + timedelta(days=row.interval_days)
    except OverflowError:
        raise ValueError('Проверьте интервал обслуживания.') from None
