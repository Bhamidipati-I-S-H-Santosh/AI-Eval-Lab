"""Shared test setup: keep the audit log and judge caches out of the repo."""
import os
import tempfile

os.environ.setdefault("ZENSPECTOR_AUDIT_LOG", os.path.join(tempfile.mkdtemp(prefix="zenspector-audit-"), "audit.jsonl"))
