from functools import lru_cache
from sqlalchemy import create_engine
from orders_sender.config import settings


@lru_cache
def engine():
    return create_engine(settings().database_url, pool_pre_ping=True,
                         pool_size=2, max_overflow=0, pool_timeout=5,
                         connect_args={"connect_timeout": 5,
                                       "options": "-c statement_timeout=10000 -c lock_timeout=5000"})
