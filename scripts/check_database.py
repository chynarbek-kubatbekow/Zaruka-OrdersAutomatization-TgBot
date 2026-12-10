"""Read-only production DB connectivity check; never prints the connection URL."""
import json
import os
from sqlalchemy import create_engine, text


def main():
    engine = None
    try:
        url = os.environ["DATABASE_URL"].replace("postgresql://", "postgresql+psycopg://", 1).replace("postgres://", "postgresql+psycopg://", 1)
        engine = create_engine(url, connect_args={"connect_timeout": 10}, pool_pre_ping=True)
        with engine.connect() as connection:
            tables = connection.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")).scalars().all()
        print(json.dumps({"connected": True, "tables": tables}))
    except Exception as error:
        print(json.dumps({"connected": False, "error_type": type(error).__name__}))
        raise SystemExit(1) from None
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    main()
