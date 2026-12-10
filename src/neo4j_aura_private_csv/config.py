from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class RemoteConfig:
    aws_profile: str | None
    aws_region: str
    s3_bucket: str
    s3_prefix: str
    cloudfront_private_key_path: Path
    cloudfront_public_key_id: str
    cloudfront_domain: str | None
    signed_url_ttl_minutes: int


@dataclass(frozen=True)
class Settings:
    graph_env: str
    neo4j_uri: str
    neo4j_username: str
    neo4j_password: str
    neo4j_database: str
    aws_profile: str | None
    aws_region: str
    s3_bucket: str | None
    s3_prefix: str
    cloudfront_private_key_path: Path | None
    cloudfront_public_key_id: str | None
    cloudfront_domain: str | None
    signed_url_ttl_minutes: int

    @property
    def is_local(self) -> bool:
        return self.graph_env == "local"

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Settings:
        load_dotenv(dotenv_path=env_file, override=False)

        # A blank AWS_PROFILE="" in .env causes botocore to raise ProfileNotFound
        # even when boto3.Session(profile_name=None) is called.
        if "AWS_PROFILE" in os.environ and not os.environ["AWS_PROFILE"].strip():
            os.environ.pop("AWS_PROFILE", None)

        graph_env = os.getenv("NEO4J_GRAPH_ENV", "local").strip().lower()
        if not graph_env:
            raise ValueError("NEO4J_GRAPH_ENV must not be empty.")

        ttl_raw = os.getenv("NEO4J_SIGNED_URL_TTL_MINUTES", "15").strip()
        try:
            ttl_minutes = int(ttl_raw)
        except ValueError as err:
            raise ValueError(
                f"NEO4J_SIGNED_URL_TTL_MINUTES must be a positive integer, got {ttl_raw!r}."
            ) from err
        if ttl_minutes <= 0:
            raise ValueError(
                f"NEO4J_SIGNED_URL_TTL_MINUTES must be greater than 0, got {ttl_minutes}."
            )

        s3_prefix = os.getenv("NEO4J_S3_PREFIX", "").strip().strip("/") or graph_env
        key_path_raw = os.getenv("NEO4J_CLOUDFRONT_PRIVATE_KEY_PATH", "").strip()
        domain_raw = os.getenv("NEO4J_CLOUDFRONT_DOMAIN", "").strip()

        return cls(
            graph_env=graph_env,
            neo4j_uri=os.getenv("NEO4J_URI", "neo4j://localhost:7687"),
            neo4j_username=os.getenv("NEO4J_USERNAME", "neo4j"),
            neo4j_password=os.getenv("NEO4J_PASSWORD", "localpassword"),
            neo4j_database=os.getenv("NEO4J_DATABASE", "").strip() or "neo4j",
            aws_profile=os.getenv("AWS_PROFILE", "").strip() or None,
            aws_region=os.getenv("AWS_DEFAULT_REGION", "").strip() or "us-east-1",
            s3_bucket=os.getenv("NEO4J_S3_BUCKET") or None,
            s3_prefix=s3_prefix,
            cloudfront_private_key_path=Path(key_path_raw) if key_path_raw else None,
            cloudfront_public_key_id=os.getenv("NEO4J_CLOUDFRONT_PUBLIC_KEY_ID") or None,
            cloudfront_domain=domain_raw or None,
            signed_url_ttl_minutes=ttl_minutes,
        )

    def require_remote(self) -> RemoteConfig:
        bucket = self.s3_bucket
        key_path = self.cloudfront_private_key_path
        key_id = self.cloudfront_public_key_id
        missing: list[str] = []
        if not bucket:
            missing.append("NEO4J_S3_BUCKET")
        if not key_path:
            missing.append("NEO4J_CLOUDFRONT_PRIVATE_KEY_PATH")
        if not key_id:
            missing.append("NEO4J_CLOUDFRONT_PUBLIC_KEY_ID")
        if missing or bucket is None or key_path is None or key_id is None:
            raise ValueError(
                f"Missing required AWS/CloudFront settings for env '{self.graph_env}': "
                f"{', '.join(missing)}"
            )
        if self.signed_url_ttl_minutes <= 0:
            raise ValueError(
                f"NEO4J_SIGNED_URL_TTL_MINUTES must be greater than 0, "
                f"got {self.signed_url_ttl_minutes}."
            )
        if not key_path.is_file():
            raise FileNotFoundError(
                f"CloudFront private key not found at {key_path}. "
                "Generate an RSA keypair and upload the public key to CloudFront (see README)."
            )
        return RemoteConfig(
            aws_profile=self.aws_profile,
            aws_region=self.aws_region,
            s3_bucket=bucket,
            s3_prefix=self.s3_prefix,
            cloudfront_private_key_path=key_path,
            cloudfront_public_key_id=key_id,
            cloudfront_domain=self.cloudfront_domain,
            signed_url_ttl_minutes=self.signed_url_ttl_minutes,
        )
