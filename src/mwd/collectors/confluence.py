"""Confluence: pages I contributed to, through the config-driven collector ([sources.confluence] calls)
over REST (access: api) or an MCP server (access: mcp). Class: Wiki."""

from __future__ import annotations

import re
from typing import Any

from ..sources.provider import Provider
from .mcp_source import make_collector


def browser_rules(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    from ..personal import host_path

    url = (cfg["sources"].get("confluence", {}).get("url") or "").rstrip("/")
    if not url:
        return []
    return [{"site": "confluence", "like": f"{url}/%", "strip_query": False,
             "pattern": re.escape(host_path(url))
             + r"/(display/[^?#]+|pages/viewpage\.action\?pageId=\d+|spaces/[^?#]+/pages/\d+)",
             "id": r"\1", "kind": "page_view", "label": "opened Confluence"}]


def _api_client(src: dict[str, Any], fetcher: dict[str, Any] | None) -> Any:
    from ..rest_api import ConfluenceAPI

    return ConfluenceAPI(src, fetcher)


PROVIDER = Provider(
    name="confluence", label="Confluence", collect=make_collector("confluence"), order=30,
    # page_activity: "contributor + lastmodified" is not proof of MY edit that day, so context
    kinds=["page_activity", "page_view"],
    service=True, service_example="https://wiki.example.com or https://example.atlassian.net/wiki",
    browser_rules=browser_rules, api_client=_api_client,
)
