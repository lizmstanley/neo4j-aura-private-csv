from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from neo4j.exceptions import ClientError as Neo4jClientError

from neo4j_aura_private_csv.config import Settings
from neo4j_aura_private_csv.loader import (
    ALLOWED_NODE_KINDS,
    ALLOWED_RELATIONSHIPS,
    DEFAULT_CYPHER_DIR,
    DEFAULT_DATA_DIR,
    GraphLoadError,
    load_graph,
    prepare_csv_sources,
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


def _mock_session() -> MagicMock:
    session = MagicMock()
    summary = MagicMock()
    summary.counters.nodes_created = 21
    summary.counters.nodes_deleted = 0
    summary.counters.relationships_created = 10
    session.run.return_value.consume.return_value = summary
    return session


def test_local_load_uses_file_urls_and_passes_allowlists() -> None:
    settings = _local_settings()
    nodes_source, rel_sources = prepare_csv_sources(
        settings=settings,
        data_dir=DEFAULT_DATA_DIR,
        nodes_filename="bird_nodes.csv",
        relationships_pattern="relationships_*.csv",
        skip_upload=False,
    )

    session = _mock_session()
    load_graph(
        session=session,
        settings=settings,
        cypher_dir=DEFAULT_CYPHER_DIR,
        nodes_source=nodes_source,
        relationship_sources=rel_sources,
        min_confidence=85,
    )

    # 1 constraint + 1 delete + 1 nodes load + 2 relationship CSV loads
    assert session.run.call_count == 5

    nodes_call = session.run.call_args_list[2]
    assert "FROM $csv_url AS row" in nodes_call.args[0]
    assert nodes_call.kwargs == {
        "csv_url": "file:///bird_nodes.csv",
        "env": "local",
        "allowed_kinds": list(ALLOWED_NODE_KINDS),
    }

    rel_calls = session.run.call_args_list[3:]
    assert [c.kwargs["csv_url"] for c in rel_calls] == [
        "file:///relationships_habitat.csv",
        "file:///relationships_taxonomy.csv",
    ]
    assert all(c.kwargs["min_confidence"] == 85 for c in rel_calls)
    assert all(
        c.kwargs["allowed_relationships"] == list(ALLOWED_RELATIONSHIPS) for c in rel_calls
    )


def test_remote_upload_happens_before_delete_and_signs_uploaded_keys(tmp_path: Path) -> None:
    settings = _remote_settings(tmp_path)
    provider = MagicMock()
    provider.upload_csv.side_effect = lambda p: f"staging/{p.name}"
    provider.sign_s3_key.side_effect = (
        lambda key: f"https://d111111abcdef8.cloudfront.net/{key}?Signature=LIVE_SIG"
    )

    nodes_source, rel_sources = prepare_csv_sources(
        settings=settings,
        data_dir=DEFAULT_DATA_DIR,
        nodes_filename="bird_nodes.csv",
        relationships_pattern="relationships_*.csv",
        skip_upload=False,
        provider=provider,
    )

    # CloudFront domain resolved and all 3 CSVs uploaded before load_graph ever runs delete.
    provider.get_distribution_domain.assert_called_once_with()
    assert provider.upload_csv.call_count == 3
    assert provider.sign_s3_key.call_count == 0
    assert nodes_source == "staging/bird_nodes.csv"
    assert rel_sources == [
        "staging/relationships_habitat.csv",
        "staging/relationships_taxonomy.csv",
    ]

    session = _mock_session()
    load_graph(
        session=session,
        settings=settings,
        cypher_dir=DEFAULT_CYPHER_DIR,
        nodes_source=nodes_source,
        relationship_sources=rel_sources,
        provider=provider,
    )

    assert provider.sign_s3_key.call_count == 3
    signed_keys = [c.args[0] for c in provider.sign_s3_key.call_args_list]
    assert signed_keys == [
        "staging/bird_nodes.csv",
        "staging/relationships_habitat.csv",
        "staging/relationships_taxonomy.csv",
    ]


def test_remote_skip_upload_verifies_nodes_object_and_hides_signature_in_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _remote_settings(tmp_path)
    provider = MagicMock()
    provider.s3_key_for.side_effect = lambda name: f"staging/{name}"
    provider.list_s3_csv_keys.return_value = ["staging/relationships_taxonomy.csv"]
    provider.sign_s3_key.side_effect = (
        lambda key: f"https://d111111abcdef8.cloudfront.net/{key}?Signature=SUPER_SECRET_SIG"
    )

    nodes_source, rel_sources = prepare_csv_sources(
        settings=settings,
        data_dir=DEFAULT_DATA_DIR,
        nodes_filename="bird_nodes.csv",
        relationships_pattern="relationships_*.csv",
        skip_upload=True,
        provider=provider,
    )

    provider.ensure_object_exists.assert_called_once_with("staging/bird_nodes.csv")
    provider.upload_csv.assert_not_called()

    session = _mock_session()
    with caplog.at_level(logging.INFO):
        load_graph(
            session=session,
            settings=settings,
            cypher_dir=DEFAULT_CYPHER_DIR,
            nodes_source=nodes_source,
            relationship_sources=rel_sources,
            provider=provider,
        )

    assert provider.sign_s3_key.call_count == 2
    assert "SUPER_SECRET_SIG" not in caplog.text


def test_zero_matching_relationships_fails_before_delete(tmp_path: Path) -> None:
    settings = _remote_settings(tmp_path)
    provider = MagicMock()
    provider.s3_key_for.return_value = "staging/bird_nodes.csv"
    provider.list_s3_csv_keys.return_value = []

    with pytest.raises(FileNotFoundError, match="No S3 relationship CSVs matching"):
        prepare_csv_sources(
            settings=settings,
            data_dir=DEFAULT_DATA_DIR,
            nodes_filename="bird_nodes.csv",
            relationships_pattern="relationships_*.csv",
            skip_upload=True,
            provider=provider,
        )


def test_neo4j_error_redacts_signed_url_from_exception(tmp_path: Path) -> None:
    settings = _remote_settings(tmp_path)
    provider = MagicMock()
    provider.sign_s3_key.return_value = (
        "https://d111111abcdef8.cloudfront.net/staging/bird_nodes.csv?Signature=SUPER_SECRET_SIG"
    )

    session = _mock_session()
    leaked_error = Neo4jClientError._hydrate_neo4j(
        code="Neo.ClientError.Statement.ExternalResourceFailed",
        message=(
            "Couldn't load the external resource at: "
            "https://d111111abcdef8.cloudfront.net/staging/bird_nodes.csv?Signature=SUPER_SECRET_SIG"
        ),
    )

    default_result: MagicMock = session.run.return_value

    def run_side_effect(query: str, **kwargs: object) -> MagicMock:
        if "03_load" in query or "allowed_kinds" in kwargs:
            raise leaked_error
        return default_result

    session.run.side_effect = run_side_effect

    with pytest.raises(GraphLoadError) as exc_info:
        load_graph(
            session=session,
            settings=settings,
            cypher_dir=DEFAULT_CYPHER_DIR,
            nodes_source="staging/bird_nodes.csv",
            relationship_sources=["staging/relationships_taxonomy.csv"],
            provider=provider,
        )

    assert "staging/bird_nodes.csv" in str(exc_info.value)
    assert "ExternalResourceFailed" in str(exc_info.value)
    assert "SUPER_SECRET_SIG" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
