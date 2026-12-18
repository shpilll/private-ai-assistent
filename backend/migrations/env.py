from alembic import context
from app.automation import models as automation_models
from app.learning import models as learning_models
from app.activity import models as activity_models  # Register the actual-time ledger.
from app.agent import models as agent_models  # Register owner command receipts.
from app.db import models  # Register knowledge tables in Base.metadata.
from app.memory import models as memory_models  # Register explicit memory.
from app.planning import models as planning_models  # Register daily plan revisions.
from app.scheduling import models as scheduling_models  # Register calendar tables.

from app.db.database import Base, database_url, make_engine


if context.is_offline_mode():
    context.configure(url=database_url(), target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = make_engine()
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=Base.metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()
