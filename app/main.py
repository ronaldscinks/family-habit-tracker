import hmac
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Iterator

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .database import connection, init_db
from .security import (
    hash_password,
    new_token,
    token_hash,
    valid_password,
    valid_username,
    verify_password,
)

SESSION_COOKIE = "family_session"
SESSION_SECONDS = 30 * 24 * 60 * 60
GOAL_FIELDS = ("title", "habit_id", "target_count", "period", "start_date")


class LoginRequired(Exception):
    pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db(app.state.config["DATABASE"])
    yield


def parse_date(value: str) -> date:
    return date.fromisoformat(value)


def shift_month(value: date, months: int) -> date:
    month_index = value.year * 12 + value.month - 1 + months
    return date(month_index // 12, month_index % 12 + 1, 1)


def get_children(db: sqlite3.Connection) -> list[dict]:
    rows = db.execute(
        "SELECT id, username, display_name FROM users WHERE role = 'child' ORDER BY display_name"
    ).fetchall()
    return [dict(row) for row in rows]


def get_habits(db: sqlite3.Connection, active_only: bool = False) -> list[dict]:
    query = "SELECT id, name, description, active FROM habits"
    if active_only:
        query += " WHERE active = 1"
    query += " ORDER BY active DESC, name"
    return [dict(row) for row in db.execute(query).fetchall()]


def get_goals(db: sqlite3.Connection, active_only: bool = False) -> list[dict]:
    query = """
        SELECT g.id, g.habit_id, g.title, g.target_count, g.period, g.start_date,
               g.active, h.name AS habit_name
        FROM goals g
        JOIN habits h ON h.id = g.habit_id
    """
    if active_only:
        query += " WHERE g.active = 1 AND h.active = 1"
    query += " ORDER BY g.active DESC, g.title"
    return [dict(row) for row in db.execute(query).fetchall()]


def get_goal(db: sqlite3.Connection, goal_id: int) -> dict:
    row = db.execute(
        """
        SELECT g.id, g.habit_id, g.title, g.target_count, g.period, g.start_date,
               g.active, h.name AS habit_name
        FROM goals g
        JOIN habits h ON h.id = g.habit_id
        WHERE g.id = ?
        """,
        (goal_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Goal not found")
    return dict(row)


def goal_progress(
    db: sqlite3.Connection, goal: dict, user_id: int, today: date
) -> dict:
    if goal["period"] == "week":
        period_start = today - timedelta(days=today.weekday())
    else:
        period_start = today.replace(day=1)
    start = max(period_start, parse_date(goal["start_date"]))
    progress = 0
    if start <= today:
        progress = db.execute(
            """
            SELECT COUNT(*) FROM completions
            WHERE habit_id = ? AND user_id = ?
              AND completion_date BETWEEN ? AND ?
            """,
            (goal["habit_id"], user_id, start.isoformat(), today.isoformat()),
        ).fetchone()[0]
    result = dict(goal)
    result.update(
        {
            "progress": progress,
            "percent": min(100, round(progress * 100 / goal["target_count"])),
            "period_start": start.isoformat(),
        }
    )
    return result


def activity_summary(
    db: sqlite3.Connection, user_id: int, today: date
) -> dict[str, list[dict]]:
    rows = db.execute(
        """
        SELECT completion_date, COUNT(*) AS count
        FROM completions
        WHERE user_id = ?
        GROUP BY completion_date
        """,
        (user_id,),
    ).fetchall()
    counts = {parse_date(row["completion_date"]): row["count"] for row in rows}

    daily = []
    for offset in range(6, -1, -1):
        day = today - timedelta(days=offset)
        daily.append(
            {
                "label": day.strftime("%a %d %b"),
                "count": counts.get(day, 0),
            }
        )

    current_week = today - timedelta(days=today.weekday())
    weekly = []
    for offset in range(3, -1, -1):
        week_start = current_week - timedelta(weeks=offset)
        week_end = week_start + timedelta(days=6)
        count = sum(
            value
            for day, value in counts.items()
            if week_start <= day <= week_end
        )
        weekly.append(
            {
                "label": f"{week_start.strftime('%d %b')} – {week_end.strftime('%d %b')}",
                "count": count,
            }
        )

    current_month = today.replace(day=1)
    monthly = []
    for offset in range(5, -1, -1):
        month = shift_month(current_month, -offset)
        count = sum(
            value
            for day, value in counts.items()
            if day.year == month.year and day.month == month.month
        )
        monthly.append({"label": month.strftime("%b %Y"), "count": count})

    return {"daily": daily, "weekly": weekly, "monthly": monthly}


def recent_completions(db: sqlite3.Connection, user_id: int) -> list[dict]:
    rows = db.execute(
        """
        SELECT c.id, c.completion_date, h.name AS habit_name
        FROM completions c
        JOIN habits h ON h.id = c.habit_id
        WHERE c.user_id = ?
        ORDER BY c.completion_date DESC, c.id DESC
        LIMIT 20
        """,
        (user_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def child_context(
    request: Request, db: sqlite3.Connection, user: dict
) -> tuple[dict | None, list[dict]]:
    if user["role"] == "child":
        return user, []
    children = get_children(db)
    selected = request.query_params.get("child")
    if selected is not None:
        for child in children:
            if str(child["id"]) == selected:
                return child, children
        raise HTTPException(status_code=404, detail="Child account not found")
    return (children[0] if children else None), children


def goal_values(form) -> dict[str, str]:
    return {key: str(form.get(key, "")).strip() for key in GOAL_FIELDS}


def clean_goal(values: dict[str, str]) -> dict:
    if not values["title"]:
        raise ValueError("Goal title is required.")
    try:
        habit_id = int(values["habit_id"])
    except ValueError as exc:
        raise ValueError("Choose a habit for this goal.") from exc
    try:
        target_count = int(values["target_count"])
    except ValueError as exc:
        raise ValueError("Target must be a whole number.") from exc
    if not 1 <= target_count <= 10000:
        raise ValueError("Target must be between 1 and 10,000.")
    if values["period"] not in {"week", "month"}:
        raise ValueError("Choose a weekly or monthly goal.")
    try:
        start_date = parse_date(values["start_date"])
    except ValueError as exc:
        raise ValueError("Enter a valid start date.") from exc
    return {
        "habit_id": habit_id,
        "title": values["title"],
        "target_count": target_count,
        "period": values["period"],
        "start_date": start_date.isoformat(),
    }


def account_values(form) -> dict[str, str]:
    return {
        "display_name": str(form.get("display_name", "")).strip(),
        "username": str(form.get("username", "")).strip().lower(),
        "role": str(form.get("role", "child")).strip(),
    }


def clean_account(values: dict[str, str], password: str) -> None:
    if not values["display_name"]:
        raise ValueError("Display name is required.")
    if not valid_username(values["username"]):
        raise ValueError(
            "Username must be 3–30 characters using letters, numbers, dots, dashes, or underscores."
        )
    if values["role"] not in {"parent", "child"}:
        raise ValueError("Choose a parent or child account.")
    if not valid_password(password):
        raise ValueError("Password must be between 8 and 1,024 characters.")


def create_app(config: dict | None = None) -> FastAPI:
    database_path = (config or {}).get(
        "DATABASE", os.environ.get("DATABASE_PATH", "family_habit_tracker.db")
    )
    app = FastAPI(title="Family Habit Tracker", lifespan=lifespan)
    app.state.config = {"DATABASE": database_path}
    base_path = Path(__file__).parent
    templates = Jinja2Templates(directory=str(base_path / "templates"))
    app.mount("/static", StaticFiles(directory=str(base_path / "static")), name="static")

    def render(
        request: Request, name: str, *, status_code: int = 200, **context
    ):
        context.setdefault("user", request.state.user)
        context.setdefault("csrf_token", request.state.csrf_token)
        context.setdefault("today", date.today().isoformat())
        return templates.TemplateResponse(
            request=request,
            name=name,
            context=context,
            status_code=status_code,
        )

    def redirect(url: str) -> RedirectResponse:
        return RedirectResponse(url=url, status_code=303)

    def get_db(request: Request) -> Iterator[sqlite3.Connection]:
        with connection(database_path) as db:
            yield db

    def require_user(request: Request) -> dict:
        if request.state.user is None:
            raise LoginRequired
        return request.state.user

    def require_parent(request: Request) -> dict:
        user = require_user(request)
        if user["role"] != "parent":
            raise HTTPException(status_code=403, detail="Parent access required")
        return user

    def require_child(request: Request) -> dict:
        user = require_user(request)
        if user["role"] != "child":
            raise HTTPException(status_code=403, detail="Child access required")
        return user

    def validate_csrf(request: Request, form) -> None:
        supplied = str(form.get("csrf_token", ""))
        expected = request.state.csrf_token or ""
        if not expected or not hmac.compare_digest(supplied, expected):
            raise HTTPException(status_code=400, detail="Invalid or missing CSRF token")

    def authenticated_redirect(
        request: Request, db: sqlite3.Connection, user_id: int
    ) -> RedirectResponse:
        token = new_token()
        csrf_token = new_token()
        expires_at = int(time.time()) + SESSION_SECONDS
        db.execute(
            "INSERT INTO sessions (token_hash, user_id, csrf_token, expires_at) VALUES (?, ?, ?, ?)",
            (token_hash(token), user_id, csrf_token, expires_at),
        )
        response = redirect("/dashboard")
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="lax",
            path="/",
        )
        return response

    @app.middleware("http")
    async def load_user(request: Request, call_next):
        request.state.user = None
        request.state.csrf_token = None
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            with connection(database_path) as db:
                row = db.execute(
                    """
                    SELECT u.id, u.username, u.display_name, u.role, s.csrf_token
                    FROM sessions s
                    JOIN users u ON u.id = s.user_id
                    WHERE s.token_hash = ? AND s.expires_at > ?
                    """,
                    (token_hash(token), int(time.time())),
                ).fetchone()
            if row is not None:
                request.state.user = dict(row)
                request.state.csrf_token = row["csrf_token"]
        return await call_next(request)

    @app.exception_handler(LoginRequired)
    async def login_required_handler(request: Request, exc: LoginRequired):
        return redirect("/login")

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/")
    def index(request: Request):
        return redirect("/dashboard" if request.state.user else "/login")

    @app.get("/setup")
    def setup_get(request: Request, db: sqlite3.Connection = Depends(get_db)):
        if request.state.user:
            return redirect("/dashboard")
        if db.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            return redirect("/login")
        return render(request, "setup.html", values={})

    @app.post("/setup")
    async def setup_post(request: Request, db: sqlite3.Connection = Depends(get_db)):
        if request.state.user:
            return redirect("/dashboard")
        if db.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            return redirect("/login")
        form = await request.form()
        values = {
            "display_name": str(form.get("display_name", "")).strip(),
            "username": str(form.get("username", "")).strip().lower(),
        }
        password = str(form.get("password", ""))
        try:
            if not values["display_name"]:
                raise ValueError("Display name is required.")
            if not valid_username(values["username"]):
                raise ValueError(
                    "Username must be 3–30 characters using letters, numbers, dots, dashes, or underscores."
                )
            if not valid_password(password):
                raise ValueError("Password must be between 8 and 1,024 characters.")
            user_id = db.execute(
                "INSERT INTO users (username, display_name, role, password_hash) VALUES (?, ?, 'parent', ?)",
                (values["username"], values["display_name"], hash_password(password)),
            ).lastrowid
        except ValueError as exc:
            return render(
                request, "setup.html", status_code=400, error=str(exc), values=values
            )
        except sqlite3.IntegrityError:
            return render(
                request,
                "setup.html",
                status_code=400,
                error="That username is already in use.",
                values=values,
            )
        return authenticated_redirect(request, db, user_id)

    @app.get("/login")
    def login_get(request: Request):
        if request.state.user:
            return redirect("/dashboard")
        return render(request, "login.html", values={})

    @app.post("/login")
    async def login_post(request: Request, db: sqlite3.Connection = Depends(get_db)):
        if request.state.user:
            return redirect("/dashboard")
        form = await request.form()
        username = str(form.get("username", "")).strip().lower()
        password = str(form.get("password", ""))
        row = db.execute(
            "SELECT id, password_hash FROM users WHERE username = ?", (username,)
        ).fetchone()
        if row is None or not verify_password(password, row["password_hash"]):
            return render(
                request,
                "login.html",
                status_code=401,
                error="Invalid username or password.",
                values={"username": username},
            )
        return authenticated_redirect(request, db, row["id"])

    @app.post("/logout")
    async def logout(request: Request, db: sqlite3.Connection = Depends(get_db)):
        require_user(request)
        form = await request.form()
        validate_csrf(request, form)
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))
        response = redirect("/login")
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    @app.get("/dashboard")
    def dashboard(request: Request, db: sqlite3.Connection = Depends(get_db)):
        user = require_user(request)
        today = date.today()
        child, children = child_context(request, db, user)
        habits = get_habits(db, active_only=True)
        completions = {}
        goals = []
        activity = activity_summary(db, -1, today)
        recent = []
        if child is not None:
            rows = db.execute(
                "SELECT id, habit_id, completion_date FROM completions WHERE user_id = ? AND completion_date = ?",
                (child["id"], today.isoformat()),
            ).fetchall()
            completions = {row["habit_id"]: dict(row) for row in rows}
            goals = [
                goal_progress(db, goal, child["id"], today)
                for goal in get_goals(db, active_only=True)
            ]
            activity = activity_summary(db, child["id"], today)
            recent = recent_completions(db, child["id"])
        return render(
            request,
            "dashboard.html",
            child=child,
            children=children,
            habits=habits,
            completions=completions,
            goals=goals,
            activity=activity,
            recent=recent,
            today_label=today.strftime("%A, %d %B %Y"),
        )

    @app.get("/habits")
    def habits_get(request: Request, db: sqlite3.Connection = Depends(get_db)):
        require_parent(request)
        return render(
            request,
            "habits.html",
            habits=get_habits(db),
            values={},
        )

    @app.post("/habits")
    async def habits_post(request: Request, db: sqlite3.Connection = Depends(get_db)):
        require_parent(request)
        form = await request.form()
        validate_csrf(request, form)
        name = str(form.get("name", "")).strip()
        description = str(form.get("description", "")).strip()
        values = {"name": name, "description": description}
        if not name:
            return render(
                request,
                "habits.html",
                status_code=400,
                error="Habit name is required.",
                habits=get_habits(db),
                values=values,
            )
        db.execute(
            "INSERT INTO habits (name, description) VALUES (?, ?)", (name, description)
        )
        return redirect("/habits")

    @app.post("/habits/{habit_id}/toggle")
    async def habit_toggle(
        habit_id: int, request: Request, db: sqlite3.Connection = Depends(get_db)
    ):
        require_parent(request)
        form = await request.form()
        validate_csrf(request, form)
        habit = db.execute("SELECT id FROM habits WHERE id = ?", (habit_id,)).fetchone()
        if habit is None:
            raise HTTPException(status_code=404, detail="Habit not found")
        db.execute("UPDATE habits SET active = 1 - active WHERE id = ?", (habit_id,))
        return redirect("/habits")

    @app.get("/goals")
    def goals_get(request: Request, db: sqlite3.Connection = Depends(get_db)):
        require_parent(request)
        return render(
            request,
            "goals.html",
            goals=get_goals(db),
            habits=get_habits(db, active_only=True),
            values={"period": "week", "start_date": date.today().isoformat()},
        )

    @app.post("/goals")
    async def goals_post(request: Request, db: sqlite3.Connection = Depends(get_db)):
        require_parent(request)
        form = await request.form()
        validate_csrf(request, form)
        values = goal_values(form)
        try:
            cleaned = clean_goal(values)
            habit = db.execute(
                "SELECT id FROM habits WHERE id = ? AND active = 1",
                (cleaned["habit_id"],),
            ).fetchone()
            if habit is None:
                raise ValueError("Choose an active habit for this goal.")
        except ValueError as exc:
            return render(
                request,
                "goals.html",
                status_code=400,
                error=str(exc),
                goals=get_goals(db),
                habits=get_habits(db, active_only=True),
                values=values,
            )
        db.execute(
            """
            INSERT INTO goals (habit_id, title, target_count, period, start_date)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                cleaned["habit_id"],
                cleaned["title"],
                cleaned["target_count"],
                cleaned["period"],
                cleaned["start_date"],
            ),
        )
        return redirect("/goals")

    @app.get("/goals/{goal_id}/edit")
    def goal_edit_get(
        goal_id: int, request: Request, db: sqlite3.Connection = Depends(get_db)
    ):
        require_parent(request)
        goal = get_goal(db, goal_id)
        values = {key: str(goal[key]) for key in GOAL_FIELDS}
        return render(
            request,
            "goal_form.html",
            goal=goal,
            habits=get_habits(db),
            values=values,
        )

    @app.post("/goals/{goal_id}/edit")
    async def goal_edit_post(
        goal_id: int, request: Request, db: sqlite3.Connection = Depends(get_db)
    ):
        require_parent(request)
        get_goal(db, goal_id)
        form = await request.form()
        validate_csrf(request, form)
        values = goal_values(form)
        try:
            cleaned = clean_goal(values)
            habit = db.execute(
                "SELECT id FROM habits WHERE id = ?", (cleaned["habit_id"],)
            ).fetchone()
            if habit is None:
                raise ValueError("Choose a valid habit for this goal.")
        except ValueError as exc:
            return render(
                request,
                "goal_form.html",
                status_code=400,
                error=str(exc),
                goal=get_goal(db, goal_id),
                habits=get_habits(db),
                values=values,
            )
        db.execute(
            """
            UPDATE goals
            SET habit_id = ?, title = ?, target_count = ?, period = ?, start_date = ?, active = ?
            WHERE id = ?
            """,
            (
                cleaned["habit_id"],
                cleaned["title"],
                cleaned["target_count"],
                cleaned["period"],
                cleaned["start_date"],
                1 if form.get("active") else 0,
                goal_id,
            ),
        )
        return redirect("/goals")

    @app.get("/users")
    def users_get(request: Request, db: sqlite3.Connection = Depends(get_db)):
        require_parent(request)
        rows = db.execute(
            "SELECT id, username, display_name, role, created_at FROM users ORDER BY role, display_name"
        ).fetchall()
        return render(
            request,
            "users.html",
            users=[dict(row) for row in rows],
            values={"role": "child"},
        )

    @app.post("/users")
    async def users_post(request: Request, db: sqlite3.Connection = Depends(get_db)):
        require_parent(request)
        form = await request.form()
        validate_csrf(request, form)
        values = account_values(form)
        password = str(form.get("password", ""))
        rows = db.execute(
            "SELECT id, username, display_name, role, created_at FROM users ORDER BY role, display_name"
        ).fetchall()
        try:
            clean_account(values, password)
            db.execute(
                "INSERT INTO users (username, display_name, role, password_hash) VALUES (?, ?, ?, ?)",
                (
                    values["username"],
                    values["display_name"],
                    values["role"],
                    hash_password(password),
                ),
            )
        except ValueError as exc:
            return render(
                request,
                "users.html",
                status_code=400,
                error=str(exc),
                users=[dict(row) for row in rows],
                values=values,
            )
        except sqlite3.IntegrityError:
            return render(
                request,
                "users.html",
                status_code=400,
                error="That username is already in use.",
                users=[dict(row) for row in rows],
                values=values,
            )
        return redirect("/users")

    @app.get("/activity")
    def activity_get(request: Request, db: sqlite3.Connection = Depends(get_db)):
        user = require_user(request)
        today = date.today()
        child, children = child_context(request, db, user)
        if child is None:
            summary = activity_summary(db, -1, today)
            recent = []
        else:
            summary = activity_summary(db, child["id"], today)
            recent = recent_completions(db, child["id"])
        return render(
            request,
            "activity.html",
            child=child,
            children=children,
            activity=summary,
            recent=recent,
        )

    @app.post("/habits/{habit_id}/complete")
    async def habit_complete(
        habit_id: int, request: Request, db: sqlite3.Connection = Depends(get_db)
    ):
        user = require_child(request)
        form = await request.form()
        validate_csrf(request, form)
        habit = db.execute(
            "SELECT id FROM habits WHERE id = ? AND active = 1", (habit_id,)
        ).fetchone()
        if habit is None:
            raise HTTPException(status_code=404, detail="Habit not found")
        raw_date = str(form.get("completion_date") or date.today().isoformat())
        try:
            completion_date = parse_date(raw_date)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid completion date") from exc
        if completion_date > date.today():
            raise HTTPException(status_code=400, detail="Cannot complete a future date")
        db.execute(
            "INSERT OR IGNORE INTO completions (habit_id, user_id, completion_date) VALUES (?, ?, ?)",
            (habit_id, user["id"], completion_date.isoformat()),
        )
        return redirect("/dashboard")

    @app.post("/completions/{completion_id}/delete")
    async def completion_delete(
        completion_id: int,
        request: Request,
        db: sqlite3.Connection = Depends(get_db),
    ):
        user = require_child(request)
        form = await request.form()
        validate_csrf(request, form)
        completion = db.execute(
            "SELECT id FROM completions WHERE id = ? AND user_id = ?",
            (completion_id, user["id"]),
        ).fetchone()
        if completion is None:
            raise HTTPException(status_code=404, detail="Completion not found")
        db.execute("DELETE FROM completions WHERE id = ?", (completion_id,))
        return redirect("/dashboard")

    return app


app = create_app()
