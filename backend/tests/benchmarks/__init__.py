"""Offline benchmarks for the disposable PostgreSQL/Redis test stack."""

from uuid import UUID

# Stable development identities shared with the local Playwright harness.
BROWSER_ORG = UUID("00000000-0000-4000-a000-000000000001")
BROWSER_PROJECT = UUID("00000000-0000-4000-a000-000000000002")
