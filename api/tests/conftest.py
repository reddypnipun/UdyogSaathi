"""API test isolation. OWNER: Tarang.

Tests never use a developer's configured database: DATABASE_URL is set to empty before api.main runs load_dotenv()
(which never overrides a variable that already exists), so the real get_store() is the seeded InMemoryStore unless a
test sets DATABASE_URL itself (to a temporary SQLite file). No test creates a database file in the repository.
"""
import os

os.environ["DATABASE_URL"] = ""
# T3.2: the business name in outbound messages is configuration; tests use the demo name unless they set their own.
os.environ["UNIT_NAME"] = "Shree Ganesh Fabricators"
# T4.1: every /simulate route needs SIMULATE_ENABLED=1 (and dry run); tests that check the gate set it themselves.
os.environ["SIMULATE_ENABLED"] = "1"
# Assisted batch 2: tests run in the default cloud outbound mode with no manual contacts, whatever a developer's .env
# says; manual-mode tests set their own.
os.environ["WHATSAPP_OUTBOUND_MODE"] = "cloud"
os.environ["MANUAL_WHATSAPP_CONTACTS"] = ""
# Tests never call Gemini: agent routes check USE_FAKE_LLM before writing (deps.require_agent), and tests script the
# LLM by patching deps.get_llm. Tests of the missing-key path unset it themselves.
os.environ["USE_FAKE_LLM"] = "1"
