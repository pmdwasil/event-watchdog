import os

# Tests use a throwaway database so they never touch data/watchdog.db.
os.environ.setdefault("WATCHDOG_DATABASE_URL", "sqlite:///./data/test_watchdog.db")
