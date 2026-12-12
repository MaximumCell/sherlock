"""Database schema: numbered SQL migrations and the runner that applies them."""
from sherlock_core.db.migrate import migrate

__all__ = ["migrate"]
