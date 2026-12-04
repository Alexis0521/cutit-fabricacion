import os

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")
os.environ.setdefault("JWT_SECRET", "test-secret-that-is-long-enough")
os.environ.setdefault("MATERIALES_BASE_URL", "http://materials")
os.environ.setdefault("INVENTARIO_BASE_URL", "http://inventory")
os.environ.setdefault("NOTIFICACIONES_BASE_URL", "http://notifications")
os.environ.setdefault("CALLBACK_API_KEY", "test-key")
os.environ.setdefault("API_PORT", "8000")
os.environ.setdefault("EXTERNAL_MODE", "mock")

def pytest_sessionstart() -> None:
    if os.getenv("CI", "").lower() != "true":
        return
    dsn = os.getenv("FABRICACION_TEST_POSTGRES_URL")
    if not dsn:
        pytest.exit("CI requiere FABRICACION_TEST_POSTGRES_URL", returncode=2)
    try:
        url = make_url(dsn)
    except ArgumentError:
        pytest.exit("FABRICACION_TEST_POSTGRES_URL no es una URL válida", returncode=2)
    if (
        url.get_backend_name() != "postgresql"
        or url.host != "127.0.0.1"
        or url.database != "fabricacion_test"
        or url.query
    ):
        pytest.exit("CI requiere PostgreSQL aislado en 127.0.0.1/fabricacion_test", returncode=2)
