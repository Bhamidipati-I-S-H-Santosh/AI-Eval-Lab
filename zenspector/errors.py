"""Errors Zenspector raises. Every one carries a message a user can act on."""
from __future__ import annotations


class ZenspectorError(Exception):
    """Base class for all Zenspector errors."""


class ConfigError(ZenspectorError):
    """The configuration is invalid (missing key, wrong type, unknown option)."""


class PluginNotFoundError(ConfigError):
    """No plugin is registered under that category and name."""


class PluginConfigError(ConfigError):
    """A plugin's configuration block is invalid."""


class PluginDependencyError(ZenspectorError):
    """A plugin needs an optional package that is not installed."""

    def __init__(self, plugin: str, missing: str, extra: str | None):
        hint = f"pip install 'zenspector[{extra}]'" if extra else f"pip install {missing}"
        super().__init__(f"plugin '{plugin}' needs the package '{missing}', which is not installed. "
                         f"Install it with: {hint}")
        self.plugin, self.missing, self.extra = plugin, missing, extra


class SecretNotFoundError(ZenspectorError):
    """A ${secret:...} reference could not be resolved."""


class BudgetExceededError(ZenspectorError):
    """The run hit its configured token or cost cap."""


class AccessDeniedError(ZenspectorError):
    """The caller is not allowed to perform this action (RBAC). status is the
    HTTP status the API answers with (403, or 404 to hide that a resource exists)."""

    def __init__(self, message: str = "", status: int | None = None):
        super().__init__(message)
        self.status = status


class ConflictError(ZenspectorError):
    """The request conflicts with the current state (e.g. dataset leakage)."""

    def __init__(self, message: str, detail: dict | None = None):
        super().__init__(message)
        self.detail = detail or {}
