"""Alerts: what the office should act on each morning (SIP bounces, stops and endings, missed
instalments, ELSS lock-ins, maturities, ARN renewals, minors turning 18, stale data, KYC and
nominees), and the platform owner's watchdog. See engine.py; providers live in providers/."""

from .engine import Found, Param, Rule, RunContext, run_firm, run_platform

__all__ = ["Found", "Param", "Rule", "RunContext", "run_firm", "run_platform"]
