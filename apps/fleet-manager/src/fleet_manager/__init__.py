"""Non-mutating fleet planning; no provider, server or credential side effects."""

__version__ = "0.7.16-dev2"

from .planning import PlanError, plan, verify_plan

__all__ = ["PlanError", "plan", "verify_plan"]
