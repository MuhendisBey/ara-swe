# Deployment & Operations Guide

> **Secret Hygiene Notice:** All remote examples use RFC 5737 documentation IPs (`192.0.2.10`) and explicit placeholders (`YOUR_*_HERE`). Never commit `.env`, `deploy.local.env`, or private keys.

## Local Development Stack (`docker-compose.yml`)
Start PostgreSQL 16, Neo4j 5.26 Community, and MinIO locally on `127.0.0.1`:

```bash
docker compose up -d --wait
```

Services:
- **PostgreSQL:** `127.0.0.1:5432` (`control_plane` / `control_plane_local_dev`)
- **Neo4j:** `127.0.0.1:7474` (HTTP), `127.0.0.1:7687` (Bolt, `neo4j` / `neo4j_local_dev`)
- **MinIO:** `127.0.0.1:9000` (S3 API), `127.0.0.1:9001` (Console)

## Dual-Repository GitOps Separation
- **`control-plane/` (`MIT`):** Public-ready application source, tests, `Dockerfile`, and local Compose stack.
- **`../control-plane-ops/` (`Proprietary`):** Independent sibling repo holding `justfile`, `.sops.yaml`, `deploy.local.env.example`, and `stacks/control-plane/` manifests. No Git submodules are used.
