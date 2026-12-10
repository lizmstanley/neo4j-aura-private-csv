from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock

from neo4j_aura_private_csv.config import Settings
from neo4j_aura_private_csv.loader import (
    DEFAULT_CYPHER_DIR,
    DEFAULT_DATA_DIR,
    load_graph,
    resolve_csv_targets,
)


def _local_settings() -> Settings:
    return Settings(
        graph_env="local",
        neo4j_uri="neo4j://localhost:7687",
        neo4j_username="neo4j",
        neo4j_password="localpassword",
        neo4j_database="neo4j",
        aws_profile=None,
        aws_region="us-east-1",
        s3_bucket=None,
        s3_prefix="local",
        cloudfront_private_key_path=None,
        cloudfront_public_key_id=None,
        cloudfront_domain=None,
        signed_url_ttl_minutes=15,
    )


def _remote_settings(tmp_path: Path) -> Settings:
    key = tmp_path / "key.pem"
    key.write_text("placeholder", encoding="utf-8")
    return Settings(
        graph_env="staging",
        neo4j_uri="neo4j+s://example.databases.neo4j.io",
        neo4j_username="neo4j",
        neo4j_password="secret",
        neo4j_database="neo4j",
        aws_profile=None,
        aws_region="us-east-1",
        s3_bucket="my-graph-csvs",
        s3_prefix="staging",
        cloudfront_private_key_path=key,
        cloudfront_public_key_id="KEXAMPLE12345",
        cloudfront_domain="d111111abcdef8.cloudfront.net",
        signed_url_ttl_minutes=15,
    )


def test_local_load_uses_file_urls_as_cypher_parameters() -> None:
    settings = _local_settings()
    nodes_target, rel_targets = resolve_csv_targets(
        settings=settings,
        data_dir=DEFAULT_DATA_DIR,
        nodes_filename="bird_nodes.csv",
        relationships_pattern="relationships_*.csv",
        skip_upload=False,
    )

    session = MagicMock()
    load_graph(
        session=session,
        settings=settings,
        cypher_dir=DEFAULT_CYPHER_DIR,
        nodes_target=nodes_target,
        relationship_targets=rel_targets,
        min_confidence=85,
    )

    # 1 constraint + 1 delete + 1 nodes load + 2 relationship CSV loads
    assert session.run.call_count == 5

    nodes_call = session.run.call_args_list[2]
    assert "FROM $csv_url AS row" in nodes_call.args[0]
    assert nodes_call.kwargs == {"csv_url": "file:///bird_nodes.csv", "env": "local"}

    rel_calls = session.run.call_args_list[3:]
    assert [c.kwargs["csv_url"] for c in rel_calls] == [
        "file:///relationships_habitat.csv",
        "file:///relationships_taxonomy.csv",
    ]
    assert all(c.kwargs["min_confidence"] == 85 for c in rel_calls)


def test_remote_skip_upload_signs_existing_s3_keys_without_logging_signature(
    tmp_path: Path, caplog
) -> None:
    settings = _remote_settings(tmp_path)
    provider = MagicMock()
    provider.s3_key_for.side_effect = lambda name: f"staging/{name}"
    provider.list_s3_csv_keys.return_value = ["staging/relationships_taxonomy.csv"]
    provider.sign_s3_key.side_effect = (
        lambda key: f"https://d111111abcdef8.cloudfront.net/{key}?Signature=SUPER_SECRET_SIG"
    )

    nodes_target, rel_targets = resolve_csv_targets(
        settings=settings,
        data_dir=DEFAULT_DATA_DIR,
        nodes_filename="bird_nodes.csv",
        relationships_pattern="relationships_*.csv",
        skip_upload=True,
        provider=provider,
    )

    session = MagicMock()
    with caplog.at_level(logging.INFO):
        load_graph(
            session=session,
            settings=settings,
            cypher_dir=DEFAULT_CYPHER_DIR,
            nodes_target=nodes_target,
            relationship_targets=rel_targets,
            skip_upload=True,
            provider=provider,
        )

    provider.upload_csv.assert_not_called()
    assert provider.sign_s3_key.call_count == 2
    assert "SUPER_SECRET_SIG" not in caplog.text

    nodes_call = session.run.call_args_list[2]
    assert nodes_call.kwargs["csv_url"].startswith(
        "https://d111111abcdef8.cloudfront.net/staging/bird_nodes.csv?Signature="
    )
    assert nodes_call.kwargs["env"] == "staging"
