"""Closed set of parameterized Cypher query templates (ADR-011: no arbitrary Cypher by agents)."""

from __future__ import annotations

from enum import StrEnum


class QueryTemplateId(StrEnum):
    VECTOR_LESSON_SEARCH = "VECTOR_LESSON_SEARCH"
    FULLTEXT_KNOWLEDGE_SEARCH = "FULLTEXT_KNOWLEDGE_SEARCH"
    RESOLVE_TOPOLOGY_ENTITIES = "RESOLVE_TOPOLOGY_ENTITIES"
    BOUNDED_SUBGRAPH_FETCH = "BOUNDED_SUBGRAPH_FETCH"
    ACTIVE_RULES_AND_PROCEDURES = "ACTIVE_RULES_AND_PROCEDURES"
    LINKED_EXPERIENCE_FOR_PROCEDURES = "LINKED_EXPERIENCE_FOR_PROCEDURES"


CYPHER_TEMPLATES: dict[QueryTemplateId, str] = {
    QueryTemplateId.VECTOR_LESSON_SEARCH: """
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
    QueryTemplateId.FULLTEXT_KNOWLEDGE_SEARCH: """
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
    QueryTemplateId.RESOLVE_TOPOLOGY_ENTITIES: """
        MATCH (n)
        WHERE (n:Component OR n:Module OR n:Interface OR n:Test)
          AND n.org = $org
          AND ($repository IS NULL OR n.repository = $repository)
          AND (
              n.file_path IN $file_paths
              OR n.name IN $symbols
              OR n.symbol_name IN $symbols
              OR any(term IN $terms WHERE toLower(coalesce(n.name, '')) CONTAINS toLower(term))
          )
        RETURN n.id AS id, labels(n) AS labels, properties(n) AS props
        LIMIT $limit
    """,
    QueryTemplateId.BOUNDED_SUBGRAPH_FETCH: """
        MATCH (seed)
        WHERE seed.id IN $seed_urns
          AND seed.org = $org
        MATCH path = (seed)-[r*1..3]-(nbr)
        WHERE all(rel IN r WHERE type(rel) IN $allowed_edges)
          AND any(lbl IN labels(nbr) WHERE lbl IN $allowed_nodes)
          AND all(
              nd IN nodes(path)
              WHERE coalesce(nd.org, $org) = $org
                AND ($repository IS NULL OR coalesce(nd.repository, coalesce(nd.validity_repository, $repository)) = $repository)
          )
        WITH nbr, r
        LIMIT $max_paths
        RETURN nbr.id AS node_id,
               labels(nbr) AS node_labels,
               properties(nbr) AS node_props,
               [rel IN r | {
                   rel_type: type(rel),
                   from_id: startNode(rel).id,
                   to_id: endNode(rel).id
               }] AS rels
        LIMIT $max_nodes
    """,
    QueryTemplateId.ACTIVE_RULES_AND_PROCEDURES: """
        MATCH (n)
        WHERE (n:Rule OR n:Procedure OR n:Policy)
          AND n.org = $org
          AND n.scope_type IN $allowed_scopes
          AND n.status IN $allowed_statuses
          AND coalesce(n.binding_valid, true) = true
          AND ($repository IS NULL OR n.validity_repository IN [$repository, '*'])
        OPTIONAL MATCH (n)-[:SUPPORTED_BY]->(ev:Evidence)
        OPTIONAL MATCH (n)-[:APPLIES_TO]->(target)
        RETURN n, 0.85 AS score, collect(DISTINCT ev) AS evidences, collect(DISTINCT target.id) AS targets
        LIMIT $limit
    """,
    QueryTemplateId.LINKED_EXPERIENCE_FOR_PROCEDURES: """
        MATCH (exp)-[:APPLIES_TO]->(proc:Procedure)
        WHERE proc.id IN $procedure_urns
          AND (exp:Lesson OR exp:Incident OR exp:Rule)
          AND exp.org = $org
          AND exp.scope_type IN $allowed_scopes
          AND exp.status IN $allowed_statuses
          AND coalesce(exp.binding_valid, true) = true
          AND ($repository IS NULL OR exp.validity_repository IN [$repository, '*'])
        OPTIONAL MATCH (exp)-[:SUPPORTED_BY]->(ev:Evidence)
        OPTIONAL MATCH (exp)-[:APPLIES_TO]->(target)
        RETURN exp AS n, 0.90 AS score, collect(DISTINCT ev) AS evidences, collect(DISTINCT target.id) AS targets
        LIMIT $limit
    """,
}
