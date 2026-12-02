"""Tables added by feature packages, one module per package.

Each module defines its models on the shared `Base` and refers to core tables
by name ("firms.id", "clients.id"). Import every module here so that Alembic
and the app see the tables. `app.models` imports this package at the end.
"""

import importlib
import pkgutil

for _module in pkgutil.iter_modules(__path__):
    importlib.import_module(f"{__name__}.{_module.name}")
