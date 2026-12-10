from functools import lru_cache
from sqlalchemy import create_engine, event
from orders_sender.config import settings


@lru_cache
def engine():
    database = create_engine(settings().database_url, pool_pre_ping=True,
                         # Three lead workers plus one short control request.
                         pool_size=4, max_overflow=0, pool_timeout=5,
                         connect_args={"connect_timeout": 5})

    @event.listens_for(database, "begin")
    def transaction_limits(connection):
        # Transaction-local settings work with Neon/PgBouncer transaction pooling;
        # startup options are rejected by that pooler.
        connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
        connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")

    return database
