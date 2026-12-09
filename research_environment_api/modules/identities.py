"""How the API compares user identities.

Every check that asks "is this the same user?" goes through ``same_identity``:
workspace and bucket owner labels, workspace creation records, collaborator
records, workflow invokers, the share table, IAM bindings and the "remove
yourself" case.

Users are platform cloud identities, ``<username>@<organisation domain>``
(ORGANIZATION_DOMAIN); owner labels hold the username alone. The rule:

- a value is stripped and lower-cased;
- an address in the organisation's domain compares by its username (the part
  before "@");
- an address in any other domain compares as the whole address;
- a value without "@" (a label) is a username.

So a username label matches only an address in the organisation's domain;
two addresses match when they are the same address (case aside); and an
address in another domain never matches a username label, even with the same
part before "@".

A request says who is acting by giving an address, never a label: labels are
the stored side of the comparison (``acting_identity_key``). A request that
names its acting user as a bare username names nobody.
"""

from os import environ

DEFAULT_ORGANIZATION_DOMAIN = "healthdatanexus.ai"


def organization_domain() -> str:
    try:
        from research_environment_api.modules.app import app

        domain = app.config.organization_domain
    except Exception:
        domain = environ.get("ORGANIZATION_DOMAIN", DEFAULT_ORGANIZATION_DOMAIN)
    return str(domain or DEFAULT_ORGANIZATION_DOMAIN).strip().lower()


def identity_key(value) -> str:
    """The form a user identity is compared in ("" for none)."""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    local, at, domain = text.rpartition("@")
    if not at:
        return text
    if domain == organization_domain():
        return local
    return text


def acting_identity_key(value) -> str:
    """The comparison form of the user a request claims to act as ("" for
    none). As ``identity_key``, except that a value with no "@" names nobody:
    requests name their acting user by address, and a bare username would
    otherwise match the owner label it was taken from."""
    text = str(value or "").strip().lower()
    return identity_key(text) if "@" in text else ""


def same_identity(a, b) -> bool:
    """True when ``a`` and ``b`` name the same user."""
    key = identity_key(a)
    return bool(key) and key == identity_key(b)


def iam_member_identity(member: str) -> str:
    """The user named by an IAM member string ("user:<address>"), or ""."""
    kind, _, address = str(member or "").partition(":")
    return address if kind == "user" else ""
