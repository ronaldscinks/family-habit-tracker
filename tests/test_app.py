import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app.database import connection, init_db
from app.main import activity_summary, create_app
from app.security import hash_password, verify_password

PASSWORD = "family-pass-123"


@pytest.fixture
def env(tmp_path):
    db_path = str(tmp_path / "tracker.db")
    with TestClient(create_app({"DATABASE": db_path})) as client:
        yield client, db_path


def csrf(client, path="/dashboard"):
    response = client.get(path)
    assert response.status_code == 200, response.text
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match, response.text
    return match.group(1)


def setup_parent(client):
    response = client.post(
        "/setup",
        data={
            "display_name": "Parent One",
            "username": "parent1",
            "password": PASSWORD,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def create_account(client, db_path, username, display_name, role):
    token = csrf(client, "/users")
    response = client.post(
        "/users",
        data={
            "display_name": display_name,
            "username": username,
            "password": PASSWORD,
            "role": role,
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    with connection(db_path) as db:
        return db.execute(
            "SELECT id FROM users WHERE username = ?", (username,)
        ).fetchone()["id"]


def create_habit(client, db_path, name="Read"):
    token = csrf(client, "/habits")
    response = client.post(
        "/habits",
        data={"name": name, "description": "Read a book", "csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    with connection(db_path) as db:
        return db.execute("SELECT id FROM habits WHERE name = ?", (name,)).fetchone()["id"]


def create_goal(client, db_path, habit_id, target=1):
    token = csrf(client, "/goals")
    response = client.post(
        "/goals",
        data={
            "title": "Read every day",
            "habit_id": str(habit_id),
            "target_count": str(target),
            "period": "week",
            "start_date": date.today().isoformat(),
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    with connection(db_path) as db:
        return db.execute("SELECT id FROM goals WHERE habit_id = ?", (habit_id,)).fetchone()["id"]


def make_family(client, db_path):
    setup_parent(client)
    child_id = create_account(client, db_path, "kid", "Kid", "child")
    create_account(client, db_path, "parent2", "Parent Two", "parent")
    habit_id = create_habit(client, db_path)
    goal_id = create_goal(client, db_path, habit_id)
    return child_id, habit_id, goal_id


def logout(client):
    token = csrf(client)
    response = client.post(
        "/logout", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303, response.text


def login(client, username, password=PASSWORD):
    response = client.post(
        "/login",
        data={"username": username, "password": password},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def complete_habit(client, habit_id, completion_date, token=None):
    if token is None:
        token = csrf(client)
    return client.post(
        f"/habits/{habit_id}/complete",
        data={"completion_date": completion_date, "csrf_token": token},
        follow_redirects=False,
    )


def test_password_hashing():
    encoded = hash_password(PASSWORD)
    assert verify_password(PASSWORD, encoded)
    assert not verify_password("wrong-password", encoded)
    assert not verify_password(PASSWORD, "not-a-valid-hash")


def test_child_checkins_goals_and_activity(env):
    client, db_path = env
    child_id, habit_id, goal_id = make_family(client, db_path)
    assert child_id and goal_id
    logout(client)
    login(client, "kid")

    page = client.get("/dashboard")
    assert page.status_code == 200
    assert "Read" in page.text
    assert "Read every day" in page.text

    response = complete_habit(client, habit_id, date.today().isoformat())
    assert response.status_code == 303, response.text
    page = client.get("/dashboard").text
    assert "1 / 1" in page
    assert "100% complete" in page

    response = complete_habit(client, habit_id, date.today().isoformat())
    assert response.status_code == 303
    with connection(db_path) as db:
        count = db.execute(
            "SELECT COUNT(*) FROM completions WHERE habit_id = ? AND user_id = ?",
            (habit_id, child_id),
        ).fetchone()[0]
    assert count == 1

    activity = client.get("/activity")
    assert activity.status_code == 200
    assert "By day" in activity.text
    assert "By week" in activity.text
    assert "By month" in activity.text
    assert "Recent check-ins" in activity.text
    assert "Read" in activity.text

    with connection(db_path) as db:
        completion_id = db.execute(
            "SELECT id FROM completions WHERE habit_id = ? AND user_id = ?",
            (habit_id, child_id),
        ).fetchone()["id"]
    response = client.post(
        f"/completions/{completion_id}/delete",
        data={"csrf_token": csrf(client)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "0 / 1" in client.get("/dashboard").text
    assert client.get("/users").status_code == 403


def test_parent_reviews_and_updates_goals(env):
    client, db_path = env
    child_id, habit_id, goal_id = make_family(client, db_path)
    logout(client)
    login(client, "kid")
    assert complete_habit(client, habit_id, date.today().isoformat()).status_code == 303
    logout(client)
    login(client, "parent1")

    page = client.get(f"/dashboard?child={child_id}")
    assert page.status_code == 200
    assert "Done" in page.text
    assert "1 / 1" in page.text

    response = complete_habit(client, habit_id, date.today().isoformat())
    assert response.status_code == 403

    edit_page = client.get(f"/goals/{goal_id}/edit")
    assert edit_page.status_code == 200
    assert "Edit goal" in edit_page.text

    response = client.post(
        f"/goals/{goal_id}/edit",
        data={
            "title": "Read every day",
            "habit_id": str(habit_id),
            "target_count": "2",
            "period": "week",
            "start_date": date.today().isoformat(),
            "active": "1",
            "csrf_token": csrf(client, "/goals"),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    logout(client)
    login(client, "kid")
    assert "1 / 2" in client.get("/dashboard").text


def test_validation_csrf_and_login_errors(env):
    client, db_path = env
    setup_parent(client)
    create_account(client, db_path, "kid", "Kid", "child")
    habit_id = create_habit(client, db_path)
    logout(client)
    login(client, "kid")

    response = client.post(
        f"/habits/{habit_id}/complete",
        data={"completion_date": date.today().isoformat()},
        follow_redirects=False,
    )
    assert response.status_code == 400

    future = date.today() + timedelta(days=1)
    response = complete_habit(client, habit_id, future.isoformat())
    assert response.status_code == 400
    assert client.get("/users").status_code == 403

    logout(client)
    response = client.post(
        "/login",
        data={"username": "kid", "password": "incorrect"},
        follow_redirects=False,
    )
    assert response.status_code == 401


def test_activity_summary_groups_by_day_week_and_month(tmp_path):
    db_path = str(tmp_path / "activity.db")
    init_db(db_path)
    today = date(2025, 1, 15)
    with connection(db_path) as db:
        user_id = db.execute(
            "INSERT INTO users (username, display_name, role, password_hash) VALUES (?, ?, ?, ?)",
            ("kid", "Kid", "child", "unused"),
        ).lastrowid
        habit_id = db.execute(
            "INSERT INTO habits (name) VALUES (?)", ("Read",)
        ).lastrowid
        for completion_date in (
            date(2025, 1, 15),
            date(2025, 1, 14),
            date(2025, 1, 6),
            date(2024, 12, 20),
        ):
            db.execute(
                "INSERT INTO completions (habit_id, user_id, completion_date) VALUES (?, ?, ?)",
                (habit_id, user_id, completion_date.isoformat()),
            )
        summary = activity_summary(db, user_id, today)

    assert [row["count"] for row in summary["daily"]] == [0, 0, 0, 0, 0, 1, 1]
    assert [row["count"] for row in summary["weekly"]] == [0, 0, 1, 2]
    assert [row["count"] for row in summary["monthly"]] == [0, 0, 0, 0, 1, 3]
