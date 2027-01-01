# Family Habit Tracker

A private, multi-user habit tracker for a child and their parents. The child can check off habits and follow goal progress, while parents can manage habits and goals and review activity by day, week, and month.

## Features

- Secure parent and child accounts with hashed passwords and database-backed sessions
- Parent-managed habits, goals, and family accounts
- Child check-ins with undo and duplicate protection
- Automatic weekly and monthly goal progress
- Day, week, and month activity summaries
- Responsive web interface for phones and computers
- SQLite storage shared by every family member

## Run locally

Python 3.11 or newer is required.

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000`. The first visit creates the initial parent account. After logging in, use **People** to add the child and second parent, then add habits and goals.

The database is stored in `family_habit_tracker.db` by default. Set the `DATABASE_PATH` environment variable to use a different location.

## Tests

```bash
.venv/bin/pytest
```

## Deployment

Run the app on a private server or home network and use HTTPS when accessing it over a network. Keep the SQLite database and its backups private because they contain family account and activity data.
