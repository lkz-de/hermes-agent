"""``routing_policy`` for ``/model``: a step of ``hermes_cli.model_switch.switch_model``."""

from __future__ import annotations

from typing import Any, Optional

from hermes_cli.routing_policy import RoutingPolicyError, check_route, current_routing_policy


def police_switch(st: Any) -> Optional[Any]:
    """The failure result when the route the switch ends on is denied, else None. An alias brings its own
    endpoint, and a refusal while its key was resolved only means "no key" to the credential step."""
    try:
        check_route(current_routing_policy(), provider=st.target_provider, model=st.new_model, base_url=st.base_url or "")
    except RoutingPolicyError as exc:
        return st.fail_on_target(str(exc))
    return None
