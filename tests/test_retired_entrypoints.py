"""Retired unauthenticated development entry points must not launch."""
import ast
import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('path', ['app_backup.py', 'templates/kkm/run.py'])
def test_retired_script_does_not_import_or_start_server(path):
    source = ROOT / path
    tree = ast.parse(source.read_text())
    # Reject any reintroduction of server imports or callable setup before
    # executing the deliberately inert stub.
    assert not any(isinstance(node, (ast.Import, ast.ImportFrom, ast.Call))
                   and not (isinstance(node, ast.Call) and
                            isinstance(node.func, ast.Name) and node.func.id == 'SystemExit')
                   for node in ast.walk(tree))
    with pytest.raises(SystemExit, match='disabled'):
        runpy.run_path(str(source), run_name='__main__')


def test_standalone_factory_is_disabled_without_importing_api():
    source = ROOT / 'templates/kkm/app/__init__.py'
    tree = ast.parse(source.read_text())
    assert not any(isinstance(node, (ast.Import, ast.ImportFrom)) for node in ast.walk(tree))
    namespace = runpy.run_path(str(source))
    with pytest.raises(RuntimeError, match='Standalone KKM is disabled'):
        namespace['create_app']()
