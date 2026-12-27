"""Initialize Tomato Live database tables, PostGIS GiST index, and optional demo users.

Usage:
    python -m scripts.init_db
    python -m scripts.init_db --seed
"""

import argparse

from sqlalchemy import select, text

from app.database import Base, SessionLocal, engine
from app.models import DispatchOffer, Order, PaymentEvent, Rider, User  # noqa: F401
from app.services.auth import register_user

DEMO_USERS = [
    ("customer@example.com", "demo1234", "customer"),
    ("restaurant@example.com", "demo1234", "restaurant"),
    ("rider@example.com", "demo1234", "rider"),
    ("admin@example.com", "demo1234", "admin"),
]


def init_schema() -> None:
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))

    Base.metadata.create_all(bind=engine)

    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE INDEX IF NOT EXISTS ix_riders_location_gist
                    ON riders USING GIST ((ST_SetSRID(ST_MakePoint(lng, lat), 4326)::geography))
                    WHERE lat IS NOT NULL AND lng IS NOT NULL
                    """
                )
            )
    print(f"Schema initialized on {engine.dialect.name}")


def seed_demo_users() -> None:
    db = SessionLocal()
    try:
        for email, password, role in DEMO_USERS:
            existing = db.scalar(select(User).where(User.email == email))
            if existing is None:
                register_user(db, email, password, role)
                print(f"Seeded {role}: {email}")
            else:
                print(f"Already exists: {email}")
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", action="store_true", help="Create demo test logins")
    args = parser.parse_args()

    init_schema()
    if args.seed:
        seed_demo_users()
