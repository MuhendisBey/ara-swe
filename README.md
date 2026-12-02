# Agent Runtime-Agnostic Software Engineering Control Plane (`v0.1.0`)

Implementation of the **v1.2 Reconciled** Software Engineering Control Plane (`ADR-001`–`ADR-018`, `D01`–`D36`) built on **Google ADK**, **PostgreSQL**, **Neo4j**, and **MinIO**.

## Quickstart

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
docker compose up -d --wait
.venv/bin/pytest -v
```

## Documentation
- [Normative Master Spec (v1.2 Reconciled)](docs/specs/MASTER_SPEC_v1.2.md)
- [Architecture Overview](docs/architecture.md)
- [Architectural Decisions (ADR-001–ADR-018)](docs/architectural_decisions.md)
- [Deployment Guide](docs/deployment.md)
