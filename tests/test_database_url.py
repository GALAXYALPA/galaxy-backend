from sqlalchemy.engine import make_url

from app.database.url import normalize_database_url


def test_railway_postgres_scheme_uses_installed_psycopg2_driver():
    original = "postgresql://user:p%40ss%3Aword@db.railway.internal:5432/alpa?sslmode=require&application_name=galaxy"
    normalized = make_url(normalize_database_url(original))

    assert normalized.drivername == "postgresql+psycopg2"
    assert normalized.username == "user"
    assert normalized.password == "p@ss:word"
    assert normalized.host == "db.railway.internal"
    assert normalized.port == 5432
    assert normalized.database == "alpa"
    assert normalized.query == {"sslmode": "require", "application_name": "galaxy"}


def test_postgres_alias_uses_installed_driver():
    normalized = make_url(normalize_database_url("postgres://user:password@127.0.0.1:5432/alpa"))

    assert normalized.drivername == "postgresql+psycopg2"
    assert normalized.host == "127.0.0.1"


def test_explicit_psycopg_driver_is_normalized_to_installed_driver():
    normalized = make_url(normalize_database_url("postgresql+psycopg://user:password@localhost/alpa"))

    assert normalized.drivername == "postgresql+psycopg2"


def test_explicit_psycopg2_url_preserves_encoded_password_and_tls_query():
    original = "postgresql+psycopg2://user:p%40ss%3A%25word@postgres.railway.internal:5432/alpa?sslmode=verify-full"
    normalized = make_url(normalize_database_url(original))

    assert normalized.drivername == "postgresql+psycopg2"
    assert normalized.password == "p@ss:%word"
    assert normalized.query == {"sslmode": "verify-full"}


def test_non_postgresql_urls_keep_their_dialect():
    normalized = make_url(normalize_database_url("sqlite:///./test.db"))

    assert normalized.drivername == "sqlite"
    assert normalized.database == "./test.db"
