"""Neo4j schema migration runner."""

from __future__ import annotations

from pathlib import Path

from neo4j import Driver

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def apply_neo4j_schema(driver: Driver) -> None:
    """Apply V1 constraints, full-text index, and vector index idempotently, then await online indexes."""
    cypher_files = sorted(MIGRATIONS_DIR.glob("*.cypher"))
    with driver.session() as session:
        for cypher_file in cypher_files:
            raw_lines = [
                line
                for line in cypher_file.read_text(encoding="utf-8").splitlines()
                if not line.strip().startswith("//")
            ]
            statements = [stmt.strip() for stmt in "\n".join(raw_lines).split(";") if stmt.strip()]
            for stmt in statements:
                session.run(stmt).consume()
        session.run("CALL db.awaitIndexes(60)").consume()
