"""Registry of modules that declare database tables on `app.core.database.Base`.

Alembic and the test suite import these so `Base.metadata` knows every table.
Add a module's `infrastructure.tables` here when it gains its first table.
"""

import importlib

TABLE_MODULES: tuple[str, ...] = (
    "app.modules.accounts.infrastructure.tables",
    "app.modules.procurement.infrastructure.tables",
    "app.modules.activity.infrastructure.tables",
    "app.modules.documents.infrastructure.tables",
    "app.modules.hea.infrastructure.tables",
    "app.modules.drive.infrastructure.tables",
    "app.modules.price_deviation.infrastructure.tables",
    "app.modules.bank_data_oe.infrastructure.tables",
    "app.modules.extraction.infrastructure.tables",
)


def import_table_modules() -> None:
    for name in TABLE_MODULES:
        importlib.import_module(name)
