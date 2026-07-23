"""
Root conftest.py.

Its mere presence at the repository root makes pytest add this directory to
sys.path when collecting tests, so `import database`, `import bot`, `import main`
etc. resolve regardless of how pytest is invoked (`pytest` vs `python -m pytest`).
Without it, bare `pytest` only puts the tests/ directory on the path and
collection fails with ModuleNotFoundError for the top-level app modules.
"""
