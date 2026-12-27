"""The order rules, as data. No database or HTTP here, so they are easy to test."""
from .errors import ApiError

# current status -> {next status: roles allowed to make that move}
TRANSITIONS: dict[str, dict[str, set[str]]] = {
    "PLACED": {
        "ACCEPTED": {"restaurant", "admin"},
        "CANCELLED": {"customer", "restaurant", "admin"},
    },
    "ACCEPTED": {
        "READY": {"restaurant", "admin"},
        "CANCELLED": {"customer", "restaurant", "admin"},
    },
    # Food is cooked: the customer can no longer cancel.
    "READY": {
        "PICKED_UP": {"rider", "admin"},
        "CANCELLED": {"restaurant", "admin"},
    },
    # The rider has the food: the only way out is delivery.
    "PICKED_UP": {"DELIVERED": {"rider", "admin"}},
    "DELIVERED": {},
    "CANCELLED": {},
}


def check_transition(current: str, new: str, role: str, *, paid: bool, has_rider: bool) -> None:
    """Raise ApiError unless this role may move an order from `current` to `new`."""
    allowed = TRANSITIONS[current]
    if new not in allowed:
        raise ApiError(
            409, "illegal_transition", f"An order cannot go from {current} to {new}.",
            {"from": current, "to": new, "allowed": sorted(allowed)},
        )
    if role not in allowed[new]:
        raise ApiError(403, "forbidden", f"A {role} cannot move an order from {current} to {new}.")
    if new == "ACCEPTED" and not paid:
        raise ApiError(409, "payment_required", "The order cannot be accepted before it is paid.")
    if new == "PICKED_UP" and not has_rider:
        raise ApiError(409, "no_rider", "No rider has been assigned to this order yet.")
