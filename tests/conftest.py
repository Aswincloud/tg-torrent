"""Give bot.py the environment it needs to be imported without real credentials."""
import os
import sys

os.environ.setdefault("API_ID", "1")
os.environ.setdefault("API_HASH", "test")
os.environ.setdefault("BOT_TOKEN", "1:test")
os.environ.setdefault("ALLOWED_USERS", "111, 222")
os.environ.setdefault("QB_URL", "http://qb.invalid")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
