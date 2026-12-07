"""Shared SQLAlchemy type decorators for Tridea models."""

import json
from sqlalchemy import TypeDecorator, Text


class JsonValue(TypeDecorator):
    """JSON-compatible value stored as SQLite TEXT."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return json.dumps(value) if value is not None else None

    def process_result_value(self, value, dialect):
        return json.loads(value) if value is not None else None


class JsonList(JsonValue):
    """JSON list stored as SQLite TEXT column."""
