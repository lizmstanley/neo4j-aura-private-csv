from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Any, Protocol

from neo4j import GraphDatabase
from neo4j.exceptions import Neo4jError

from neo4j_aura_private_csv.cloudfront import CloudFrontCsvProvider
from neo4j_aura_private_csv.config import Settings

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_CYPHER_DIR = PROJECT_ROOT / "cypher"
ALLOWED_NODE_KINDS = ("Species", "HistoricalName", "Family", "Region")
ALLOWED_RELATIONSHIPS = ("RENAMED_TO", "LUMPED_INTO", "IN_FAMILY", "FOUND_IN")


class SummaryCountersProtocol(Protocol):
    @property
    def nodes_created(self) -> int: ...
    @property
    def nodes_deleted(self) -> int: ...
    @property
    def relationships_created(self) -> int: ...


class ResultSummaryProtocol(Protocol):
    @property
    def counters(self) -> SummaryCountersProtocol: ...


class Neo4jResultProtocol(Protocol):
    def consume(self) -> ResultSummaryProtocol: ...


class Neo4jSessionProtocol(Protocol):
    def run(
        self, query: str, parameters: dict[str, Any] | None = None, **kwargs: Any
    ) -> Neo4jResultProtocol: ...


class CsvProviderProtocol(Protocol):
    def get_distribution_domain(self) -> str: ...
    def s3_key_for(self, filename: str) -> str: ...
    def upload_csv(self, local_path: Path) -> str: ...
    def ensure_object_exists(self, s3_key: str) -> None: ...
    def list_s3_csv_keys(self, filename_pattern: str) -> list[str]: ...
    def sign_s3_key(self, s3_key: str) -> str: ...


class GraphLoadError(RuntimeError):
    """Raised when Neo4j fails to load a CSV, without exposing signed URLs in logs."""

    def __init__(self, file_label: str, neo4j_code: str | None) -> None:
        self.file_label = file_label
        self.neo4j_code = neo4j_code
        code_suffix = f" ({neo4j_code})" if neo4j_code else ""
        super().__init__(
            f"Neo4j failed to load CSV '{file_label}'{code_suffix}. "
            "URL redacted from logs to avoid exposing CloudFront signatures."
        )


def read_cypher(cypher_dir: Path, filename: str) -> str:
    return (cypher_dir / filename).read_text(encoding="utf-8")


def local_csv_url(csv_path: Path) -> str:
    """Return a file:/// URL relative to Neo4j's configured import directory."""
    return f"file:///{csv_path.name}"


def prepare_csv_sources(
    settings: Settings,
    data_dir: Path,
    nodes_filename: str,
    relationships_pattern: str,
    skip_upload: bool,
    provider: CsvProviderProtocol | None = None,
) -> tuple[str | Path, list[str | Path]]:
    """Validate (and upload, when remote) all CSV sources before modifying Neo4j.

    Returning S3 keys instead of signed URLs lets load_graph sign each file right
    before its LOAD CSV query executes so earlier loads cannot expire later URLs.
    """
    if settings.is_local:
        nodes_path = data_dir / nodes_filename
        if not nodes_path.is_file():
            raise FileNotFoundError(f"Nodes CSV not found: {nodes_path}")
        rel_paths = sorted(data_dir.glob(relationships_pattern))
        if not rel_paths:
            raise FileNotFoundError(
                f"No relationship CSVs matching '{relationships_pattern}' found in {data_dir}"
            )
        return nodes_path, list(rel_paths)

    if provider is None:
        raise ValueError("A CloudFrontCsvProvider is required for non-local environments.")

    # Resolve and cache the CloudFront distribution domain before modifying Neo4j.
    provider.get_distribution_domain()

    if skip_upload:
        nodes_key = provider.s3_key_for(nodes_filename)
        provider.ensure_object_exists(nodes_key)
        rel_keys = provider.list_s3_csv_keys(relationships_pattern)
        if not rel_keys:
            raise FileNotFoundError(
                f"No S3 relationship CSVs matching '{relationships_pattern}' "
                f"under prefix '{settings.s3_prefix}/'"
            )
        return nodes_key, list(rel_keys)

    nodes_path = data_dir / nodes_filename
    if not nodes_path.is_file():
        raise FileNotFoundError(f"Nodes CSV not found: {nodes_path}")
    rel_paths = sorted(data_dir.glob(relationships_pattern))
    if not rel_paths:
        raise FileNotFoundError(
            f"No relationship CSVs matching '{relationships_pattern}' found in {data_dir}"
        )

    nodes_key = provider.upload_csv(nodes_path)
    rel_keys = [provider.upload_csv(p) for p in rel_paths]
    return nodes_key, list(rel_keys)


def _sign_or_resolve_url(
    source: str | Path,
    settings: Settings,
    provider: CsvProviderProtocol | None,
) -> tuple[str, str]:
    if settings.is_local:
        if not isinstance(source, Path):
            raise TypeError(f"Expected local Path, got {type(source).__name__}")
        return source.name, local_csv_url(source)

    if provider is None:
        raise ValueError("A CloudFrontCsvProvider is required for non-local environments.")
    if not isinstance(source, str):
        raise TypeError(f"Expected S3 key string, got {type(source).__name__}")
    return source, provider.sign_s3_key(source)


def load_graph(
    session: Neo4jSessionProtocol,
    settings: Settings,
    cypher_dir: Path,
    nodes_source: str | Path,
    relationship_sources: list[str | Path],
    provider: CsvProviderProtocol | None = None,
    min_confidence: int = 80,
    allowed_kinds: tuple[str, ...] = ALLOWED_NODE_KINDS,
    allowed_relationships: tuple[str, ...] = ALLOWED_RELATIONSHIPS,
) -> None:
    """Initialize constraints, clear the target env, and bulk-load nodes and relationships.

    Uses auto-commit session.run() calls because Cypher CALL (...) { ... } IN TRANSACTIONS
    cannot run inside an explicit transaction block.
    """
    logger.info("Ensuring constraints for env '%s'", settings.graph_env)
    session.run(read_cypher(cypher_dir, "01_init_constraints.cypher")).consume()

    logger.info("Clearing existing graph data for env '%s'", settings.graph_env)
    del_summary = session.run(
        read_cypher(cypher_dir, "02_delete_env.cypher"),
        env=settings.graph_env,
    ).consume()
    logger.info(
        "Deleted %d existing nodes in env '%s'",
        del_summary.counters.nodes_deleted,
        settings.graph_env,
    )

    nodes_label, nodes_url = _sign_or_resolve_url(nodes_source, settings, provider)
    logger.info("Loading nodes from %s into env '%s'", nodes_label, settings.graph_env)
    try:
        nodes_summary = session.run(
            read_cypher(cypher_dir, "03_load_nodes.cypher"),
            csv_url=nodes_url,
            env=settings.graph_env,
            allowed_kinds=list(allowed_kinds),
        ).consume()
    except Neo4jError as err:
        # Drop the original traceback because Neo4j includes the full signed CSV URL in errors.
        raise GraphLoadError(nodes_label, err.code) from None
    logger.info(
        "Loaded %d nodes from %s",
        nodes_summary.counters.nodes_created,
        nodes_label,
    )

    rel_cypher = read_cypher(cypher_dir, "04_load_relationships.cypher")
    for rel_source in relationship_sources:
        rel_label, rel_url = _sign_or_resolve_url(rel_source, settings, provider)
        logger.info("Loading relationships from %s into env '%s'", rel_label, settings.graph_env)
        try:
            rel_summary = session.run(
                rel_cypher,
                csv_url=rel_url,
                env=settings.graph_env,
                min_confidence=min_confidence,
                allowed_relationships=list(allowed_relationships),
            ).consume()
        except Neo4jError as err:
            raise GraphLoadError(rel_label, err.code) from None
        logger.info(
            "Loaded %d relationships from %s",
            rel_summary.counters.relationships_created,
            rel_label,
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Bulk load CSV files into local Neo4j or Neo4j Aura (via CloudFront signed URLs)."
        )
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip interactive confirmation before replacing data in the target env.",
    )
    parser.add_argument(
        "--skip-upload",
        action="store_true",
        help="Sign CloudFront URLs for CSVs already in S3 instead of uploading local files first.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help=f"Directory containing local CSV files (default: {DEFAULT_DATA_DIR}).",
    )
    parser.add_argument(
        "--cypher-dir",
        type=Path,
        default=DEFAULT_CYPHER_DIR,
        help=f"Directory containing Cypher scripts (default: {DEFAULT_CYPHER_DIR}).",
    )
    parser.add_argument(
        "--nodes-file",
        default="bird_nodes.csv",
        help="Nodes CSV filename (default: bird_nodes.csv).",
    )
    parser.add_argument(
        "--relationships-pattern",
        default="relationships_*.csv",
        help="Glob pattern for relationship CSV files (default: relationships_*.csv).",
    )
    parser.add_argument(
        "--min-confidence",
        type=int,
        default=80,
        help="Minimum confidence threshold for relationship rows (default: 80).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    args = parse_args(argv)
    settings = Settings.from_env()

    if not args.yes:
        reply = input(
            f"Replace env '{settings.graph_env}' in {settings.neo4j_uri}? (y/N): "
        ).strip()
        if reply.lower() not in ("y", "yes"):
            logger.info("Aborted.")
            return 0

    provider = None if settings.is_local else CloudFrontCsvProvider(settings)
    nodes_source, relationship_sources = prepare_csv_sources(
        settings=settings,
        data_dir=args.data_dir,
        nodes_filename=args.nodes_file,
        relationships_pattern=args.relationships_pattern,
        skip_upload=args.skip_upload,
        provider=provider,
    )

    with GraphDatabase.driver(
        settings.neo4j_uri,
        auth=(settings.neo4j_username, settings.neo4j_password),
        max_connection_lifetime=600,
    ) as driver:
        driver.verify_connectivity()
        with driver.session(database=settings.neo4j_database) as session:
            load_graph(
                session=session,
                settings=settings,
                cypher_dir=args.cypher_dir,
                nodes_source=nodes_source,
                relationship_sources=relationship_sources,
                provider=provider,
                min_confidence=args.min_confidence,
            )

    logger.info("Done loading env '%s'.", settings.graph_env)
    return 0


if __name__ == "__main__":
    sys.exit(main())
