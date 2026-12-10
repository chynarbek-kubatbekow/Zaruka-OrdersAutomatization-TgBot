from alembic import context
from orders_sender.db import engine
from orders_sender.models import Base
import leads.models  # Register the search queue in Alembic metadata.

def run(connection):
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


provided = context.config.attributes.get("connection")
if provided is not None:
    run(provided)
else:
    with engine().connect() as connection:
        run(connection)
