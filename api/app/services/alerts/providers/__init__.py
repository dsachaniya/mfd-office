"""Alert providers, one module per subject. The engine imports every module here.

A module defines `RULES` (a list of engine.Rule) and `check(ctx)`, a generator of engine.Found for
one firm, or `PLATFORM_RULES` and `check_platform(ctx)` for the platform owner. `check` reads only:
the engine writes the rows. Ask `ctx.on(kind)` before the work for a kind and read thresholds with
`ctx.param(kind, name)`.
"""
