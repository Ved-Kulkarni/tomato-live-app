from app.database import normalize_database_url


def test_normalize_plain_postgresql_url_to_psycopg_driver():
    url = "postgresql://user:password@db.example.com:5432/orders"

    assert normalize_database_url(url) == (
        "postgresql+psycopg://user:password@db.example.com:5432/orders"
    )


def test_normalize_leaves_explicit_driver_unchanged():
    url = "postgresql+psycopg://user:password@db.example.com:5432/orders"

    assert normalize_database_url(url) == url
