"""Neo4j driver factory and schema migration runner."""

from __future__ import annotations

import re
from pathlib import Path

import neo4j
from neo4j import Driver, GraphDatabase

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def create_neo4j_driver(uri: str, user: str, password: str) -> Driver:
    """Create a Neo4j driver with benign UNRECOGNIZED relationship/label warnings silenced."""
    return GraphDatabase.driver(
        uri,
        auth=(user, password),
        notifications_disabled_classifications=(
            neo4j.NotificationDisabledClassification.UNRECOGNIZED,
        ),
    )


def apply_neo4j_schema(driver: Driver, *, vector_dimensions: int = 64) -> None:
    """Apply V1 constraints, full-text index, and vector index idempotently, then await online indexes."""
    cypher_files = sorted(MIGRATIONS_DIR.glob("*.cypher"))
    dim_value = int(vector_dimensions)
    with driver.session() as session:
        for cypher_file in cypher_files:
            raw_text = cypher_file.read_text(encoding="utf-8")
            raw_text = re.sub(
                r"(`vector\.dimensions`:\s*)\d+",
                rf"\g<1>{dim_value}",
                raw_text,
            )
            raw_lines = [
                line
                for line in raw_text.splitlines()
                if not line.strip().startswith("//")
            ]
            statements = [stmt.strip() for stmt in "\n".join(raw_lines).split(";") if stmt.strip()]
            for stmt in statements:
                session.run(stmt).consume()
        session.run("CALL db.awaitIndexes(60)").consume()
