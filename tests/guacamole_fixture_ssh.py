"""Disposable SSH endpoint for Docker CI. Do not deploy this in production."""
import socket
import threading
import time

import paramiko


class FixtureServer(paramiko.ServerInterface):
    def __init__(self):
        self.shell = threading.Event()

    def check_auth_password(self, username, password):
        return (paramiko.AUTH_SUCCESSFUL if (username, password) == ('fixture', 'fixture-only')
                else paramiko.AUTH_FAILED)

    def get_allowed_auths(self, username):
        return 'password'

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == 'session' else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_pty_request(self, channel, term, width, height, pixelwidth, pixelheight, modes):
        return True

    def check_channel_shell_request(self, channel):
        self.shell.set()
        return True

    def check_channel_window_change_request(self, channel, width, height, pixelwidth, pixelheight):
        return True


def handle(sock, key):
    transport = paramiko.Transport(sock)
    transport.add_server_key(key)
    server = FixtureServer()
    try:
        transport.start_server(server=server)
        channel = transport.accept(15)
        if channel is not None and server.shell.wait(15):
            channel.send(b'IT Inventory synthetic SSH shell\r\n$ ')
            print('FIXTURE_SHELL_OPEN', flush=True)
            end = time.monotonic() + 30
            while transport.is_active() and time.monotonic() < end:
                time.sleep(0.1)
    finally:
        transport.close()


if __name__ == '__main__':
    key = paramiko.RSAKey.generate(2048)
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('0.0.0.0', 2222))
        listener.listen(4)
        print('FIXTURE_READY', flush=True)
        while True:
            sock, _ = listener.accept()
            threading.Thread(target=handle, args=(sock, key), daemon=True).start()
