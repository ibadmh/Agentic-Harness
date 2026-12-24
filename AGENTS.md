# Working on agentic-harness

- Python 3.12+, standard library only at runtime. Keep it small enough to read in one sitting.
- Before you finish: `uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest -n auto`
- `engine.py` decides what happens next, `gate.py` decides what passes. Models never do either.
- Anything a container can write is untrusted. Never run git, or follow a symlink, in `work/` or `deps/` without the guards in `repo.py`.
- Fix a behaviour by first adding a test that shows it, using the fakes in `tests/conftest.py`.
- Keep prompts short. Add a rule only after a real failure, and say in the commit which one.
