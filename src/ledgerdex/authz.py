"""Who may do what. Every privileged function calls `authorize` before anything else."""

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType


class Principal(StrEnum):
    AGENT = "agent"
    APPROVER = "approver"


class Capability(StrEnum):
    READ = "read"
    PROPOSE = "propose"
    APPROVE = "approve"
    REJECT = "reject"


# No principal can both propose and approve, so nobody can approve their own proposal.
CAPABILITIES: Mapping[Principal, frozenset[Capability]] = MappingProxyType(
    {
        Principal.AGENT: frozenset({Capability.READ, Capability.PROPOSE}),
        Principal.APPROVER: frozenset({Capability.READ, Capability.APPROVE, Capability.REJECT}),
    }
)


class NotAuthorized(Exception):
    pass


def authorize(principal: Principal, capability: Capability) -> None:
    """Raise unless the map grants it. Unknown principals and capabilities are refused."""
    if capability not in CAPABILITIES.get(principal, frozenset()):
        raise NotAuthorized(f"{principal} may not {capability}")
