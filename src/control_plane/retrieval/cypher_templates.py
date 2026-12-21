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
    DIRECTIONAL_DEPENDENTS = "DIRECTIONAL_DEPENDENTS"
    DIRECTIONAL_DEPENDENCIES = "DIRECTIONAL_DEPENDENCIES"
    AFFECTED_TESTS = "AFFECTED_TESTS"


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
    QueryTemplateId.DIRECTIONAL_DEPENDENTS: """
        MATCH (seed)
        WHERE seed.id IN $seed_urns
          AND seed.org = $org
          AND ($repository IS NULL OR coalesce(seed.repository, $repository) = $repository)
        OPTIONAL MATCH (owner:Module)-[:EXPOSES]->(seed)
        WHERE owner.org = $org
          AND ($repository IS NULL OR coalesce(owner.repository, $repository) = $repository)
        WITH collect(DISTINCT seed) + collect(DISTINCT owner) AS raw_targets
        UNWIND raw_targets AS target
        WITH DISTINCT target
        WHERE target IS NOT NULL
        MATCH path = (caller)-[:DEPENDS_ON|CALLS*1..2]->(target)
        WHERE caller.id <> target.id
          AND NOT caller.id IN $seed_urns
          AND (caller:Component OR caller:Module OR caller:Interface OR caller:Test)
          AND all(
              nd IN nodes(path)
              WHERE coalesce(nd.org, $org) = $org
                AND ($repository IS NULL OR coalesce(nd.repository, $repository) = $repository)
          )
        WITH caller, path
        ORDER BY length(path) ASC
        WITH caller, collect(path)[0] AS shortest
        RETURN caller.id AS urn,
               labels(caller)[0] AS label,
               coalesce(caller.name, caller.id) AS name,
               caller.file_path AS file_path,
               length(shortest) AS hop_distance,
               [rel IN relationships(shortest) | type(rel)] AS rel_types
        ORDER BY hop_distance ASC, urn ASC
        LIMIT $limit
    """,
    QueryTemplateId.DIRECTIONAL_DEPENDENCIES: """
        MATCH (seed)
        WHERE seed.id IN $seed_urns
          AND seed.org = $org
          AND ($repository IS NULL OR coalesce(seed.repository, $repository) = $repository)
        OPTIONAL MATCH (owner:Module)-[:EXPOSES]->(seed)
        WHERE owner.org = $org
          AND ($repository IS NULL OR coalesce(owner.repository, $repository) = $repository)
        WITH collect(DISTINCT seed) + collect(DISTINCT owner) AS raw_sources
        UNWIND raw_sources AS src
        WITH DISTINCT src
        WHERE src IS NOT NULL
        MATCH path = (src)-[:DEPENDS_ON|CALLS*1..2]->(dep)
        WHERE dep.id <> src.id
          AND NOT dep.id IN $seed_urns
          AND (dep:Component OR dep:Module OR dep:Interface OR dep:Dependency)
          AND all(
              nd IN nodes(path)
              WHERE coalesce(nd.org, $org) = $org
                AND ($repository IS NULL OR coalesce(nd.repository, $repository) = $repository)
          )
        WITH dep, path
        ORDER BY length(path) ASC
        WITH dep, collect(path)[0] AS shortest
        RETURN dep.id AS urn,
               labels(dep)[0] AS label,
               coalesce(dep.name, dep.id) AS name,
               dep.file_path AS file_path,
               length(shortest) AS hop_distance,
               [rel IN relationships(shortest) | type(rel)] AS rel_types
        ORDER BY hop_distance ASC, urn ASC
        LIMIT $limit
    """,
    QueryTemplateId.AFFECTED_TESTS: """
        MATCH (seed)
        WHERE seed.id IN $seed_urns
          AND seed.org = $org
          AND ($repository IS NULL OR coalesce(seed.repository, $repository) = $repository)
        OPTIONAL MATCH (owner:Module)-[:EXPOSES]->(seed)
        WHERE owner.org = $org
          AND ($repository IS NULL OR coalesce(owner.repository, $repository) = $repository)
        OPTIONAL MATCH (seed)-[:CONTAINS]->(child:Module)
        WHERE seed:Component
          AND child.org = $org
          AND ($repository IS NULL OR coalesce(child.repository, $repository) = $repository)
        WITH collect(DISTINCT seed) + collect(DISTINCT owner) + collect(DISTINCT child) AS raw_bases
        UNWIND raw_bases AS base
        WITH DISTINCT base
        WHERE base IS NOT NULL
        MATCH path = (base)<-[:DEPENDS_ON|CALLS*0..2]-(m)-[:TESTED_BY]->(t:Test)
        WHERE t.org = $org
          AND ($repository IS NULL OR coalesce(t.repository, $repository) = $repository)
          AND all(
              nd IN nodes(path)
              WHERE coalesce(nd.org, $org) = $org
                AND ($repository IS NULL OR coalesce(nd.repository, $repository) = $repository)
          )
        RETURN t.id AS urn,
               coalesce(t.name, t.id) AS name,
               t.file_path AS file_path,
               min(length(path)) AS hop_distance
        ORDER BY hop_distance ASC, file_path ASC
        LIMIT $limit
    """,
}
