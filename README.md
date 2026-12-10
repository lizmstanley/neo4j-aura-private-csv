# neo4j-aura-private-csv

Bulk load CSV files stored in a private Amazon S3 bucket into Neo4j Aura using Cypher's `LOAD CSV` and short-lived CloudFront signed URLs, without making the bucket or files public.

To run `LOAD CSV`, Neo4j Aura needs an HTTPS URL it can reach directly. Leaving an S3 bucket public is not an option when the CSVs contain private data. Putting CloudFront with Origin Access Control (OAC) in front of a private S3 bucket and signing short-lived URLs with per-developer RSA keypairs lets Aura pull the files over HTTPS while the bucket stays locked down.

The same loader script runs against a local Neo4j Docker container (using `file:///` URLs from a bind-mounted `data/` directory) and against Neo4j Aura (using CloudFront signed URLs), controlled by `NEO4J_GRAPH_ENV`.

## How it works

```mermaid
flowchart LR
    Loader["load-graph CLI\n(local RSA private key)"]
    S3[("Private S3 Bucket\n(Block Public Access: ON)")]
    CF["CloudFront Distribution\n(OAC + Trusted Key Group)"]
    Aura[("Neo4j Aura")]
    Public["Direct / unsigned request"]

    Loader -->|"1. Upload CSVs\n(or --skip-upload)"| S3
    Loader -->|"2. LOAD CSV FROM $csv_url\n(Bolt, 15-min signed URL)"| Aura
    Aura -->|"3. HTTPS GET\nwith signed URL"| CF
    CF -->|"4. Verify RSA-SHA1 sig,\nfetch via OAC"| S3
    Public -.->|"403 Forbidden"| S3
    Public -.->|"403 Forbidden"| CF
```

1. The CSVs live in a private S3 bucket, organized under an environment prefix (for example, `dev/bird_nodes.csv` or `prod/bird_nodes.csv`).
2. A CloudFront distribution sits in front of that bucket using Origin Access Control (OAC), with viewer access restricted to trusted key groups.
3. Each developer generates their own RSA keypair locally and registers only the public key in CloudFront. No private keys are shared.
4. When the loader runs against Aura, it optionally uploads updated CSVs to S3, then signs a 15-minute CloudFront URL right before running each `LOAD CSV` statement.
5. Each Cypher script passes `$csv_url` as a query parameter and writes in batches of 1,000 rows (`CALL (...) { ... } IN TRANSACTIONS OF 1000 ROWS`) so Aura does not run out of memory on large files.

All nodes and relationships carry an `env` property and a composite uniqueness constraint on `(id, kind, env)`, so multiple environments (dev, staging, prod) can share a single Neo4j instance without colliding.

## Project layout

- [`cypher/`](./cypher) - Cypher scripts for constraints, batched deletes, node loads, and relationship loads
- [`data/`](./data) - Small sample bird taxonomy CSVs (species, historical names, families, and regions) used for local testing
- [`local_aws/`](./local_aws) - Optional local CloudFront signature-verifying HTTP proxy for testing the signed-URL flow without AWS
- [`.github/workflows/load-graph.yml`](./.github/workflows/load-graph.yml) - Example `workflow_dispatch` GitHub Action (a possible next step for moving loads off a laptop)
- [`src/neo4j_aura_private_csv/cloudfront.py`](./src/neo4j_aura_private_csv/cloudfront.py) - S3 upload, CloudFront distribution lookup, and RSA-SHA1 URL signing
- [`src/neo4j_aura_private_csv/loader.py`](./src/neo4j_aura_private_csv/loader.py) - CLI entry point (`load-graph`) for both local Neo4j and Aura
- [`tests/`](./tests) - Unit tests for URL signing, distribution lookup, Cypher parameter binding, and local proxy verification

## Prerequisites

- Python 3.11+ and [`uv`](https://docs.astral.sh/uv/)
- Docker (only needed for running Neo4j locally)
- An AWS account with a private S3 bucket and CloudFront access (only needed when loading into Neo4j Aura)
- `openssl` (only needed once, to generate your RSA keypair for CloudFront)

## Quick start (local Neo4j)

If you just want to run the loader against a local Neo4j container with the sample CSVs:

1. Install dependencies:
   ```bash
   uv sync
   ```
2. Copy the example environment file:
   ```bash
   cp .env.example .env
   ```
   The defaults in `.env.example` point at the local Docker container (`NEO4J_GRAPH_ENV=local`).
3. Start Neo4j:
   ```bash
   docker compose up -d
   ```
   The `data/` directory is bind-mounted read-only into `/import` (with `NEO4J_server_directories_import=/import`, since Neo4j's entrypoint runs `chown` on `/var/lib/neo4j/import`), so editing a CSV does not require rebuilding a Docker image.
4. Load the sample graph:
   ```bash
   uv run load-graph
   ```
5. Open Neo4j Browser at `http://localhost:7474` (user `neo4j`, password `localpassword`) and run:
   ```cypher
   MATCH (n:BirdEntity {env: 'local'})-[r]->(m)
   RETURN n, r, m
   ```

## Setting up S3 and CloudFront for Neo4j Aura

Assuming you already have a private S3 bucket (with "Block all public access" enabled) for storing your CSVs:

### 1. Generate a local RSA keypair

Each person who runs the loader should create their own keypair so private keys are never shared and individual keys can be revoked:

```bash
openssl genrsa -out cf-neo4j-private.pem 2048
openssl rsa -pubout -in cf-neo4j-private.pem -out cf-neo4j-public.pem
```

Keep `cf-neo4j-private.pem` outside the repo (never commit it).

### 2. Register the public key and key group in CloudFront

1. In the AWS Console, open **CloudFront** > **Key management** > **Public keys** > **Create public key**.
2. Give it a recognizable name (for example, `neo4j-yourname`) and paste the full contents of `cf-neo4j-public.pem`.
3. Note the generated **Public key ID** (it looks like `KXXXXXXXXXXXXX`).
4. Under **Key management** > **Key groups**, create a key group (or open the existing one) and attach your public key.

### 3. Create the CloudFront distribution (first-time setup)

1. Create a new CloudFront distribution with your private S3 bucket as the origin domain.
2. Under **Origin access**, select **Origin access control settings (recommended)** and create an OAC with **Sign requests** enabled.
3. Under **Viewer**, set **Restrict viewer access** to **Yes**, select **Trusted key groups**, and attach the key group you created.
4. Under **Cache key and origin requests**, choose the **`CachingDisabled`** managed cache policy. CloudFront's default caching ignores signed-URL query parameters, so overwriting the same S3 key (`dev/bird_nodes.csv`) could otherwise serve stale CSVs from edge cache.
5. After creating the distribution, copy the S3 bucket policy statement CloudFront generates and paste it into your S3 bucket's permissions so only that CloudFront distribution can read objects from it.

If the distribution already exists and you are onboarding another developer, skip step 3 after attaching their public key to the existing key group (or, if they created a separate key group, add it under **Behaviors** > **Edit** > **Restrict viewer access**).

### 4. Configure `.env` and run against Aura

Set your Aura and AWS variables in `.env` (or export them in your shell):

```bash
NEO4J_GRAPH_ENV=dev
NEO4J_URI=neo4j+s://<instance-id>.databases.neo4j.io
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=<your-aura-password>

AWS_PROFILE=<your-aws-profile>
AWS_DEFAULT_REGION=us-east-1
NEO4J_S3_BUCKET=<your-private-bucket>
NEO4J_CLOUDFRONT_PRIVATE_KEY_PATH=/path/to/cf-neo4j-private.pem
NEO4J_CLOUDFRONT_PUBLIC_KEY_ID=KXXXXXXXXXXXXX
# Optional: set this to skip calling cloudfront:ListDistributions
NEO4J_CLOUDFRONT_DOMAIN=d111111abcdef8.cloudfront.net
```

Then run the loader:

```bash
# Upload local CSVs to s3://<bucket>/<env>/, sign each URL, and load into Aura
uv run load-graph

# Or, if the CSVs are already stored in S3 under <env>/, skip the upload step
uv run load-graph --skip-upload
```

Pass `-y` / `--yes` to skip the interactive confirmation prompt (useful in CI or scheduled jobs).

## Testing the signed-URL flow locally (no AWS account required)

If you want to exercise the full S3 upload and CloudFront RSA-SHA1 signed-URL flow locally before wiring up AWS, `docker-compose.yml` includes an optional `local-aws` profile. It adds [`motoserver/moto`](https://github.com/getmoto/moto) as a local S3 endpoint and [`local_aws/cf_proxy.py`](./local_aws/cf_proxy.py), a small HTTP proxy that verifies CloudFront canned-policy RSA-SHA1 signatures against your local public key (returning `403` for unsigned, expired, or tampered requests) and fetches the CSV from local S3 for Neo4j.

1. Generate a local test keypair:
   ```bash
   mkdir -p local_aws/keys
   openssl genrsa -out local_aws/keys/cf-private.pem 2048
   openssl rsa -pubout -in local_aws/keys/cf-private.pem -out local_aws/keys/cf-public.pem
   ```
2. Start Neo4j along with the local S3 and CloudFront proxy containers:
   ```bash
   docker compose --profile local-aws up -d --build
   ```
3. Run the loader in remote mode against the local stack:
   ```bash
   NEO4J_GRAPH_ENV=dev \
   AWS_ENDPOINT_URL=http://localhost:5000 \
   AWS_ACCESS_KEY_ID=test \
   AWS_SECRET_ACCESS_KEY=test \
   NEO4J_S3_BUCKET=local-neo4j-csv-bucket \
   NEO4J_CLOUDFRONT_PUBLIC_KEY_ID=KLOCALTEST123 \
   NEO4J_CLOUDFRONT_PRIVATE_KEY_PATH=./local_aws/keys/cf-private.pem \
   NEO4J_CLOUDFRONT_DOMAIN=http://cf-proxy:8080 \
   uv run load-graph --yes
   ```
4. Verify an unsigned request is rejected:
   ```bash
   curl -i http://localhost:8080/dev/bird_nodes.csv
   # HTTP/1.0 403 Forbidden
   ```

You can also pass `--skip-upload` on a second run to test signing and loading CSVs that are already stored in the local S3 bucket.

## Possible next steps: moving loads off a local machine

The original workflow ran from a developer's laptop, which works fine for occasional loads. Two ways to take it further if you want loads out of local terminals:

```mermaid
flowchart LR
    subgraph Triggers["Execution options"]
        Local["1. Developer laptop (original)\nLocal RSA key + AWS profile"]
        GHA["2. GitHub Actions (workflow_dispatch)\nAWS OIDC + CI key secret + prod approval"]
        Lambda["3. S3 ObjectCreated -> AWS Lambda\nSecrets Manager key + Aura creds"]
    end

    subgraph Target["Same private load path"]
        Aura[("Neo4j Aura\nLOAD CSV FROM $csv_url")]
        CF["CloudFront OAC\n(verifies RSA-SHA1 sig)"]
        S3[("Private S3 Bucket")]
        Aura -->|"Signed HTTPS GET"| CF
        CF -->|"OAC fetch"| S3
    end

    Local --> Aura
    GHA --> Aura
    Lambda --> Aura
```

### GitHub Actions (`workflow_dispatch`)

[`.github/workflows/load-graph.yml`](./.github/workflows/load-graph.yml) is a starting point for running the same `load-graph` CLI manually from the **Actions** tab. You pick the target environment (`dev`, `staging`, `prod`) and whether to pass `--skip-upload`, and a per-environment `concurrency` group prevents overlapping reloads against the same namespace.

To wire it up:

1. Generate a dedicated RSA keypair for CI (for example, `neo4j-github-actions`) and add its public key to your CloudFront key group so you can rotate or revoke it separately from developer keys.
2. Create GitHub **Environments** (`dev`, `staging`, `prod`), with required reviewers on `prod` if you want an approval gate before a prod reload.
3. Configure an AWS IAM role for GitHub OIDC (so you don't store static AWS access keys in GitHub) with permission to upload/list objects in your S3 bucket.
4. Set these per-environment values in GitHub:
   - **Secrets:** `AWS_ROLE_ARN`, `NEO4J_URI`, `NEO4J_USERNAME`, `NEO4J_PASSWORD`, `NEO4J_CLOUDFRONT_PUBLIC_KEY_ID`, `NEO4J_CLOUDFRONT_PRIVATE_KEY`
   - **Variables:** `AWS_DEFAULT_REGION`, `NEO4J_S3_BUCKET`, `NEO4J_CLOUDFRONT_DOMAIN`, and optionally `NEO4J_DATABASE`

The workflow writes `NEO4J_CLOUDFRONT_PRIVATE_KEY` to `$RUNNER_TEMP/cf-private.pem` with mode `600`, runs `uv run load-graph --yes`, and removes the file in an `if: always()` step. It also skips the GitHub OIDC step when `env.ACT` is set so you can dry-run the workflow locally with [`nektos/act`](https://github.com/nektos/act) against the `local-aws` Docker stack.

### S3-triggered Lambda

If CSVs are already being dropped into S3 by an upstream pipeline, you can go a step further and trigger an AWS Lambda from S3 `ObjectCreated` events. The Lambda reads the CloudFront private key and Neo4j Aura credentials from AWS Secrets Manager, signs a short-lived CloudFront URL for the key in the S3 event, and executes the `LOAD CSV` Cypher against Aura.

A few things to account for before going event-driven:

- **Load order:** nodes have to finish loading before relationship CSVs can `MATCH` them. If a pipeline drops several files at once, trigger the Lambda off a single manifest or `_ready` file written last, or orchestrate the sequence with Step Functions.
- **15-minute Lambda timeout:** fine for moderate graphs, and it lines up with a 15-minute signed URL TTL. For much larger loads, trigger an ECS Fargate task via EventBridge instead.
- **At-least-once delivery:** S3 notifications can fire more than once for the same object. `MERGE` with node uniqueness constraints makes sequential retries safe, though relationships do not have a uniqueness constraint in Community Edition, so use a concurrency lock or deduplication so two triggers do not run at the same time.

## Notes and caveats

- **CloudFront signing requires SHA-1.** `cloudfront.py` signs URLs using RSA PKCS#1 v1.5 with `hashes.SHA1()`, which is what CloudFront expects for canned signed URL policies.
- **Disable CloudFront caching for mutable CSV keys.** Set the distribution behavior's cache policy to `CachingDisabled` (or write each upload to a unique S3 prefix) so reloads never read a stale cached CSV after overwriting a key in place.
- **No signed URLs in logs or tracebacks.** The loader logs only the filename or S3 key, and wraps Neo4j `LOAD CSV` failures in `GraphLoadError` (stripping the raw signed URL from Neo4j's error message) so live signatures do not end up in terminal or CI logs.
- **Upload and verify before deleting.** All CSVs are uploaded (or verified in S3 with `head_object` under `--skip-upload`) before `02_delete_env.cypher` runs, while each CloudFront URL is still signed right before its own `LOAD CSV` query so earlier loads cannot expire later URLs.
- **Non-atomic reload.** `02_delete_env.cypher` deletes the target `env` before reloading nodes and relationships. If your application queries Neo4j directly without a cache in front, keep that brief empty window in mind.
- **Why CloudFront instead of S3 presigned URLs?** S3 presigned URLs (`s3.generate_presigned_url`) are simpler to set up and work well if you do not need separate key management. CloudFront + OAC is heavier upfront, but decouples URL signing from short-lived IAM/STS sessions, gives you per-developer revocable keypairs, and supports custom policies like IP restrictions if you need them later.

## Running tests

```bash
uv run pytest
uv run ruff check src local_aws tests
uv run mypy
```
