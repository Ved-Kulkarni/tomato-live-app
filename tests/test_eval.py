from sqlalchemy import text

from app.config import settings
from app.models.rider import Rider
from app.models.user import User
from app.routes.eval import EvalActorsRequest, create_eval_actors


def test_eval_actors_persist_rider_user_before_rider_row(db_session, monkeypatch):
    monkeypatch.setattr(settings, "enable_eval_hooks", True)
    db_session.execute(text("PRAGMA foreign_keys = ON"))

    actors = create_eval_actors(
        EvalActorsRequest(
            riders=1,
            restaurants=1,
            customers=1,
            near={"lat": 12.9716, "lng": 77.5946},
            rider_capacity=2,
        ),
        db_session,
    )

    rider_id = actors["riders"][0]["id"]
    assert db_session.get(User, rider_id) is not None
    assert db_session.get(Rider, rider_id) is not None
