import pytest

from ledgerdex.authz import CAPABILITIES, Capability, NotAuthorized, Principal, authorize

ALLOWED = {
    ("agent", "read"),
    ("agent", "propose"),
    ("approver", "read"),
    ("approver", "approve"),
    ("approver", "reject"),
}


@pytest.mark.parametrize("principal", Principal)
@pytest.mark.parametrize("capability", Capability)
def test_only_the_listed_pairs_are_allowed(principal, capability):
    if (principal, capability) in ALLOWED:
        authorize(principal, capability)
    else:
        with pytest.raises(NotAuthorized, match=f"{principal} may not {capability}"):
            authorize(principal, capability)


@pytest.mark.parametrize(
    ("principal", "capability"),
    [("seed", "read"), ("", "read"), (None, "read"), ("agent", "write"), ("approver", "")],
)
def test_unknown_names_are_refused(principal, capability):
    with pytest.raises(NotAuthorized):
        authorize(principal, capability)


def test_the_map_cannot_be_changed_at_runtime():
    with pytest.raises(TypeError):
        CAPABILITIES[Principal.AGENT] = frozenset(Capability)
    with pytest.raises(AttributeError):
        CAPABILITIES[Principal.AGENT].add(Capability.APPROVE)
