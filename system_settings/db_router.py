"""
Thread-local database router used exclusively when running Django migrations
on a temporary target restore connection alias so RunPython data migrations
do not touch the active 'default' database.
"""

from contextlib import contextmanager
import threading


_state = threading.local()


def get_active_target_db_alias() -> str | None:
    return getattr(_state, "target_db_alias", None)


@contextmanager
def target_db_migration_context(alias: str):
    previous = getattr(_state, "target_db_alias", None)
    _state.target_db_alias = alias
    try:
        yield
    finally:
        _state.target_db_alias = previous


class TargetMigrationRouter:
    """
    Routes un-aliased ORM reads/writes to the active target migration alias
    only during temporary target DB schema initialization.
    """

    def db_for_read(self, model, **hints):
        return get_active_target_db_alias()

    def db_for_write(self, model, **hints):
        return get_active_target_db_alias()

    def allow_relation(self, obj1, obj2, **hints):
        if get_active_target_db_alias():
            return True
        return None

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        return None
