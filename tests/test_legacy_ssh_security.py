"""No device connections: verify host identity policy before credentials."""
from unittest.mock import patch

from network_inventory import collect_linux_ssh
from wtware_ssh import WTwareSSHClient
import paramiko


def test_inventory_refuses_unknown_host_without_fallback():
    with patch('paramiko.SSHClient') as factory:
        client = factory.return_value
        client.connect.side_effect = paramiko.SSHException('unknown host')
        info = collect_linux_ssh('192.0.2.1', 'fixture', 'fixture')
        assert 'error' in info
        client.load_system_host_keys.assert_called_once()
        assert isinstance(client.set_missing_host_key_policy.call_args.args[0], paramiko.RejectPolicy)
        client.close.assert_called_once()


def test_wtware_refuses_unknown_host():
    with patch('paramiko.SSHClient') as factory:
        client = factory.return_value
        client.connect.side_effect = paramiko.SSHException('unknown host')
        assert WTwareSSHClient().connect('192.0.2.1', 'fixture', 'fixture') is False
        client.load_system_host_keys.assert_called_once()
        assert isinstance(client.set_missing_host_key_policy.call_args.args[0], paramiko.RejectPolicy)
