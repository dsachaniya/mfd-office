"""Job handlers, one module per feature. Every module here is imported by
`app.jobs.registry.load()`, so a new package only adds its own file."""

import importlib
import pkgutil

for _module in pkgutil.iter_modules(__path__):
    importlib.import_module(f"{__name__}.{_module.name}")
