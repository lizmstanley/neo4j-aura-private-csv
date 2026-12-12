# neo4j-aura-private-csv

Python CLI (`load-graph`) that bulk-loads CSV files into Neo4j Aura from a private Amazon S3 bucket via short-lived CloudFront signed URLs, or into local Docker Neo4j via `file:///` URLs. See `README.md` for AWS OAC/keypair setup and usage.

## Commands

| Command | Purpose / notes |
| --- | --- |
| `uv sync --locked` | Install pinned dependencies from `uv.lock` (Python `>=3.11`) |
| `uv run ruff format --check` | Check Python formatting |
| `uv run ruff check` | Lint Python files |
| `uv run mypy` | Strict typecheck on `src/`, `local_aws/`, and `tests/` |
| `uv run pytest` | Run offline unit tests |
| `uv run load-graph` | Run loader CLI (reads `.env`; `NEO4J_GRAPH_ENV` selects local vs. Aura) |
| `docker compose up -d` | Start local Neo4j (`7474` HTTP, `7687` Bolt; mounts `data/` read-only at `/import`) |
| `docker compose --profile local-aws up -d` | Also start local Moto S3 (`5000`) and CloudFront signature-verifying proxy (`8080`) |

## Layout

- `src/neo4j_aura_private_csv/`: Package source (`config.py`, `cloudfront.py` for S3 upload and RSA-SHA1 URL signing, `loader.py` CLI entrypoint).
- `cypher/`: Ordered Cypher scripts (`01_init_constraints.cypher` through `04_load_relationships.cypher`) parameterized with `$csv_url` and `$env`.
- `data/`: Sample bird taxonomy CSVs used for local testing.
- `local_aws/`: Optional local CloudFront proxy (`cf_proxy.py`, `Dockerfile`) for exercising signed URLs without AWS.
- `tests/`: Pytest suite (`test_*.py`).
- Gitignored secrets and keys: `.env`, `*.pem`, `local_aws/keys/`.

## Rules and invariants

- Never commit `.env`, RSA private keys (`*.pem`), or anything under `local_aws/keys/`.
- Keep every node and relationship scoped by `env` with the composite uniqueness constraint on `(id, kind, env)` so `dev`, `staging`, and `prod` coexist cleanly in one Neo4j instance.
- Keep Cypher `LOAD CSV` statements parameterized (`$csv_url`) and batched (`IN TRANSACTIONS OF 1000 ROWS`); never interpolate signed URLs into query text.
- Keep the S3 bucket private (Block Public Access enabled, CloudFront OAC + trusted key groups); never emit unsigned or public S3 URLs.

## Workflows

`.github/workflows/load-graph.yml` is a manual `workflow_dispatch` workflow targeting `dev`, `staging`, or `prod` via AWS OIDC (or local credentials when `ACT` is set). No automated PR lint/test workflow exists yet; run `ruff`, `mypy`, and `pytest` locally before pushing.
