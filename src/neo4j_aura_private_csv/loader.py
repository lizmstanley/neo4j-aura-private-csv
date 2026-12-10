from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Any

from neo4j import GraphDatabase

from neo4j_aura_private_csv.cloudfront import CloudFrontCsvProvider
from neo4j_aura_private_csv.config import Settings

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_CYPHER_DIR = PROJECT_ROOT / "cypher"
DEFAULT_NODE_KINDS = ("Species", "HistoricalName", "Family", "Region")


def read_cypher(cypher_dir: Path, filename: str) -> str:
    return (cypher_dir / filename).read_text(encoding="utf-8")


def local_csv_url(csv_path: Path) -> str:
    """Return a file:/// URL relative to Neo4j's configured import directory."""
    return f"file:///{csv_path.name}"


def resolve_csv_targets(
    settings: Settings,
    data_dir: Path,
    nodes_filename: str,
    relationships_pattern: str,
    skip_upload: bool,
    provider: CloudFrontCsvProvider | None = None,
) -> tuple[str | Path, list[str | Path]]:
    """Return the node and relationship targets to load (local Paths or existing S3 keys)."""
    if settings.is_local or not skip_upload:
        nodes_path = data_dir / nodes_filename
        if not nodes_path.is_file():
            raise FileNotFoundError(f"Nodes CSV not found: {nodes_path}")
        rel_paths = sorted(data_dir.glob(relationships_pattern))
        return nodes_path, list(rel_paths)

    assert provider is not None
    nodes_key = provider.s3_key_for(nodes_filename)
    rel_keys = provider.list_s3_csv_keys(relationships_pattern)
    return nodes_key, list(rel_keys)


def get_csv_url(
    target: str | Path,
    settings: Settings,
    skip_upload: bool,
    provider: CloudFrontCsvProvider | None = None,
) -> tuple[str, str]:
    """Return (log_safe_label, csv_url) right before Neo4j executes LOAD CSV.

    Signing per file right before its query runs ensures each file gets a fresh
    expiry window even if earlier CSV loads take several minutes.
    """
    if settings.is_local:
        assert isinstance(target, Path)
        return target.name, local_csv_url(target)

    assert provider is not None
    if skip_upload:
        assert isinstance(target, str)
        return target, provider.sign_s3_key(target)

    assert isinstance(target, Path)
    key = provider.upload_csv(target)
    return key, provider.sign_s3_key(key)


def load_graph(
    session: Any,
    settings: Settings,
    cypher_dir: Path,
    nodes_target: str | Path,
    relationship_targets: list[str | Path],
    skip_upload: bool = False,
    provider: CloudFrontCsvProvider | None = None,
    min_confidence: int = 80,
    node_kinds: tuple[str, ...] = DEFAULT_NODE_KINDS,
) -> None:
    """Initialize constraints, clear the target env, and bulk-load nodes and relationships.

    Uses auto-commit session.run() calls because Cypher CALL (...) { ... } IN TRANSACTIONS
    cannot run inside an explicit transaction block.
    """
    logger.info("Ensuring constraints for env '%s'", settings.graph_env)
    session.run(read_cypher(cypher_dir, "01_init_constraints.cypher")).consume()

    logger.info("Clearing existing graph data for env '%s'", settings.graph_env)
    session.run(
        read_cypher(cypher_dir, "02_delete_env.cypher"),
        env=settings.graph_env,
        kinds=list(node_kinds),
    ).consume()

    nodes_label, nodes_url = get_csv_url(nodes_target, settings, skip_upload, provider)
    logger.info("Loading nodes from %s into env '%s'", nodes_label, settings.graph_env)
    session.run(
        read_cypher(cypher_dir, "03_load_nodes.cypher"),
        csv_url=nodes_url,
        env=settings.graph_env,
    ).consume()

    rel_cypher = read_cypher(cypher_dir, "04_load_relationships.cypher")
    for rel_target in relationship_targets:
        rel_label, rel_url = get_csv_url(rel_target, settings, skip_upload, provider)
        logger.info("Loading relationships from %s into env '%s'", rel_label, settings.graph_env)
        session.run(
            rel_cypher,
            csv_url=rel_url,
            env=settings.graph_env,
            min_confidence=min_confidence,
        ).consume()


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
            f"Replace env '{settings.graph_env}' in {settings.neo4j_uri}? (Y/n): "
        ).strip()
        if reply != "Y":
            logger.info("Aborted.")
            return 0

    provider = None if settings.is_local else CloudFrontCsvProvider(settings)
    nodes_target, relationship_targets = resolve_csv_targets(
        settings=settings,
        data_dir=args.data_dir,
        nodes_filename=args.nodes_file,
        relationships_pattern=args.relationships_pattern,
        skip_upload=args.skip_upload,
        provider=provider,
    )

    driver = GraphDatabase.driver(
        settings.neo4j_uri,
        auth=(settings.neo4j_username, settings.neo4j_password),
        max_connection_lifetime=600,
    )
    try:
        driver.verify_connectivity()
        with driver.session(database=settings.neo4j_database) as session:
            load_graph(
                session=session,
                settings=settings,
                cypher_dir=args.cypher_dir,
                nodes_target=nodes_target,
                relationship_targets=relationship_targets,
                skip_upload=args.skip_upload,
                provider=provider,
                min_confidence=args.min_confidence,
            )
    finally:
        driver.close()

    logger.info("Done loading env '%s'.", settings.graph_env)
    return 0


if __name__ == "__main__":
    sys.exit(main())
