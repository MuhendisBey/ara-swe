"""Authoritative Neo4j-First MemoryProvider & Knowledge Graph adapter (ADR-011, ADR-012)."""

from __future__ import annotations

import hashlib
import math
import re
from datetime import UTC, datetime
from typing import Any, Protocol

from neo4j import Driver

from control_plane.domain.errors import ControlPlaneError, MemoryGovernanceError
from control_plane.domain.ontology import (
    ONTOLOGY_VERSION_V1,
    NodeLabel,
    validate_relationship_type,
)
from control_plane.domain.urns import (
    Classification,
    ConflictStatus,
    ScopeLevel,
    Shareability,
    build_urn,
    validate_urn,
)
from control_plane.memory.contracts import (
    AutomationLevel,
    EvidenceRef,
    MemoryCandidate,
    MemoryEntry,
    MemoryHit,
    MemoryProvenance,
    MemoryQuery,
    MemoryStatus,
    MemoryType,
    MemoryWriteResult,
    ProviderHealth,
    RepositoryValidity,
)

_ALLOWED_MEMORY_LABELS: dict[MemoryType, str] = {
    MemoryType.LESSON: NodeLabel.LESSON.value,
    MemoryType.RULE: NodeLabel.RULE.value,
    MemoryType.PROCEDURE: NodeLabel.PROCEDURE.value,
    MemoryType.INCIDENT: NodeLabel.INCIDENT.value,
    MemoryType.OBSERVATION: NodeLabel.OBSERVATION.value,
    MemoryType.FAILURE: NodeLabel.FAILURE.value,
}

_ALLOWED_TOPOLOGY_LABELS = frozenset(
    {
        NodeLabel.REPOSITORY.value,
        NodeLabel.COMMIT.value,
        NodeLabel.COMPONENT.value,
        NodeLabel.MODULE.value,
        NodeLabel.INTERFACE.value,
        NodeLabel.DEPENDENCY.value,
        NodeLabel.TEST.value,
        NodeLabel.PIPELINE.value,
    }
)


class EmbeddingProvider(Protocol):
    model_name: str
    model_version: str
    dimensions: int

    def embed(self, text: str) -> list[float]: ...


class LocalDeterministicEmbedder:
    """Deterministic 64-d signed token/trigram hashing embedder for local V1 vector search."""

    def __init__(self, dimensions: int = 64) -> None:
        self.dimensions = dimensions
        self.model_name = "deterministic-ngram"
        self.model_version = "1.0"

    def embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dimensions
        tokens = re.findall(r"[a-z0-9_]+", text.lower())
        if not tokens:
            vec[0] = 1.0
            return vec
        features: list[str] = []
        for tok in tokens:
            features.append(tok)
            if len(tok) >= 3:
                features.extend(tok[i : i + 3] for i in range(len(tok) - 2))
        for feat in features:
            digest = hashlib.sha256(feat.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:2], "big") % self.dimensions
            sign = 1.0 if (digest[2] & 1) == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [round(v / norm, 6) for v in vec]


class GeminiEmbeddingProvider:
    """Google GenAI Gemini Embedding 2 provider with Matryoshka output dimensionality."""

    def __init__(
        self,
        *,
        model_name: str = "gemini-embedding-2",
        dimensions: int = 768,
        client: Any | None = None,
    ) -> None:
        self.model_name = model_name
        self.model_version = "2.0"
        self.dimensions = dimensions
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            from google import genai

            self._client = genai.Client()
        return self._client

    def embed(self, text: str) -> list[float]:
        from google.genai import types

        client = self._get_client()
        result = client.models.embed_content(
            model=self.model_name,
            contents=text,
            config=types.EmbedContentConfig(output_dimensionality=self.dimensions),
        )
        return list(result.embeddings[0].values)


def build_embedding_provider(settings: Any) -> EmbeddingProvider:
    if getattr(settings, "embedding_mode", "deterministic") == "gemini":
        return GeminiEmbeddingProvider(
            model_name=getattr(settings, "embedding_model", "gemini-embedding-2"),
            dimensions=int(getattr(settings, "embedding_dimensions", 768)),
        )
    return LocalDeterministicEmbedder(
        dimensions=int(getattr(settings, "embedding_dimensions", 64))
    )


def _scope_authority_label(scope: ScopeLevel) -> str:
    return {
        ScopeLevel.L0_EXECUTION: "EXECUTION_LOCAL",
        ScopeLevel.L1_TEAM: "TEAM_LOCAL",
        ScopeLevel.L2_DOMAIN: "DOMAIN_CURATED",
        ScopeLevel.L3_ORG: "ORG_CANONICAL",
        ScopeLevel.L4_EXTERNAL: "EXTERNAL_STANDARD",
    }[scope]


class Neo4jMemoryProvider:
    """Neo4j-backed MemoryProvider enforcing URN IDs, ontology labels/edges, and parameterized Cypher."""

    def __init__(
        self,
        driver: Driver,
        *,
        embedder: EmbeddingProvider | None = None,
        org: str = "default-org",
        domain: str = "software-engineering",
        team: str = "core-platform",
    ) -> None:
        self._driver = driver
        self._embedder = embedder or LocalDeterministicEmbedder()
        self._org = org
        self._domain = domain
        self._team = team

    @property
    def embedder(self) -> EmbeddingProvider:
        return self._embedder

    def health(self) -> ProviderHealth:
        try:
            with self._driver.session() as session:
                val = session.run("RETURN 1 AS ok").single()
            return ProviderHealth(
                provider_id="neo4j_graph",
                healthy=bool(val and val["ok"] == 1),
                message="ok",
            )
        except Exception as exc:  # pragma: no cover - defensive health check
            return ProviderHealth(provider_id="neo4j_graph", healthy=False, message=str(exc))

    def store(self, candidate_or_entry: MemoryCandidate | MemoryEntry) -> MemoryWriteResult:
        entry = (
            self._candidate_to_entry(candidate_or_entry)
            if isinstance(candidate_or_entry, MemoryCandidate)
            else candidate_or_entry
        )
        validate_urn(entry.memory_id)
        label = _ALLOWED_MEMORY_LABELS[entry.type]
        embedding = self._embedder.embed(f"{entry.name} {entry.statement} {entry.summary}")
        entry_dict = self._serialize_entry_props(entry, embedding)

        with self._driver.session() as session:
            session.execute_write(self._tx_upsert_entry, label, entry_dict, entry)

        return MemoryWriteResult(
            memory_id=entry.memory_id,
            status=entry.status,
            written=True,
            reason="stored",
        )

    def get_by_id(self, memory_id: str) -> MemoryEntry | None:
        validate_urn(memory_id)
        with self._driver.session() as session:
            rec = session.run(
                """
                MATCH (n {id: $id})
                WHERE n:Lesson OR n:Rule OR n:Procedure OR n:Incident OR n:Observation OR n:Failure
                OPTIONAL MATCH (n)-[:SUPPORTED_BY]->(ev:Evidence)
                OPTIONAL MATCH (n)-[:APPLIES_TO]->(target)
                RETURN n, collect(DISTINCT ev) AS evidences, collect(DISTINCT target.id) AS targets
                """,
                id=memory_id,
            ).single()
        if rec is None:
            return None
        return self.record_to_entry(rec["n"], rec["evidences"], rec["targets"])

    def search(self, query: MemoryQuery) -> list[MemoryHit]:
        allowed_statuses = (
            [MemoryStatus.VALIDATED.value, MemoryStatus.PROMOTED.value, MemoryStatus.ACTIVE.value]
            if query.deny_unvalidated_lessons
            else [
                MemoryStatus.CANDIDATE.value,
                MemoryStatus.CORROBORATED.value,
                MemoryStatus.VALIDATED.value,
                MemoryStatus.PROMOTED.value,
                MemoryStatus.ACTIVE.value,
                MemoryStatus.STALE.value,
            ]
        )
        allowed_scopes = [s.value for s in query.allowed_scopes]
        embedding = self._embedder.embed(query.query_text)

        hits_by_id: dict[str, MemoryHit] = {}
        with self._driver.session() as session:
            vec_rows = session.run(
                """
                CALL db.index.vector.queryNodes('lesson_embedding', $k, $embedding)
                YIELD node AS n, score
                WHERE n.org = $org
                  AND n.scope_type IN $allowed_scopes
                  AND n.status IN $allowed_statuses
                  AND coalesce(n.binding_valid, true) = true
                  AND ($repository IS NULL OR n.validity_repository IN [$repository, '*'])
                OPTIONAL MATCH (n)-[:SUPPORTED_BY]->(ev:Evidence)
                OPTIONAL MATCH (n)-[:APPLIES_TO]->(target)
                RETURN n, score, collect(DISTINCT ev) AS evidences, collect(DISTINCT target.id) AS targets
                """,
                k=max(query.limit * 2, 10),
                embedding=embedding,
                org=query.org,
                allowed_scopes=allowed_scopes,
                allowed_statuses=allowed_statuses,
                repository=query.repository,
            ).data()

            ft_query = self.format_fulltext_query(query.query_text)
            ft_rows: list[dict[str, Any]] = []
            if ft_query:
                ft_rows = session.run(
                    """
                    CALL db.index.fulltext.queryNodes('knowledge_text', $ft_query)
                    YIELD node AS n, score
                    WHERE n.org = $org
                      AND n.scope_type IN $allowed_scopes
                      AND n.status IN $allowed_statuses
                      AND coalesce(n.binding_valid, true) = true
                      AND ($repository IS NULL OR n.validity_repository IN [$repository, '*'])
                    OPTIONAL MATCH (n)-[:SUPPORTED_BY]->(ev:Evidence)
                    OPTIONAL MATCH (n)-[:APPLIES_TO]->(target)
                    RETURN n, score, collect(DISTINCT ev) AS evidences, collect(DISTINCT target.id) AS targets
                    LIMIT $limit
                    """,
                    ft_query=ft_query,
                    org=query.org,
                    allowed_scopes=allowed_scopes,
                    allowed_statuses=allowed_statuses,
                    repository=query.repository,
                    limit=max(query.limit * 2, 10),
                ).data()

        for row in vec_rows + ft_rows:
            entry = self.record_to_entry(row["n"], row["evidences"], row["targets"])
            score = float(row["score"])
            existing = hits_by_id.get(entry.memory_id)
            if existing is None or score > existing.score:
                hits_by_id[entry.memory_id] = MemoryHit(
                    entry=entry,
                    score=score,
                    authority_level=_scope_authority_label(entry.scope_type),
                    source_scope=entry.scope_type,
                    publisher_id=entry.provenance.publisher_id,
                    provenance_refs=[ev.uri for ev in entry.evidence_refs],
                )
        ranked = sorted(hits_by_id.values(), key=lambda h: h.score, reverse=True)
        return ranked[: query.limit]

    def invalidate(self, memory_id: str, reason: str) -> bool:
        validate_urn(memory_id)
        with self._driver.session() as session:
            rec = session.run(
                """
                MATCH (n {id: $id})
                SET n.status = $status,
                    n.invalidation_reason = $reason,
                    n.updated_at = $now
                RETURN n.id AS id
                """,
                id=memory_id,
                status=MemoryStatus.STALE.value,
                reason=reason,
                now=datetime.now(UTC).isoformat(),
            ).single()
        return rec is not None

    def supersede(self, old_id: str, new_entry: MemoryEntry) -> MemoryWriteResult:
        validate_urn(old_id)
        validate_urn(new_entry.memory_id)
        new_entry = new_entry.model_copy(update={"supersedes": old_id})
        res = self.store(new_entry)
        with self._driver.session() as session:
            session.run(
                """
                MATCH (old {id: $old_id}), (new {id: $new_id})
                SET old.status = $superseded_status,
                    old.superseded_by = $new_id,
                    old.conflict_status = $conflict_superseded
                MERGE (new)-[:SUPERSEDES]->(old)
                """,
                old_id=old_id,
                new_id=new_entry.memory_id,
                superseded_status=MemoryStatus.SUPERSEDED.value,
                conflict_superseded=ConflictStatus.SUPERSEDED.value,
            ).consume()
        return res

    def record_conflict(self, entry_id_a: str, entry_id_b: str, *, reason: str = "") -> None:
        """Retain both conflicting entries explicitly via CONTRADICTED_BY edges (Scenario M10)."""
        validate_urn(entry_id_a)
        validate_urn(entry_id_b)
        with self._driver.session() as session:
            session.run(
                """
                MATCH (a {id: $a_id}), (b {id: $b_id})
                SET a.conflict_status = $status,
                    b.conflict_status = $status
                MERGE (a)-[r1:CONTRADICTED_BY]->(b)
                SET r1.reason = $reason
                MERGE (b)-[r2:CONTRADICTED_BY]->(a)
                SET r2.reason = $reason
                """,
                a_id=entry_id_a,
                b_id=entry_id_b,
                status=ConflictStatus.CONTRADICTORY.value,
                reason=reason,
            ).consume()

    def compact(self, scope: str) -> int:
        with self._driver.session() as session:
            rec = session.run(
                """
                MATCH (n)
                WHERE n.scope_id = $scope AND n.status IN [$rejected, $stale]
                SET n.status = $deprecated
                RETURN count(n) AS affected
                """,
                scope=scope,
                rejected=MemoryStatus.REJECTED.value,
                stale=MemoryStatus.STALE.value,
                deprecated=MemoryStatus.DEPRECATED.value,
            ).single()
        return int(rec["affected"]) if rec else 0

    def export_knowledge_snapshot(
        self,
        *,
        org: str,
        sanitize_local_bindings: bool = False,
    ) -> dict[str, Any]:
        """Export knowledge entries and conflict/supersedes edges for backup/restore verification."""
        with self._driver.session() as session:
            rows = session.run(
                """
                MATCH (n)
                WHERE (n:Lesson OR n:Rule OR n:Procedure OR n:Incident OR n:Observation OR n:Failure)
                  AND n.org = $org
                OPTIONAL MATCH (n)-[:SUPPORTED_BY]->(ev:Evidence)
                OPTIONAL MATCH (n)-[:APPLIES_TO]->(target)
                RETURN n, collect(DISTINCT ev) AS evidences, collect(DISTINCT target.id) AS targets
                """,
                org=org,
            ).data()
            conflicts = session.run(
                """
                MATCH (a)-[r:CONTRADICTED_BY]->(b)
                WHERE a.org = $org AND b.org = $org AND a.id < b.id
                RETURN a.id AS a_id, b.id AS b_id, coalesce(r.reason, '') AS reason
                """,
                org=org,
            ).data()
        entries: list[dict[str, Any]] = []
        for r in rows:
            item = self.record_to_entry(r["n"], r["evidences"], r["targets"]).model_dump(mode="json")
            if sanitize_local_bindings:
                item["local_binding_manifest"] = None
            entries.append(item)
        return {"org": org, "entries": entries, "conflicts": conflicts}

    def restore_knowledge_snapshot(self, snapshot: dict[str, Any]) -> int:
        """Restore exported knowledge entries and conflict edges idempotently."""
        entries = [MemoryEntry.model_validate(item) for item in snapshot.get("entries", [])]
        for entry in entries:
            self.store(entry)
        for c in snapshot.get("conflicts", []):
            self.record_conflict(c["a_id"], c["b_id"], reason=c.get("reason", ""))
        return len(entries)

    def entity_exists(self, urn: str, expected_label: NodeLabel | None = None) -> bool:
        validate_urn(urn)
        if expected_label is not None:
            label = expected_label.value
            if label not in _ALLOWED_TOPOLOGY_LABELS and label not in set(_ALLOWED_MEMORY_LABELS.values()):
                raise MemoryGovernanceError(f"Unsupported binding label check: {label}")
            cypher = f"MATCH (n:{label} {{id: $urn}}) RETURN count(n) AS c"
        else:
            cypher = "MATCH (n {id: $urn}) RETURN count(n) AS c"
        with self._driver.session() as session:
            rec = session.run(cypher, urn=urn).single()
        return bool(rec and rec["c"] > 0)

    def upsert_topology_batch(
        self,
        *,
        repo_urn: str,
        nodes: list[dict[str, Any]],
        edges: list[dict[str, Any]],
        prune_missing_modules: bool = True,
    ) -> dict[str, int]:
        """Idempotently MERGE engineering topology nodes and typed relationships."""
        validate_urn(repo_urn)
        for node in nodes:
            if node["label"] not in _ALLOWED_TOPOLOGY_LABELS:
                raise ControlPlaneError(f"Disallowed topology node label: {node['label']!r}")
            validate_urn(node["id"])
        for edge in edges:
            validate_relationship_type(edge["rel"])
            validate_urn(edge["from_id"])
            validate_urn(edge["to_id"])

        active_urns = [n["id"] for n in nodes]
        with self._driver.session() as session:
            def _tx(tx: Any) -> None:
                for node in nodes:
                    lbl = node["label"]
                    props = {k: v for k, v in node.items() if k not in {"label", "id"}}
                    tx.run(
                        f"""
                        MERGE (n:{lbl} {{id: $id}})
                        SET n += $props,
                            n.ontology_version = $ontology_version,
                            n.updated_at = $now
                        """,
                        id=node["id"],
                        props=props,
                        ontology_version=ONTOLOGY_VERSION_V1,
                        now=datetime.now(UTC).isoformat(),
                    ).consume()
                for edge in edges:
                    rel = validate_relationship_type(edge["rel"]).value
                    tx.run(
                        f"""
                        MATCH (a {{id: $from_id}}), (b {{id: $to_id}})
                        MERGE (a)-[r:{rel}]->(b)
                        SET r += $props
                        """,
                        from_id=edge["from_id"],
                        to_id=edge["to_id"],
                        props=edge.get("props", {}),
                    ).consume()
                if prune_missing_modules:
                    tx.run(
                        """
                        MATCH (repo:Repository {id: $repo_urn})-[:CONTAINS*1..3]->(child)
                        WHERE NOT child.id IN $active_urns
                          AND (child:Component OR child:Module OR child:Interface OR child:Test OR child:Dependency OR child:Pipeline)
                        DETACH DELETE child
                        """,
                        repo_urn=repo_urn,
                        active_urns=active_urns,
                    ).consume()

            session.execute_write(_tx)
        return {"nodes": len(nodes), "edges": len(edges)}

    def apply_outbox_event_idempotent(
        self,
        *,
        idempotency_key: str,
        topic: str,
        payload: dict[str, Any],
    ) -> bool:
        """Apply an outbox payload once using ProcessedOutboxEvent natural-key guard (Scenario V1)."""
        with self._driver.session() as session:
            def _tx(tx: Any) -> bool:
                existing = tx.run(
                    "MATCH (p:ProcessedOutboxEvent {id: $key}) RETURN p.id AS id",
                    key=idempotency_key,
                ).single()
                if existing is not None:
                    return False

                tx.run(
                    """
                    CREATE (p:ProcessedOutboxEvent {
                        id: $key,
                        topic: $topic,
                        processed_at: $now
                    })
                    """,
                    key=idempotency_key,
                    topic=topic,
                    now=datetime.now(UTC).isoformat(),
                ).consume()

                if topic == "memory.entry.upserted" and "entry" in payload:
                    entry = MemoryEntry.model_validate(payload["entry"])
                    label = _ALLOWED_MEMORY_LABELS[entry.type]
                    embedding = self._embedder.embed(f"{entry.name} {entry.statement} {entry.summary}")
                    self._tx_upsert_entry(tx, label, self._serialize_entry_props(entry, embedding), entry)
                elif topic in {"task.planned", "task.transitioned"} and "task_id" in payload:
                    task_urn = payload.get("task_urn") or build_urn(
                        org=self._org,
                        domain=self._domain,
                        team=self._team,
                        entity_type="task",
                        natural_key=f"task:{payload['task_id']}",
                    )
                    tx.run(
                        """
                        MERGE (t:Task {id: $task_urn})
                        SET t.task_id = $task_id,
                            t.state = $state,
                            t.ontology_version = $ontology_version,
                            t.updated_at = $now
                        """,
                        task_urn=task_urn,
                        task_id=payload["task_id"],
                        state=payload.get("state", "UNKNOWN"),
                        ontology_version=ONTOLOGY_VERSION_V1,
                        now=datetime.now(UTC).isoformat(),
                    ).consume()
                elif topic == "topology.sync" and "repo_urn" in payload:
                    for node in payload.get("nodes", []):
                        if node["label"] in _ALLOWED_TOPOLOGY_LABELS:
                            lbl = node["label"]
                            props = {k: v for k, v in node.items() if k not in {"label", "id"}}
                            tx.run(
                                f"MERGE (n:{lbl} {{id: $id}}) SET n += $props",
                                id=node["id"],
                                props=props,
                            ).consume()
                    for edge in payload.get("edges", []):
                        rel = validate_relationship_type(edge["rel"]).value
                        tx.run(
                            f"MATCH (a {{id: $f}}), (b {{id: $t}}) MERGE (a)-[:{rel}]->(b)",
                            f=edge["from_id"],
                            t=edge["to_id"],
                        ).consume()
                return True

            return bool(session.execute_write(_tx))

    def _candidate_to_entry(self, cand: MemoryCandidate) -> MemoryEntry:
        urn = build_urn(
            org=self._org,
            domain=self._domain,
            team=self._team,
            entity_type=cand.type.value.lower(),
            natural_key=f"{cand.task_id}:{cand.candidate_id}",
        )
        return MemoryEntry(
            memory_id=urn,
            scope_type=cand.proposed_scope,
            scope_id=cand.scope_id,
            type=cand.type,
            name=cand.summary[:80] or cand.statement[:80],
            statement=cand.statement,
            summary=cand.summary or cand.statement,
            provenance=MemoryProvenance(
                agent_profile=cand.producer_profile,
                runtime_id=cand.runtime_id,
                task_id=cand.task_id,
            ),
            evidence_refs=cand.evidence_refs,
            validity=cand.repository_validity,
            confidence=cand.confidence,
            status=MemoryStatus.CANDIDATE,
            applies_to_urns=cand.applies_to_urns,
            abstract_contract=cand.abstract_contract,
            local_binding_manifest=cand.local_binding_manifest,
            automation_level=cand.automation_level,
            binding_valid=(
                cand.local_binding_manifest.is_valid
                if cand.local_binding_manifest is not None
                else True
            ),
        )

    def _serialize_entry_props(self, entry: MemoryEntry, embedding: list[float]) -> dict[str, Any]:
        parsed = validate_urn(entry.memory_id)
        return {
            "id": entry.memory_id,
            "org": parsed.org,
            "domain": parsed.domain,
            "team": parsed.team,
            "scope_type": entry.scope_type.value,
            "scope_id": entry.scope_id,
            "memory_type": entry.type.value,
            "name": entry.name or entry.statement[:80],
            "statement": entry.statement,
            "summary": entry.summary,
            "agent_profile": entry.provenance.agent_profile,
            "runtime_id": entry.provenance.runtime_id,
            "task_id": entry.provenance.task_id,
            "publisher_id": entry.provenance.publisher_id,
            "validity_repository": entry.validity.repository,
            "validity_branch": entry.validity.branch,
            "validity_commit": entry.validity.commit,
            "validity_files": entry.validity.files,
            "validity_symbols": entry.validity.symbols,
            "observed_at": entry.validity.observed_at.isoformat(),
            "valid_from": entry.validity.valid_from.isoformat(),
            "valid_until": entry.validity.valid_until.isoformat() if entry.validity.valid_until else None,
            "confidence": entry.confidence,
            "status": entry.status.value,
            "shareability": entry.shareability.value,
            "classification": entry.classification.value,
            "ontology_version": entry.ontology_version,
            "automation_level": entry.automation_level.value if entry.automation_level else None,
            "conflict_status": entry.conflict_status.value,
            "supersedes": entry.supersedes,
            "superseded_by": entry.superseded_by,
            "binding_valid": entry.binding_valid,
            "abstract_contract_json": (
                entry.abstract_contract.model_dump_json() if entry.abstract_contract else None
            ),
            "local_binding_manifest_json": (
                entry.local_binding_manifest.model_dump_json() if entry.local_binding_manifest else None
            ),
            "embedding": embedding,
            "embedding_model": self._embedder.model_name,
            "embedding_version": self._embedder.model_version,
            "historical_utility": entry.historical_utility,
            "markings": entry.markings,
            "release_channel": entry.release_channel,
        }

    @staticmethod
    def _tx_upsert_entry(tx: Any, label: str, props: dict[str, Any], entry: MemoryEntry) -> None:
        tx.run(
            f"""
            MERGE (n:{label} {{id: $id}})
            SET n += $props
            """,
            id=entry.memory_id,
            props=props,
        ).consume()
        for ev in entry.evidence_refs:
            tx.run(
                """
                MATCH (n {id: $entry_id})
                MERGE (e:Evidence {id: $ev_id})
                SET e.uri = $uri,
                    e.sha256 = $sha256,
                    e.summary = $summary,
                    e.kind = $kind,
                    e.ontology_version = $ontology_version
                MERGE (n)-[:SUPPORTED_BY]->(e)
                """,
                entry_id=entry.memory_id,
                ev_id=ev.evidence_id,
                uri=ev.uri,
                sha256=ev.sha256,
                summary=ev.summary,
                kind=ev.kind,
                ontology_version=ONTOLOGY_VERSION_V1,
            ).consume()
        for target_urn in entry.applies_to_urns:
            tx.run(
                """
                MATCH (n {id: $entry_id}), (t {id: $target_urn})
                MERGE (n)-[:APPLIES_TO]->(t)
                """,
                entry_id=entry.memory_id,
                target_urn=target_urn,
            ).consume()

    @staticmethod
    def record_to_entry(
        node: Any,
        evidences: list[Any],
        targets: list[str],
    ) -> MemoryEntry:
        props = dict(node)
        from control_plane.domain.bindings import AbstractContract, LocalBindingManifest

        abstract_contract = (
            AbstractContract.model_validate_json(props["abstract_contract_json"])
            if props.get("abstract_contract_json")
            else None
        )
        local_binding_manifest = (
            LocalBindingManifest.model_validate_json(props["local_binding_manifest_json"])
            if props.get("local_binding_manifest_json")
            else None
        )
        ev_refs = [
            EvidenceRef(
                evidence_id=ev["id"],
                uri=ev["uri"],
                sha256=ev["sha256"],
                summary=ev.get("summary", ""),
                kind=ev.get("kind", "artifact"),
            )
            for ev in evidences
            if ev is not None
        ]
        return MemoryEntry(
            memory_id=props["id"],
            scope_type=ScopeLevel(props.get("scope_type", ScopeLevel.L1_TEAM.value)),
            scope_id=props.get("scope_id", "default"),
            type=MemoryType(props.get("memory_type", MemoryType.LESSON.value)),
            name=props.get("name", ""),
            statement=props.get("statement", ""),
            summary=props.get("summary", ""),
            provenance=MemoryProvenance(
                agent_profile=props.get("agent_profile", "unknown"),
                runtime_id=props.get("runtime_id", "adk_native"),
                task_id=props.get("task_id", "unknown"),
                publisher_id=props.get("publisher_id", "local-team-node"),
            ),
            evidence_refs=ev_refs,
            validity=RepositoryValidity(
                repository=props.get("validity_repository", "unknown"),
                branch=props.get("validity_branch", "main"),
                commit=props.get("validity_commit", "HEAD"),
                files=list(props.get("validity_files", [])),
                symbols=list(props.get("validity_symbols", [])),
                observed_at=datetime.fromisoformat(props["observed_at"])
                if props.get("observed_at")
                else datetime.now(UTC),
                valid_from=datetime.fromisoformat(props["valid_from"])
                if props.get("valid_from")
                else datetime.now(UTC),
                valid_until=datetime.fromisoformat(props["valid_until"])
                if props.get("valid_until")
                else None,
            ),
            confidence=float(props.get("confidence", 0.5)),
            status=MemoryStatus(props.get("status", MemoryStatus.CANDIDATE.value)),
            shareability=Shareability(props.get("shareability", Shareability.LOCAL_ONLY.value)),
            classification=Classification(props.get("classification", Classification.INTERNAL.value)),
            ontology_version=props.get("ontology_version", ONTOLOGY_VERSION_V1),
            automation_level=(
                AutomationLevel(props["automation_level"])
                if props.get("automation_level")
                else None
            ),
            conflict_status=ConflictStatus(props.get("conflict_status", ConflictStatus.CONSISTENT.value)),
            supersedes=props.get("supersedes"),
            superseded_by=props.get("superseded_by"),
            applies_to_urns=[t for t in targets if t],
            abstract_contract=abstract_contract,
            local_binding_manifest=local_binding_manifest,
            binding_valid=bool(props.get("binding_valid", True)),
            embedding_model=props.get("embedding_model"),
            embedding_version=props.get("embedding_version"),
            historical_utility=float(props.get("historical_utility", 0.5)),
            markings=list(props.get("markings", [])),
            release_channel=props.get("release_channel"),
        )

    @staticmethod
    def format_fulltext_query(raw: str) -> str:
        tokens = re.findall(r"[a-zA-Z0-9_]+", raw)
        return " OR ".join(tokens[:12])
