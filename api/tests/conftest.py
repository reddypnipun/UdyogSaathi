"""API test isolation. OWNER: Tarang.

Tests never use a developer's configured database: DATABASE_URL is set to empty before api.main runs load_dotenv()
(which never overrides a variable that already exists), so the real get_store() is the seeded InMemoryStore unless a
test sets DATABASE_URL itself (to a temporary SQLite file). No test creates a database file in the repository.
"""
import os

os.environ["DATABASE_URL"] = ""
