"""Shared integration test fixtures against live Docker Compose services."""

from __future__ import annotations

import pytest

from control_plane.artifacts.object_store import MinioArtifactStore
from control_plane.config import ControlPlaneSettings
from control_plane.memory.providers.schema import apply_neo4j_schema, create_neo4j_driver
from control_plane.persistence.postgres_state import PostgresStateStore


@pytest.fixture(scope="session")
def settings() -> ControlPlaneSettings:
    return ControlPlaneSettings()


@pytest.fixture(scope="session")
def pg_store(settings: ControlPlaneSettings) -> PostgresStateStore:
    store = PostgresStateStore(settings.postgres_dsn)
    store.apply_migrations()
    return store


@pytest.fixture(scope="session")
def neo4j_driver(settings: ControlPlaneSettings):
    driver = create_neo4j_driver(
        settings.neo4j_uri,
        settings.neo4j_user,
        settings.neo4j_password,
    )
    apply_neo4j_schema(driver, vector_dimensions=settings.embedding_dimensions)
    yield driver
    driver.close()


@pytest.fixture(scope="session")
def minio_store(settings: ControlPlaneSettings) -> MinioArtifactStore:
    store = MinioArtifactStore(
        endpoint=settings.minio_endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        bucket=settings.minio_bucket,
        secure=settings.minio_secure,
    )
    store.ensure_bucket()
    return store


@pytest.fixture()
def clean_neo4j(neo4j_driver):
    with neo4j_driver.session() as session:
        session.run("MATCH (n) DETACH DELETE n").consume()
    yield neo4j_driver


@pytest.fixture()
def clean_postgres(pg_store: PostgresStateStore):
    with pg_store.connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "TRUNCATE TABLE task_events, portable_checkpoints, task_leases, usage_telemetry, transactional_outbox, tasks CASCADE"
            )
        conn.commit()
    yield pg_store
