"""The settings layer: value-aware warnings (Phase 3 P1-2).

`SettingSpec.warning` is written once at import time and can only describe a
setting in general ("turning this off is risky"). Shell scope's risk lives in
the *current* value, not the field - `guarded` and `strict` are both a
boundary, `off` is none at all - so the field must warn only when the project
is actually configured with `off` right now, not unconditionally and not for
the safer choices.
"""

from __future__ import annotations

from pegasus import settings


def _group(body: dict, key: str) -> dict:
    for group in body["groups"]:
        for field in group["settings"]:
            if field["key"] == key:
                return field
    raise AssertionError(f"no setting {key!r} in {body}")


def test_shell_policy_off_warns(store):
    settings.update(store, "shell_policy", "off")
    field = _group(settings.describe(store), "shell_policy")
    assert "no shell-scope boundary" in field["warning"]


def test_shell_policy_guarded_does_not_warn(store):
    settings.update(store, "shell_policy", "guarded")
    field = _group(settings.describe(store), "shell_policy")
    assert field["warning"] == ""


def test_shell_policy_defaults_to_guarded_and_does_not_warn(store):
    # No value stored yet - the default (guarded) is what's "in force", and it
    # must not be flagged as if the project had chosen the unsafe option.
    field = _group(settings.describe(store), "shell_policy")
    assert field["value"] == "guarded"
    assert field["warning"] == ""


def test_unrelated_settings_keep_their_static_warning(store):
    field = _group(settings.describe(store), "require_scope_enforcement")
    assert "cannot be intercepted" in field["warning"]
