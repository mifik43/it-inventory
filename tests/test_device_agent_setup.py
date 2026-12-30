"""Local token onboarding: no actual TCP or HTTPS connections."""
import errno
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import device_signal


def test_save_token_exclusive_private_file_and_no_network(tmp_path, monkeypatch, capsys):
    token = 'A' * 43
    prompt = Mock(return_value=token)
    connect = Mock()
    tcp = Mock()
    monkeypatch.setattr(device_signal.getpass, 'getpass', prompt)
    monkeypatch.setattr(device_signal, 'HTTPSConnection', connect)
    monkeypatch.setattr(device_signal, 'confirmed_tcp_state', tcp)
    target = tmp_path / 'device-1.token'
    device_signal.main(['--save-token', str(target)])
    assert target.read_text() == token + '\n'
    if os.name == 'posix':
        assert target.stat().st_mode & 0o777 == 0o600
    assert token not in capsys.readouterr().out
    connect.assert_not_called()
    tcp.assert_not_called()
    prompt.assert_called_once()

    with pytest.raises(SystemExit) as exc:
        device_signal.main(['--save-token', str(target)])
    assert exc.value.code == 1
    assert token not in capsys.readouterr().err
    assert target.read_text() == token + '\n'
    prompt.assert_called_once()  # do not even read secret for existing path

    if os.name == 'posix':
        link = tmp_path / 'dangling.token'
        link.symlink_to(tmp_path / 'does-not-exist')
        with pytest.raises(ValueError, match='уже существует'):
            device_signal.save_token_file(link)
        assert not (tmp_path / 'does-not-exist').exists()
    # A path created during secret input must also be protected.
    race = tmp_path / 'race.token'

    def racing_prompt(*_):
        race.write_text('existing confidential content')
        return token

    monkeypatch.setattr(device_signal.getpass, 'getpass', racing_prompt)
    with pytest.raises(ValueError, match='уже существует'):
        device_signal.save_token_file(race)
    assert race.read_text() == 'existing confidential content'


def test_invalid_or_visible_input_never_creates_file(tmp_path, monkeypatch):
    import warnings

    path = tmp_path / 'device.token'
    monkeypatch.setattr(device_signal.getpass, 'getpass', lambda *_: 'not-a-token')
    with pytest.raises(ValueError, match='43 символов'):
        device_signal.save_token_file(path)
    assert not path.exists()

    def visible_prompt(*_):
        warnings.warn('echo fallback', device_signal.getpass.GetPassWarning, stacklevel=1)
        pytest.fail('must abort before reading visible input')

    monkeypatch.setattr(device_signal.getpass, 'getpass', visible_prompt)
    with pytest.raises(ValueError, match='скрытым вводом'):
        device_signal.save_token_file(path)
    assert not path.exists()


def test_invalid_setup_rejected_before_probe_or_inventory(tmp_path, monkeypatch, capsys):
    tcp = Mock(return_value='down')
    http = Mock()
    inventory = Mock()
    monkeypatch.setattr(device_signal, 'confirmed_tcp_state', tcp)
    monkeypatch.setattr(device_signal, 'HTTPSConnection', http)
    monkeypatch.setattr(device_signal, 'collect_inventory', inventory)
    path = tmp_path / 'device.token'
    probe = ['--tcp-host', '192.0.2.179', '--tcp-port', '22', '--network', '192.0.2.0/24']
    with pytest.raises(SystemExit):
        device_signal.main(['https://inventory-fixture.example', str(path), *probe])
    assert '--save-token' in capsys.readouterr().err
    with pytest.raises(SystemExit):
        device_signal.main(['HTTPS_АДРЕС_САЙТА', str(path), *probe])
    assert 'HTTPS-адрес' in capsys.readouterr().err
    path.write_text('wrong confidential input')
    with pytest.raises(SystemExit):
        device_signal.main(['https://inventory-fixture.example', str(path), *probe])
    assert 'wrong confidential input' not in capsys.readouterr().err
    with pytest.raises(SystemExit):
        device_signal.main(['https://inventory-fixture.example', str(path), 'up', '--inventory'])
    tcp.assert_not_called()
    http.assert_not_called()
    inventory.assert_not_called()
    # Existing successful TCP invocation sends only state with its token.
    path.write_text('B' * 43)
    http.return_value.getresponse.return_value.status = 204
    device_signal.main(['https://inventory-fixture.example', str(path), *probe])
    tcp.assert_called_once_with('192.0.2.179', 22, '192.0.2.0/24')
    http.return_value.request.assert_called_once_with(
        'POST', '/monitoring/devices/signal', body='{"state": "down"}',
        headers={'Authorization': 'Bearer ' + 'B' * 43, 'Content-Type': 'application/json'})
    inventory.assert_not_called()


@pytest.mark.skipif(os.name != 'posix', reason='POSIX console and mode regression')
def test_actual_cli_prompt_does_not_echo_secret(tmp_path):
    import pty
    import select

    target = tmp_path / 'device-pty.token'
    executable = Path(device_signal.__file__)
    token = 'Q' * 43
    master, slave = pty.openpty()
    child = subprocess.Popen([sys.executable, str(executable), '--save-token', str(target)],
                             stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    output = bytearray()
    sent = False
    deadline = time.monotonic() + 10
    try:
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    output.extend(os.read(master, 4096))
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        break
                    raise
                if b'Enter:' in output and not sent:
                    os.write(master, (token + '\n').encode())
                    sent = True
            if child.poll() is not None and not select.select([master], [], [], 0)[0]:
                break
        assert sent and child.wait(timeout=2) == 0
        assert token.encode() not in output
        assert target.read_text() == token + '\n'
        assert target.stat().st_mode & 0o777 == 0o600
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        os.close(master)
