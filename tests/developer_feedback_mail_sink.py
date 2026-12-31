"""Loopback-only test SMTP sink with trusted synthetic TLS certificate."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import ipaddress
import socketserver
import ssl
from threading import Thread

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        def send(s):
            self.wfile.write(s + b'\r\n')
            self.wfile.flush()
        send(b'220 localhost fixture SMTP')
        envelope = []
        while True:
            line = self.rfile.readline()
            if not line:
                return
            line = line.rstrip(b'\r\n')
            upper = line.upper()
            if upper.startswith((b'EHLO ', b'HELO ')):
                send(b'250 localhost')
            elif upper.startswith(b'MAIL FROM:'):
                envelope = [line]
                send(b'250 OK')
            elif upper.startswith(b'RCPT TO:'):
                if self.server.reject:
                    send(b'550 Synthetic refusal')
                else:
                    envelope.append(line)
                    send(b'250 OK')
            elif upper == b'DATA':
                send(b'354 End with dot')
                body = []
                while True:
                    line = self.rfile.readline()
                    if not line:
                        return
                    if line == b'.\r\n':
                        break
                    body.append(line[1:] if line.startswith(b'..') else line)
                self.server.messages.append((envelope, b''.join(body)))
                send(b'250 Accepted')
            elif upper == b'QUIT':
                send(b'221 Bye')
                return
            elif upper == b'RSET':
                envelope = []
                send(b'250 OK')
            else:
                send(b'500 Unsupported')


class TLSFixture(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def get_request(self):
        conn, peer = super().get_request()
        try:
            return self.tls.wrap_socket(conn, server_side=True), peer
        except ssl.SSLError:
            conn.close()
            raise


class FeedbackMailSink:
    def __init__(self, path):
        path = Path(path)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=1)).add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), critical=False)
                .sign(key, hashes.SHA256()))
        self.cert = path / 'feedback-test-cert.pem'
        self.cert.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        keyfile = path / 'feedback-test-key.pem'
        keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.cert, keyfile)
        self.server = TLSFixture(('127.0.0.1', 0), Handler)
        self.server.tls = ctx
        self.server.messages = self.messages = []
        self.server.reject = False

    def configuration(self):
        return dict(DEVELOPER_FEEDBACK_TO='developer@example.invalid',
                    DEVELOPER_FEEDBACK_FROM='inventory@example.invalid',
                    DEVELOPER_FEEDBACK_SMTP_HOST='127.0.0.1',
                    DEVELOPER_FEEDBACK_SMTP_PORT=str(self.server.server_address[1]),
                    DEVELOPER_FEEDBACK_SMTP_MODE='ssl',
                    DEVELOPER_FEEDBACK_SMTP_USER='', DEVELOPER_FEEDBACK_SMTP_PASSWORD='')

    def __enter__(self):
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
