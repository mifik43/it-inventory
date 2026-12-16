import pytest
import os
from pathlib import Path

from templates.base.database_helper import db, init_db, get_connection_string
from config import config

from flask import Flask

def test_environment():
    assert os.environ.get('POSTGRES_HOST') == "localhost"
    assert os.environ.get('POSTGRES_PORT') == '5432'
    assert os.environ.get('POSTGRES_DB') == 'test_db'
    assert os.environ.get('POSTGRES_USER') == 'postgres'
    assert os.environ.get('POSTGRES_PASSWORD') == 'password'

def test_new_db(app_and_db):
    from templates.auth.users import User
    assert User.query.count() == 1

    user = User.query.filter_by(username="admin").first()
    assert user.username == "admin"

    user = User.query.filter_by(username="user").first()
    assert user is None


def test_dockerfile_includes_sql_migrations():
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "dockerfile").read_text(encoding="utf-8")
    assert "COPY ./migrations/ ./migrations/" in dockerfile

    migration_files = list((root / "migrations").glob("*.sql"))
    assert migration_files, "Expected SQL migrations to be included in the Docker image"