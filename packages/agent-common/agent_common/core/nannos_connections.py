"""Installing the ``nannos`` upstream-credentials provider in an agent process.

The provider itself is :class:`ringier_a2a_sdk.tools.nannos_connections.NannosConnectionsProvider`
(shared with the voice agent). This module decides, from ``TOOL_GATEWAYS``, whether a
service needs it and installs it as the process default
(:func:`agent_common.core.tool_gateways.set_default_upstream_headers`).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable

from ringier_a2a_sdk.auth.need_credentials import HOLDER_NANNOS
from ringier_a2a_sdk.tools import GatewayRegistry, UpstreamHeaders, agent_tools_via_tool_gateway, parse_tool_gateways
from ringier_a2a_sdk.tools.gateway import GatewayConfigError
from ringier_a2a_sdk.tools.nannos_connections import NannosConnectionsProvider, UpstreamCredentialsError

from agent_common.core.tool_gateways import default_gateways, set_default_upstream_headers

logger = logging.getLogger(__name__)

__all__ = ["NannosConnectionsProvider", "UpstreamCredentialsError", "install_from_env", "uses_nannos_connections"]


def uses_nannos_connections() -> bool:
    """Whether ``TOOL_GATEWAYS`` gives any gateway or server the ``nannos`` holder.

    An unreadable ``TOOL_GATEWAYS`` answers False: discovery refuses the same list loudly.
    With ``AGENT_TOOLS_VIA_TOOL_GATEWAY`` on, False: the tool-gateway service holds the
    upstream logins and forwards them itself (ADR-0018 Amendment 11).
    """
    if agent_tools_via_tool_gateway():
        return False
    try:
        specs = parse_tool_gateways(os.getenv("TOOL_GATEWAYS"))
    except GatewayConfigError:
        return False
    return any(s.connections_holder == HOLDER_NANNOS or HOLDER_NANNOS in s.holder_overrides.values() for s in specs)


def install_from_env(
    *,
    console_backend_url: str | None = None,
    console_audience: str | None = None,
    gateways: GatewayRegistry | Callable[[], GatewayRegistry] | None = None,
) -> UpstreamHeaders | None:
    """Install the provider as the process default when ``TOOL_GATEWAYS`` gives any gateway
    or server the ``nannos`` holder; otherwise leave the default (no upstream headers).

    Returns the installed provider, or ``None``.
    """
    if not uses_nannos_connections():
        return None
    provider = NannosConnectionsProvider(
        console_backend_url=console_backend_url or os.getenv("CONSOLE_BACKEND_URL", ""),
        console_audience=console_audience or os.getenv("CONSOLE_BACKEND_CLIENT_ID", "agent-console"),
        gateways=gateways or default_gateways,
    )
    set_default_upstream_headers(provider)
    logger.info("Nannos-held connections: upstream credentials provider installed")
    return provider
