"""Entity resolution mapping task files, symbols, and query terms to Neo4j topology URNs."""

from __future__ import annotations

import re
from typing import Any

from neo4j import Driver
from pydantic import BaseModel, ConfigDict, Field

from control_plane.retrieval.cypher_templates import CYPHER_TEMPLATES, QueryTemplateId


class ResolvedEntity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    urn: str
    label: str
    name: str
    file_path: str | None = None
    symbol_name: str | None = None
    properties: dict[str, Any] = Field(default_factory=dict)


class EntityResolver:
    def __init__(self, driver: Driver) -> None:
        self._driver = driver

    def resolve(
        self,
        *,
        org: str = "default-org",
        repository: str | None = None,
        file_paths: list[str] | None = None,
        symbols: list[str] | None = None,
        query_text: str = "",
        limit: int = 25,
    ) -> list[ResolvedEntity]:
        terms = [t for t in re.findall(r"[a-zA-Z0-9_]{3,}", query_text)[:10]]
        if not (file_paths or symbols or terms):
            return []
        with self._driver.session() as session:
            rows = session.run(
                CYPHER_TEMPLATES[QueryTemplateId.RESOLVE_TOPOLOGY_ENTITIES],
                org=org,
                repository=repository,
                file_paths=file_paths or [],
                symbols=symbols or [],
                terms=terms,
                limit=limit,
            ).data()
        resolved: list[ResolvedEntity] = []
        for row in rows:
            props = dict(row["props"])
            props.pop("embedding", None)
            labels = row["labels"]
            primary_label = labels[0] if labels else "Component"
            resolved.append(
                ResolvedEntity(
                    urn=row["id"],
                    label=primary_label,
                    name=props.get("name", row["id"]),
                    file_path=props.get("file_path"),
                    symbol_name=props.get("symbol_name"),
                    properties=props,
                )
            )
        return resolved
