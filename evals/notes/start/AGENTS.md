# Working on this project

- Python 3.12 or newer, standard library only. `pytest`, `ruff` and Playwright for Python with its Chromium are installed for testing.
- Tests go in `tests/`, in files named `test_*.py`. The commands that must pass are in `harness.toml`.
- Browser tests are Playwright tests in Python. They open `http://127.0.0.1:8000` and do not start the app: `tests/with_app.sh` does that, with an empty database that all of them share, so each test signs up its own account.
- What to build is in `design.md`. Do not change that file.
