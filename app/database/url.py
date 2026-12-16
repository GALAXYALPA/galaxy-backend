"""Shared PostgreSQL SQLAlchemy URL normalization."""

from sqlalchemy.engine import URL, make_url


_POSTGRESQL_SCHEMES = {"postgres", "postgresql", "postgresql+psycopg"}


def normalize_database_url(value: str | URL) -> str:
    """Use the installed psycopg2-binary driver for PostgreSQL URLs.

    SQLAlchemy URL mutation retains credentials, host, port, database and query
    options such as sslmode and channel_binding. Other database dialects are
    returned in their normalized SQLAlchemy form without changing drivers.
    """
    url = make_url(value) if isinstance(value, str) else value
    if url.drivername in _POSTGRESQL_SCHEMES:
        url = url.set(drivername="postgresql+psycopg2")
    return url.render_as_string(hide_password=False)
