"""Minimal HTTP proxy that verifies CloudFront canned-policy RSA-SHA1 signed URLs
and fetches objects from a local S3 endpoint (for example, Moto).

Used only by the optional `local-aws` Docker Compose profile to test the signed-URL
flow end-to-end against local Neo4j without an AWS account.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, unquote, urlparse

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


class S3ProxyClientProtocol(Protocol):
    def head_bucket(self, **kwargs: Any) -> dict[str, Any]: ...
    def create_bucket(self, **kwargs: Any) -> dict[str, Any]: ...
    def get_object(self, **kwargs: Any) -> dict[str, Any]: ...


def decode_cloudfront_b64(encoded: str) -> bytes:
    """Decode CloudFront's URL-safe base64 alphabet (- -> +, _ -> =, ~ -> /)."""
    standard = encoded.replace("-", "+").replace("_", "=").replace("~", "/")
    return base64.b64decode(standard)


def verify_canned_signed_url(
    full_url: str,
    public_key: rsa.RSAPublicKey,
    expected_key_pair_id: str,
    now: float | None = None,
) -> tuple[bool, str]:
    """Verify CloudFront canned-policy query params (Expires, Signature, Key-Pair-Id)."""
    parsed = urlparse(full_url)
    params = parse_qs(parsed.query)

    key_pair_id = params.get("Key-Pair-Id", [None])[0]
    expires_raw = params.get("Expires", [None])[0]
    signature_raw = params.get("Signature", [None])[0]

    if not key_pair_id or not expires_raw or not signature_raw:
        return False, "Missing CloudFront signature query parameters"
    if key_pair_id != expected_key_pair_id:
        return False, "Unknown Key-Pair-Id"

    try:
        expires = int(expires_raw)
    except ValueError:
        return False, "Invalid Expires timestamp"

    current_time = time.time() if now is None else now
    if expires <= current_time:
        return False, "Signed URL has expired"

    resource_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    policy = json.dumps(
        {
            "Statement": [
                {
                    "Resource": resource_url,
                    "Condition": {"DateLessThan": {"AWS:EpochTime": expires}},
                }
            ]
        },
        separators=(",", ":"),
    ).encode("utf-8")

    try:
        signature_bytes = decode_cloudfront_b64(signature_raw)
        # CloudFront canned signed URLs require RSA PKCS#1 v1.5 with SHA-1.
        public_key.verify(signature_bytes, policy, padding.PKCS1v15(), hashes.SHA1())  # noqa: S303
    except (InvalidSignature, ValueError):
        return False, "Invalid signature"

    return True, "OK"


def load_public_key(path: Path) -> rsa.RSAPublicKey:
    key = serialization.load_pem_public_key(path.read_bytes())
    if not isinstance(key, rsa.RSAPublicKey):
        raise TypeError(f"Expected RSA public key at {path}, got {type(key).__name__}")
    return key


def make_handler(
    public_key: rsa.RSAPublicKey,
    expected_key_pair_id: str,
    s3_client: S3ProxyClientProtocol,
    bucket: str,
    public_origin: str | None = None,
    public_scheme: str = "http",
) -> type[BaseHTTPRequestHandler]:
    class CloudFrontProxyHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            host = self.headers.get("Host", "localhost:8080")
            origin = public_origin or f"{public_scheme}://{host}"
            full_url = f"{origin.rstrip('/')}{self.path}"

            ok, reason = verify_canned_signed_url(full_url, public_key, expected_key_pair_id)
            if not ok:
                logger.warning("Rejected %s: %s", urlparse(self.path).path, reason)
                self.send_response(403)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(f"Forbidden: {reason}\n".encode())
                return

            s3_key = unquote(urlparse(self.path).path.lstrip("/"))
            try:
                obj = s3_client.get_object(Bucket=bucket, Key=s3_key)
                with contextlib.closing(obj["Body"]) as stream:
                    body: bytes = stream.read()
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                status = 404 if code in ("NoSuchKey", "404") else 502
                self.send_response(status)
                self.end_headers()
                self.wfile.write(f"S3 error: {code}\n".encode())
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            logger.info("Served verified signed request for s3://%s/%s", bucket, s3_key)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Avoid printing query strings (which include signed URL signatures).
            pass

    return CloudFrontProxyHandler


def ensure_bucket(
    s3_client: S3ProxyClientProtocol,
    bucket: str,
    region: str = "us-east-1",
    retries: int = 15,
) -> None:
    """Create the private S3 bucket in the local S3 emulator if it does not exist."""
    for attempt in range(retries):
        try:
            s3_client.head_bucket(Bucket=bucket)
            return
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("404", "NoSuchBucket"):
                create_kwargs: dict[str, Any] = {"Bucket": bucket}
                if region != "us-east-1":
                    create_kwargs["CreateBucketConfiguration"] = {"LocationConstraint": region}
                s3_client.create_bucket(**create_kwargs)
                logger.info("Created local S3 bucket '%s' (%s)", bucket, region)
                return
            raise
        except (BotoCoreError, OSError):
            if attempt == retries - 1:
                raise
            time.sleep(1)


def main() -> None:
    port = int(os.getenv("CF_PROXY_PORT", "8080"))
    bucket = os.environ["NEO4J_S3_BUCKET"]
    key_pair_id = os.environ["NEO4J_CLOUDFRONT_PUBLIC_KEY_ID"]
    public_key_path = Path(os.environ["CF_PUBLIC_KEY_PATH"])
    s3_endpoint = os.environ["S3_ENDPOINT_URL"]
    region = os.getenv("AWS_DEFAULT_REGION", "").strip() or "us-east-1"

    public_key = load_public_key(public_key_path)
    s3: S3ProxyClientProtocol = boto3.client(
        "s3",
        endpoint_url=s3_endpoint,
        region_name=region,
        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID", "test"),
        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY", "test"),
    )
    ensure_bucket(s3, bucket, region=region)

    public_origin = os.getenv("CF_PUBLIC_ORIGIN") or None
    handler = make_handler(public_key, key_pair_id, s3, bucket, public_origin=public_origin)
    # Bind all interfaces inside the Docker container so Neo4j on the compose network can reach it.
    with ThreadingHTTPServer(("0.0.0.0", port), handler) as server:  # noqa: S104
        logger.info("Local CloudFront proxy listening on :%d for bucket '%s'", port, bucket)
        server.serve_forever()


if __name__ == "__main__":
    main()
