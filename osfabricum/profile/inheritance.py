"""Resolve inherited profile settings used by the catalog and the build planner."""

from collections.abc import Iterable

from sqlalchemy.orm import Session

from osfabricum.db.models import Profile

_MAX_INHERIT_DEPTH = 32


def resolve_profile_chain(profile: Profile, session: Session) -> list[Profile]:
    """Return the selected profile first, followed by its ancestors."""
    chain = [profile]
    visited = {profile.id}
    current = profile
    for _ in range(_MAX_INHERIT_DEPTH):
        if current.inherits_id is None:
            break
        if current.inherits_id in visited:
            raise ValueError(f"profile inheritance cycle detected at id={current.inherits_id!r}")
        parent = session.get(Profile, current.inherits_id)
        if parent is None:
            break
        chain.append(parent)
        visited.add(parent.id)
        current = parent
    return chain


def locked_board_ids(chain: Iterable[Profile]) -> list[str | None]:
    """Return every board constraint, including any lock missing its board."""
    return [profile.board_id for profile in chain if (profile.inputs_json or {}).get("lock_board")]
