from __future__ import annotations

import datetime
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from botocore.exceptions import ClientError
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from neo4j_aura_private_csv.cloudfront import CloudFrontCsvProvider
from neo4j_aura_private_csv.config import Settings

PROXY_PATH = Path(__file__).resolve().parents[1] / "local_aws" / "cf_proxy.py"
_spec = importlib.util.spec_from_file_location("cf_proxy", PROXY_PATH)
assert _spec is not None and _spec.loader is not None
cf_proxy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cf_proxy)


def _generate_keypair(tmp_path: Path) -> tuple[Path, rsa.RSAPublicKey]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_path = tmp_path / "private.pem"
    priv_path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return priv_path, private_key.public_key()


def _sign_test_url(
    priv_path: Path, s3_key: str = "dev/bird_nodes.csv", key_id: str = "KLOCALTEST123"
) -> str:
    settings = Settings(
        graph_env="dev",
        neo4j_uri="neo4j://localhost:7687",
        neo4j_username="neo4j",
        neo4j_password="localpassword",
        neo4j_database="neo4j",
        aws_profile=None,
        aws_region="us-east-1",
        s3_bucket="local-neo4j-csv-bucket",
        s3_prefix="dev",
        cloudfront_private_key_path=priv_path,
        cloudfront_public_key_id=key_id,
        cloudfront_domain="http://cf-proxy:8080",
        signed_url_ttl_minutes=15,
    )
    provider = CloudFrontCsvProvider(settings, s3_client=MagicMock(), cloudfront_client=MagicMock())
    return provider.sign_s3_key(s3_key)


def test_verifies_real_cloudfront_signed_url(tmp_path: Path) -> None:
    priv_path, public_key = _generate_keypair(tmp_path)
    signed_url = _sign_test_url(priv_path, s3_key="dev/bird nodes.csv")

    ok, reason = cf_proxy.verify_canned_signed_url(signed_url, public_key, "KLOCALTEST123")
    assert ok is True
    assert reason == "OK"


def test_rejects_unsigned_url(tmp_path: Path) -> None:
    _, public_key = _generate_keypair(tmp_path)
    ok, reason = cf_proxy.verify_canned_signed_url(
        "http://cf-proxy:8080/dev/bird_nodes.csv", public_key, "KLOCALTEST123"
    )
    assert ok is False
    assert "Missing" in reason


def test_rejects_tampered_path(tmp_path: Path) -> None:
    priv_path, public_key = _generate_keypair(tmp_path)
    signed_url = _sign_test_url(priv_path)
    tampered = signed_url.replace("bird_nodes.csv", "other_secret.csv")

    ok, reason = cf_proxy.verify_canned_signed_url(tampered, public_key, "KLOCALTEST123")
    assert ok is False
    assert "Invalid signature" in reason


def test_rejects_tampered_signature(tmp_path: Path) -> None:
    priv_path, public_key = _generate_keypair(tmp_path)
    signed_url = _sign_test_url(priv_path)
    parsed = urlparse(signed_url)
    params = parse_qs(parsed.query)
    orig_sig = params["Signature"][0]
    flipped = ("B" if orig_sig[0] != "B" else "C") + orig_sig[1:]
    tampered_query = urlencode(
        {
            "Expires": params["Expires"][0],
            "Signature": flipped,
            "Key-Pair-Id": params["Key-Pair-Id"][0],
        }
    )
    tampered_url = urlunparse(parsed._replace(query=tampered_query))

    ok, reason = cf_proxy.verify_canned_signed_url(tampered_url, public_key, "KLOCALTEST123")
    assert ok is False
    assert "Invalid signature" in reason


def test_rejects_expired_url(tmp_path: Path) -> None:
    priv_path, public_key = _generate_keypair(tmp_path)
    signed_url = _sign_test_url(priv_path)
    far_future = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)).timestamp()

    ok, reason = cf_proxy.verify_canned_signed_url(
        signed_url, public_key, "KLOCALTEST123", now=far_future
    )
    assert ok is False
    assert "expired" in reason


def test_ensure_bucket_passes_location_constraint_for_non_us_east_1() -> None:
    s3 = MagicMock()
    s3.head_bucket.side_effect = ClientError(
        {"Error": {"Code": "404", "Message": "Not Found"}}, "HeadBucket"
    )

    cf_proxy.ensure_bucket(s3, "eu-bucket", region="eu-west-1", retries=1)

    s3.create_bucket.assert_called_once_with(
        Bucket="eu-bucket",
        CreateBucketConfiguration={"LocationConstraint": "eu-west-1"},
    )
