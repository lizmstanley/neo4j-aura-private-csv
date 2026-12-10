from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from neo4j_aura_private_csv.cloudfront import CloudFrontCsvProvider
from neo4j_aura_private_csv.config import Settings


def _write_rsa_key(path: Path) -> Path:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path.write_bytes(pem)
    return path


def _make_settings(key_path: Path, cloudfront_domain: str | None = None) -> Settings:
    return Settings(
        graph_env="prod",
        neo4j_uri="neo4j+s://example.databases.neo4j.io",
        neo4j_username="neo4j",
        neo4j_password="secret",
        neo4j_database="neo4j",
        aws_profile=None,
        aws_region="us-east-1",
        s3_bucket="my-graph-csvs",
        s3_prefix="prod",
        cloudfront_private_key_path=key_path,
        cloudfront_public_key_id="KEXAMPLE12345",
        cloudfront_domain=cloudfront_domain,
        signed_url_ttl_minutes=15,
    )


def _mock_cf_client(items: list[dict]) -> MagicMock:
    paginator = MagicMock()
    paginator.paginate.return_value = [{"DistributionList": {"Items": items}}]
    cf = MagicMock()
    cf.get_paginator.return_value = paginator
    return cf


def test_signs_cloudfront_url_with_explicit_domain(tmp_path: Path) -> None:
    key_path = _write_rsa_key(tmp_path / "cf-private.pem")
    csv_path = tmp_path / "bird_nodes.csv"
    csv_path.write_text("id,kind,name\nsp-cajay,Species,Canada Jay\n", encoding="utf-8")

    s3 = MagicMock()
    cf = MagicMock()
    provider = CloudFrontCsvProvider(
        _make_settings(key_path, cloudfront_domain="d111111abcdef8.cloudfront.net"),
        s3_client=s3,
        cloudfront_client=cf,
    )

    signed_url = provider.upload_and_sign(csv_path)

    s3.upload_file.assert_called_once_with(str(csv_path), "my-graph-csvs", "prod/bird_nodes.csv")
    cf.get_paginator.assert_not_called()

    parsed = urlparse(signed_url)
    params = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "d111111abcdef8.cloudfront.net"
    assert parsed.path == "/prod/bird_nodes.csv"
    assert params["Key-Pair-Id"] == ["KEXAMPLE12345"]
    assert "Expires" in params
    assert "Signature" in params


def test_discovers_cloudfront_distribution_without_prefix_collision(tmp_path: Path) -> None:
    key_path = _write_rsa_key(tmp_path / "cf-private.pem")
    cf = _mock_cf_client(
        [
            {
                "DomainName": "d-wrong.cloudfront.net",
                "Origins": {
                    "Items": [{"DomainName": "my-graph-csvs-backup.s3.us-east-1.amazonaws.com"}]
                },
            },
            {
                "DomainName": "d-right.cloudfront.net",
                "Origins": {
                    "Items": [{"DomainName": "my-graph-csvs.s3.us-east-1.amazonaws.com"}]
                },
            },
        ]
    )

    provider = CloudFrontCsvProvider(
        _make_settings(key_path, cloudfront_domain=None),
        s3_client=MagicMock(),
        cloudfront_client=cf,
    )

    assert provider.get_distribution_domain() == "https://d-right.cloudfront.net"
    # Second call uses cached value instead of hitting CloudFront again.
    assert provider.get_distribution_domain() == "https://d-right.cloudfront.net"
    assert cf.get_paginator.call_count == 1


def test_list_s3_csv_keys_filters_by_pattern(tmp_path: Path) -> None:
    key_path = _write_rsa_key(tmp_path / "cf-private.pem")
    paginator = MagicMock()
    paginator.paginate.return_value = [
        {
            "Contents": [
                {"Key": "prod/bird_nodes.csv"},
                {"Key": "prod/relationships_taxonomy.csv"},
                {"Key": "prod/relationships_habitat.csv"},
                {"Key": "prod/notes.txt"},
            ]
        }
    ]
    s3 = MagicMock()
    s3.get_paginator.return_value = paginator

    provider = CloudFrontCsvProvider(
        _make_settings(key_path, cloudfront_domain="d111111abcdef8.cloudfront.net"),
        s3_client=s3,
        cloudfront_client=MagicMock(),
    )

    keys = provider.list_s3_csv_keys("relationships_*.csv")
    assert keys == ["prod/relationships_habitat.csv", "prod/relationships_taxonomy.csv"]


def test_missing_private_key_raises_clear_error(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path / "does-not-exist.pem")
    with pytest.raises(FileNotFoundError, match="CloudFront private key not found"):
        CloudFrontCsvProvider(settings, s3_client=MagicMock(), cloudfront_client=MagicMock())
