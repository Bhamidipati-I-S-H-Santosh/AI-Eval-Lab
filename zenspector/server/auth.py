"""Inbound authentication and role-based access control for the API/dashboard.

server config:
  auth:
    mode: oidc                    # oidc | api_key | none (none: development only, binds localhost)
    oidc:
      issuer: https://login.microsoftonline.com/<tenant>/v2.0    # or Okta / Google / Keycloak / Auth0
      audience: api://zenspector                                    # expected 'aud' of API bearer tokens
      client_id: ${OIDC_CLIENT_ID}                               # dashboard login (authorization code + PKCE)
      client_secret: ${secret:oidc-client-secret}                # optional for public clients
      roles_claim: roles                                         # or groups
      groups_claim: groups                                       # IdP groups, for project membership
      role_map: {EvalAdmins: admin, EvalRunners: runner}         # IdP role/group -> Zenspector role
      default_role: viewer                                       # signed-in users without a mapped role
      user_roles: {"${ZENSPECTOR_ADMIN_EMAIL}": admin}              # named users, for IdPs that send no roles (Google)
    api_keys:                                                    # for CI jobs and OTLP exporters
      "${secret:zenspector-ci-key}": {name: ci, roles: [runner], expires: 2027-06-30}
      "sha256:9f86d0...":         {name: otel-collector, roles: [ingest], expires: 2027-03-31}
    key_policy:                  # applies to the keys above and to project API keys
      require_expiry: true       # refuse keys without an expiry date
      max_days: 365              # refuse keys valid for longer than this
      warn_days: 14              # warn (logs, /readyz, X-API-Key-Expires header) before expiry

A key can be given in clear (from a secret reference) or as "sha256:<hex>" of
the key, so the plaintext never has to be stored anywhere Zenspector reads.
Rotation: add the new key alongside the old one (both valid), switch the
client to the new key, then remove the old entry. `zenspector keygen --api-key`
prints a new random key and its sha256 form; `zenspector keys list` shows every
configured key's name, roles and expiry (never the key).

Roles: viewer (read), runner (read + start runs + datasets), ingest (send
traces only), admin (everything, incl. deleting runs and reading the audit log).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets as pysecrets
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from urllib.parse import urlencode

from ..errors import AccessDeniedError, ConfigError

PERMISSIONS = {
    "viewer": {"read"},
    "ingest": {"ingest"},
    "runner": {"read", "run", "datasets", "ingest"},
    "admin": {"read", "run", "datasets", "ingest", "delete", "audit", "admin"},
}


@dataclass
class Principal:
    name: str
    roles: set[str] = field(default_factory=set)
    via: str = "anonymous"
    groups: set[str] = field(default_factory=set)     # IdP groups (project membership by group)
    scope: dict | None = None                          # project API key: {project: role}
    expires_at: float | None = None                    # API keys: epoch seconds, None = no expiry

    def can(self, perm: str) -> bool:
        return any(perm in PERMISSIONS.get(r, set()) for r in self.roles)

    def require(self, perm: str) -> None:
        if not self.can(perm):
            raise AccessDeniedError(f"'{self.name}' (roles: {sorted(self.roles) or 'none'}) lacks '{perm}'")


class OidcVerifier:
    """Validates OIDC/OAuth2 JWT access or ID tokens: signature (JWKS), issuer,
    audience, expiry. Works with any standards-compliant IdP."""

    def __init__(self, issuer: str, audience: str | list[str] | None = None, client_id: str | None = None,
                 client_secret: str | None = None, roles_claim: str = "roles", role_map: dict | None = None,
                 groups_claim: str = "groups",
                 default_role: str | None = None, jwks: dict | None = None, discovery: dict | None = None,
                 name_claims: tuple = ("preferred_username", "email", "upn", "sub"), leeway: int = 60,
                 user_roles: dict | None = None, **_):
        import jwt  # PyJWT
        self._jwt = jwt
        self.issuer = issuer.rstrip("/")
        self.audience = audience or client_id
        self.client_id, self.client_secret = client_id, client_secret
        self.roles_claim, self.role_map, self.default_role = roles_claim, role_map or {}, default_role
        self.groups_claim = groups_claim
        self.name_claims, self.leeway = name_claims, leeway
        # user -> role(s), for IdPs that send no role claim (Google); keys may be "${VAR}" references
        from ..secrets import resolve_value
        self.user_roles: dict[str, set] = {}
        for user, r in (user_roles or {}).items():
            user = resolve_value(str(user or "")).strip().lower()
            if user:
                self.user_roles[user] = {r} if isinstance(r, str) else set(r or [])
        self._discovery = discovery
        self._jwks = jwks
        self._jwks_at = time.time() if jwks else 0.0

    @property
    def discovery(self) -> dict:
        if self._discovery is None:
            import requests
            r = requests.get(f"{self.issuer}/.well-known/openid-configuration", timeout=10)
            r.raise_for_status()
            self._discovery = r.json()
        return self._discovery

    def _keys(self, refresh: bool = False) -> dict:
        if self._jwks is None or (refresh and time.time() - self._jwks_at > 60):
            import requests
            r = requests.get(self.discovery["jwks_uri"], timeout=10)
            r.raise_for_status()
            self._jwks, self._jwks_at = r.json(), time.time()
        return self._jwks

    def _key_for(self, token: str):
        kid = self._jwt.get_unverified_header(token).get("kid")
        for refresh in (False, True):            # one refresh on unknown kid (key rotation)
            for k in self._keys(refresh).get("keys", []):
                if kid is None or k.get("kid") == kid:
                    return self._jwt.PyJWK(k).key
        raise AccessDeniedError("token signed with an unknown key", status=401)

    def verify(self, token: str, audience=None) -> dict:
        try:
            return self._jwt.decode(token, self._key_for(token), algorithms=["RS256", "RS384", "RS512", "ES256", "ES384", "PS256"],
                                    audience=audience or self.audience, issuer=self.issuer, leeway=self.leeway,
                                    options={"require": ["exp", "iss"]})
        except AccessDeniedError:
            raise
        except Exception as e:
            raise AccessDeniedError(f"invalid token: {type(e).__name__}: {e}", status=401) from e

    def principal(self, claims: dict, via: str) -> Principal:
        raw = claims.get(self.roles_claim) or []
        raw = [raw] if isinstance(raw, str) else list(raw)
        roles = {self.role_map.get(r, r) for r in raw} & set(PERMISSIONS)
        name = next((str(claims[c]) for c in self.name_claims if claims.get(c)), "unknown")
        if self.user_roles and claims.get("email_verified") is not False:   # never trust an unverified email
            ids = {str(claims[c]).lower() for c in ("email", "preferred_username", "upn", "sub") if claims.get(c)}
            for u in ids & set(self.user_roles):
                roles |= self.user_roles[u] & set(PERMISSIONS)
        if not roles and self.default_role:
            roles = {self.default_role}
        g = claims.get(self.groups_claim) or []
        groups = {str(x) for x in ([g] if isinstance(g, str) else g)}
        return Principal(name=name, roles=roles, via=via, groups=groups)

    # ----- browser login: authorization code + PKCE -----
    def login_url(self, redirect_uri: str, session: dict) -> str:
        verifier = pysecrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        state, nonce = pysecrets.token_urlsafe(24), pysecrets.token_urlsafe(24)
        session.update({"pkce": verifier, "state": state, "nonce": nonce})
        q = {"response_type": "code", "client_id": self.client_id, "redirect_uri": redirect_uri,
             "scope": "openid profile email", "state": state, "nonce": nonce,
             "code_challenge": challenge, "code_challenge_method": "S256"}
        return f"{self.discovery['authorization_endpoint']}?{urlencode(q)}"

    def complete_login(self, code: str, state: str, redirect_uri: str, session: dict, http=None) -> Principal:
        if not state or not hmac.compare_digest(state, session.pop("state", "") or ""):
            raise AccessDeniedError("login state mismatch (possible CSRF); start the login again")
        import requests
        http = http or requests
        data = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                "client_id": self.client_id, "code_verifier": session.pop("pkce", "")}
        if self.client_secret:
            data["client_secret"] = self.client_secret
        r = http.post(self.discovery["token_endpoint"], data=data, timeout=15)
        if r.status_code != 200:
            raise AccessDeniedError(f"token exchange failed: HTTP {r.status_code}")
        id_token = r.json().get("id_token")
        if not id_token:
            raise AccessDeniedError("IdP returned no id_token")
        claims = self.verify(id_token, audience=self.client_id)
        if claims.get("nonce") != session.pop("nonce", None):
            raise AccessDeniedError("login nonce mismatch")
        return self.principal(claims, via="oidc-session")


_SHA = re.compile(r"^sha256:([0-9a-fA-F]{64})$")
log = logging.getLogger("zenspector.auth")


def parse_expiry(v) -> float | None:
    """'2027-06-30', a date, an ISO date-time or epoch seconds -> epoch seconds (dates: end of day UTC)."""
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, datetime):
        return (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).timestamp()
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day, 23, 59, 59, tzinfo=timezone.utc).timestamp()
    s = str(v).strip()
    try:
        if len(s) == 10:
            d = date.fromisoformat(s)
            return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc).timestamp()
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError as e:
        raise ConfigError(f"invalid key expiry {v!r}: use YYYY-MM-DD or an ISO date-time") from e


def _day(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def new_api_key() -> tuple[str, str]:
    """(key, 'sha256:<hex>') for server.yaml."""
    k = "ek_" + pysecrets.token_urlsafe(32)
    return k, "sha256:" + hashlib.sha256(k.encode()).hexdigest()


@dataclass
class KeyPolicy:
    require_expiry: bool = False
    max_days: float | None = None
    warn_days: float = 14.0

    def check(self, name: str, expires_at: float | None, now: float | None = None) -> None:
        now = now or time.time()
        if expires_at is None:
            if self.require_expiry:
                raise ConfigError(f"API key '{name}' has no expiry, but key_policy.require_expiry is on "
                                  "(add expires: YYYY-MM-DD)")
            return
        if self.max_days and expires_at - now > float(self.max_days) * 86400 + 86400:
            raise ConfigError(f"API key '{name}' is valid for more than key_policy.max_days ({self.max_days}) days")


class Authenticator:
    key_lookup = None      # set by the server: project API keys stored in the database

    def __init__(self, cfg: dict | None):
        from ..secrets import resolve_config, resolve_value
        cfg = resolve_config(cfg or {"mode": "none"})
        self.mode = cfg.get("mode", "none")
        if self.mode not in ("none", "api_key", "oidc"):
            raise ConfigError("auth.mode must be oidc, api_key or none")
        self.oidc = OidcVerifier(**cfg["oidc"]) if self.mode == "oidc" else None
        if self.mode == "oidc" and not cfg.get("oidc", {}).get("issuer"):
            raise ConfigError("auth.oidc.issuer is required")
        kp = cfg.get("key_policy") or {}
        self.policy = KeyPolicy(bool(kp.get("require_expiry", False)), kp.get("max_days"),
                                float(kp.get("warn_days", 14)))
        self.api_keys = {}
        for key, v in (cfg.get("api_keys") or {}).items():
            key = resolve_value(str(key or ""))      # the key itself is usually "${VAR}" / "${secret:...}"
            m = _SHA.match(key)
            if not m and len(key) < 16:
                raise ConfigError("API keys must be at least 16 characters (use a secret reference or sha256:<hex>)")
            v = v or {}
            name = v.get("name", "api-key")
            exp = parse_expiry(v.get("expires"))
            if exp is not None and exp < time.time():
                log.warning("API key '%s' expired on %s and is rejected", name, _day(exp))
            else:
                self.policy.check(name, exp)
            h = m.group(1).lower() if m else hashlib.sha256(key.encode()).hexdigest()
            self.api_keys[h] = Principal(name, set(v.get("roles", ["viewer"])), "api_key", expires_at=exp)
        for k in self.expiring_soon():
            log.warning("API key '%s' expires on %s: rotate it", k["name"], k["expires"])

    def key_report(self) -> list[dict]:
        """Every configured key: name, roles, expiry, status. Never the key or its hash."""
        now = time.time()
        out = []
        for p in self.api_keys.values():
            if p.expires_at is None:
                st = "no expiry"
            elif p.expires_at < now:
                st = "expired"
            elif p.expires_at - now < self.policy.warn_days * 86400:
                st = "expiring soon"
            else:
                st = "valid"
            out.append({"name": p.name, "roles": sorted(p.roles), "expires": _day(p.expires_at), "status": st})
        return sorted(out, key=lambda r: r["name"])

    def expiring_soon(self) -> list[dict]:
        return [k for k in self.key_report() if k["status"] == "expiring soon"]

    def _static(self, key: str):
        p = self.api_keys.get(hashlib.sha256(key.encode()).hexdigest())
        if p and p.expires_at is not None and p.expires_at < time.time():
            raise AccessDeniedError(f"API key '{p.name}' expired on {_day(p.expires_at)}; rotate it", status=401)
        return p

    def authenticate(self, headers: dict, session: dict | None) -> Principal:
        authz = headers.get("authorization", "")
        key = headers.get("x-api-key") or (authz[7:] if authz.lower().startswith("bearer ") and self.mode != "oidc" else "")
        if key:
            p = self._static(key)
            if p:
                return p
            p = self.key_lookup(key) if self.key_lookup else None
            if p:
                return p
            raise AccessDeniedError("unknown API key", status=401)
        if self.mode == "none":
            return Principal("local-dev", {"admin"}, "none")
        if self.mode == "oidc" and authz.lower().startswith("bearer "):
            token = authz[7:]
            p = self._static(token)
            if p:
                return p
            p = self.key_lookup(token) if self.key_lookup else None
            if p:
                return p
            return self.oidc.principal(self.oidc.verify(token), via="oidc-bearer")
        if session and session.get("user") and session.get("exp", 0) > time.time():
            return Principal(session["user"], set(session.get("roles", [])), "oidc-session",
                             groups=set(session.get("groups", [])))
        raise AccessDeniedError("authentication required", status=401)
