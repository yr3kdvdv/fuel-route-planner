"""Shared template for Fuel Route Planner services (B1).

A service built on it gets: env configuration, JSON logs with request_id,
problem+json errors, JWT verification with X-On-Behalf-Of allowlist,
/health and /ready, a lazily connecting DB pool and SQL migrations.
"""
