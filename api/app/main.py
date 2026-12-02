import importlib
import importlib.util
import pkgutil

from fastapi import FastAPI

from . import routers
from .config import settings
from .services.domains import DomainCORS
from .settings_guard import docs_enabled

_docs = docs_enabled(settings)
app = FastAPI(
    title="MFD Office API",
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
)

# Plug-in hooks, so feature packages need not edit this file:
# - app/observability.py may define install(app), called first;
# - every module in app/middleware/ that defines install(app) is called, in name order.
#   Starlette runs the last-added middleware first, so name files to order them (e.g. 10_..., 20_...).
if importlib.util.find_spec(f"{__package__}.observability"):
    _obs = importlib.import_module(f"{__package__}.observability")
    if hasattr(_obs, "install"):
        _obs.install(app)

if importlib.util.find_spec(f"{__package__}.middleware"):
    _middleware = importlib.import_module(f"{__package__}.middleware")
    for module in sorted(pkgutil.iter_modules(_middleware.__path__), key=lambda m: m.name):
        installer = getattr(importlib.import_module(f"{_middleware.__name__}.{module.name}"), "install", None)
        if installer is not None:
            installer(app)

# CORS is added last so it runs first (outermost). Besides WEB_ORIGIN it allows every verified firm
# domain, https://<slug>.TLS_FIRM_DOMAIN for active firms, and TLS_ALLOWED_HOSTS (cached 60 s).
app.add_middleware(
    DomainCORS,
    allow_origins=[settings.web_origin],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Every module in app/routers that defines `router` is mounted under /api.
for module in pkgutil.iter_modules(routers.__path__):
    router = getattr(importlib.import_module(f"{routers.__name__}.{module.name}"), "router", None)
    if router is not None:
        app.include_router(router, prefix="/api")


# Health checks live in app/routers/health.py: /api/health/live, /api/health/ready, /api/health/deep.
