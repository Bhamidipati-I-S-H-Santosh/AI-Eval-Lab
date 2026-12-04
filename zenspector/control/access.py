"""Projects, team membership and project-level roles.

Every run, job, dataset, review, config and project API key belongs to one
project. A principal's role in a project comes from, highest first:

  * the platform role 'admin'            -> owner of every project
  * a project API key                    -> the key's role, in that project only
  * a membership of the user             -> by name (e.g. the OIDC username / email)
  * a membership of one of their groups  -> by IdP group (Entra ID, Okta, ...)
  * the platform roles viewer / runner   -> that role in the 'default' project only

Project roles (each includes the ones before it):

  viewer      read runs, reports, non-blind datasets, review results
  reviewer    + submit human reviews of judge scores
  runner      + start / resume / cancel runs, upload dev and validation dataset versions
  maintainer  + blind datasets (read cases, add versions, set split/protection),
                project API keys, delete runs
  owner       + manage members

Every change to projects, members and keys is written to the audit log.
"""
from __future__ import annotations

import hashlib
import secrets as pysecrets
import time
import uuid

from .. import audit
from ..errors import AccessDeniedError
from .db import Database, valid_slug

ROLES = ("viewer", "reviewer", "runner", "maintainer", "owner")
_PERMS = {
    "viewer": {"read"},
    "reviewer": {"read", "review"},
    "runner": {"read", "review", "run", "datasets"},
    "maintainer": {"read", "review", "run", "datasets", "blind", "keys", "delete", "connections"},
    "owner": {"read", "review", "run", "datasets", "blind", "keys", "delete", "members", "connections"},
}
GLOBAL_TO_PROJECT = {"viewer": "viewer", "runner": "runner", "admin": "owner"}
DEFAULT_PROJECT = "default"
KEY_PREFIX = "ek_"


def rank(role: str | None) -> int:
    return ROLES.index(role) if role in ROLES else -1


def project_perms(role: str | None) -> set[str]:
    return set(_PERMS.get(role or "", set()))


class Access:
    key_policy = None      # zenspector.server.auth.KeyPolicy, set by the server

    def __init__(self, db: Database, default_project: str = DEFAULT_PROJECT):
        self.db, self.default = db, default_project
        self.ensure_project(default_project, "Default", "Runs and datasets not assigned to another project",
                            actor="system")

    # ----- projects -----
    def ensure_project(self, pid: str, name: str, description: str = "", actor: str = "system") -> bool:
        if self.db.one("SELECT id FROM projects WHERE id = %s", (pid,)):
            return False
        try:
            self.db.execute("INSERT INTO projects (id, name, description, created_at, created_by) "
                            "VALUES (%s, %s, %s, %s, %s)", (pid, name, description, time.time(), actor))
        except Exception:        # another server created it at the same moment
            return False
        return True

    def create_project(self, pid: str, name: str, description: str, actor) -> dict:
        valid_slug(pid, "project")
        if not self.ensure_project(pid, name or pid, description or "", actor=actor.name):
            raise ValueError(f"project '{pid}' already exists")
        # the creator owns it unless they are a platform admin (who owns everything anyway)
        if "admin" not in actor.roles:
            self.add_member(pid, "user", actor.name, "owner", actor, _audit=False)
        audit.emit("project.created", project=pid, name=name)
        return self.get_project(pid)

    def get_project(self, pid: str) -> dict | None:
        return self.db.one("SELECT id, name, description, created_at, created_by, archived FROM projects "
                           "WHERE id = %s", (pid,))

    def archive_project(self, pid: str, archived: bool) -> None:
        if pid == self.default:
            raise ValueError("the default project cannot be archived")
        self.db.execute("UPDATE projects SET archived = %s WHERE id = %s", (1 if archived else 0, pid))
        audit.emit("project.archived" if archived else "project.restored", project=pid)

    def all_projects(self) -> list[dict]:
        return self.db.query("SELECT id, name, description, created_at, created_by, archived FROM projects "
                             "ORDER BY id")

    def projects_for(self, p) -> list[dict]:
        """Projects the principal can see, each with their role in it."""
        out = []
        for pr in self.all_projects():
            r = self.role_in(p, pr["id"])
            if r:
                out.append({**pr, "role": r, "permissions": sorted(project_perms(r))})
        return out

    # ----- roles -----
    def role_in(self, p, project: str) -> str | None:
        if "admin" in p.roles:
            return "owner"
        scope = getattr(p, "scope", None)
        if scope is not None:                       # a project API key: one project, fixed role
            return scope.get(project)
        best = None
        for m in self.db.query("SELECT kind, principal, role FROM members WHERE project = %s", (project,)):
            hit = (m["kind"] == "user" and m["principal"].lower() == (p.name or "").lower()) or \
                  (m["kind"] == "group" and m["principal"] in (getattr(p, "groups", None) or set()))
            if hit and rank(m["role"]) > rank(best):
                best = m["role"]
        if project == self.default:
            for g in p.roles:
                r = GLOBAL_TO_PROJECT.get(g)
                if rank(r) > rank(best):
                    best = r
        return best

    def can(self, p, project: str, perm: str) -> bool:
        pr = self.get_project(project)
        if not pr:
            return False
        if pr["archived"] and perm not in ("read",) and "admin" not in p.roles:
            return False
        return perm in project_perms(self.role_in(p, project))

    def require(self, p, project: str, perm: str) -> None:
        if not self.get_project(project):
            raise AccessDeniedError(f"project '{project}' not found or not accessible", status=404)
        if not self.can(p, project, perm):
            role = self.role_in(p, project)
            if role is None:          # don't reveal that the project exists
                raise AccessDeniedError(f"project '{project}' not found or not accessible", status=404)
            raise AccessDeniedError(f"'{p.name}' has role '{role}' in project '{project}', which lacks '{perm}'")

    def readable(self, p) -> set[str]:
        return {pr["id"] for pr in self.projects_for(p)}

    # ----- members -----
    def add_member(self, project: str, kind: str, principal: str, role: str, actor, _audit: bool = True) -> dict:
        if kind not in ("user", "group"):
            raise ValueError("member kind must be 'user' or 'group'")
        if role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        if not principal or len(principal) > 256:
            raise ValueError("member name required")
        if rank(role) > rank(self.role_in(actor, project)):
            raise AccessDeniedError("you cannot grant a role higher than your own")
        prev = self.db.one("SELECT role FROM members WHERE project = %s AND kind = %s AND principal = %s",
                           (project, kind, principal))
        self.db.execute("DELETE FROM members WHERE project = %s AND kind = %s AND principal = %s",
                        (project, kind, principal))
        self.db.execute("INSERT INTO members (project, kind, principal, role, added_by, added_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s)", (project, kind, principal, role, actor.name, time.time()))
        if _audit:
            audit.emit("project.member.set", project=project, member_kind=kind, member=principal, role=role,
                       previous_role=prev["role"] if prev else None)
        return {"project": project, "kind": kind, "principal": principal, "role": role}

    def remove_member(self, project: str, kind: str, principal: str, actor) -> int:
        row = self.db.one("SELECT role FROM members WHERE project = %s AND kind = %s AND principal = %s",
                          (project, kind, principal))
        if not row:
            return 0
        if rank(row["role"]) > rank(self.role_in(actor, project)):
            raise AccessDeniedError("you cannot remove a member with a higher role than your own")
        if row["role"] == "owner" and self._owner_count(project) <= 1 and project != self.default:
            raise ValueError("a project must keep at least one owner")
        n = self.db.execute("DELETE FROM members WHERE project = %s AND kind = %s AND principal = %s",
                            (project, kind, principal))
        audit.emit("project.member.removed", project=project, member_kind=kind, member=principal, role=row["role"])
        return n

    def _owner_count(self, project: str) -> int:
        r = self.db.one("SELECT COUNT(*) AS n FROM members WHERE project = %s AND role = 'owner'", (project,))
        return int(r["n"]) if r else 0

    def members(self, project: str) -> list[dict]:
        return self.db.query("SELECT kind, principal, role, added_by, added_at FROM members WHERE project = %s "
                             "ORDER BY kind, principal", (project,))

    # ----- project API keys -----
    def create_key(self, project: str, name: str, role: str, actor, expires_days: float | None = None) -> dict:
        if role not in ROLES or role == "owner":
            raise ValueError("a project key's role must be viewer, reviewer, runner or maintainer")
        if rank(role) > rank(self.role_in(actor, project)):
            raise AccessDeniedError("you cannot create a key with a higher role than your own")
        if not name or len(name) > 100:
            raise ValueError("key name required (max 100 characters)")
        pol = self.key_policy
        if expires_days is not None and (not isinstance(expires_days, (int, float)) or expires_days <= 0):
            raise ValueError("expires_days must be a positive number")
        if pol is not None:
            if pol.require_expiry and not expires_days:
                raise ValueError("key policy requires an expiry: set expires_days")
            if pol.max_days and expires_days and expires_days > float(pol.max_days):
                raise ValueError(f"key policy allows at most {pol.max_days} days")
        plain = KEY_PREFIX + pysecrets.token_urlsafe(32)
        kid = uuid.uuid4().hex[:12]
        now = time.time()
        exp = now + float(expires_days) * 86400 if expires_days else None
        self.db.execute("INSERT INTO api_keys (id, project, name, key_hash, role, created_by, created_at, expires_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        (kid, project, name, _hash(plain), role, actor.name, now, exp))
        audit.emit("project.key.created", project=project, key_id=kid, key_name=name, role=role,
                   expires_days=expires_days)
        return {"id": kid, "project": project, "name": name, "role": role, "key": plain, "expires_at": exp}

    def revoke_key(self, project: str, kid: str) -> bool:
        n = self.db.execute("UPDATE api_keys SET revoked_at = %s WHERE id = %s AND project = %s AND revoked_at IS NULL",
                            (time.time(), kid, project))
        if n:
            audit.emit("project.key.revoked", project=project, key_id=kid)
        return bool(n)

    def keys(self, project: str) -> list[dict]:
        return self.db.query("SELECT id, name, role, created_by, created_at, expires_at, revoked_at, last_used_at "
                             "FROM api_keys WHERE project = %s ORDER BY created_at DESC", (project,))

    def lookup_key(self, plain: str):
        """A Principal for a valid project key, or None."""
        from ..server.auth import Principal
        if not plain.startswith(KEY_PREFIX):
            return None
        r = self.db.one("SELECT id, project, name, role, expires_at, revoked_at, last_used_at FROM api_keys "
                        "WHERE key_hash = %s", (_hash(plain),))
        now = time.time()
        if not r or r["revoked_at"] or (r["expires_at"] and r["expires_at"] < now):
            return None
        if not r["last_used_at"] or now - r["last_used_at"] > 60:     # don't write on every request
            self.db.execute("UPDATE api_keys SET last_used_at = %s WHERE id = %s", (now, r["id"]))
        p = Principal(f"key:{r['project']}/{r['name']}", set(), "project_key")
        p.scope = {r["project"]: r["role"]}
        return p


def _hash(plain: str) -> str:
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()
