from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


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
        graph_env = os.getenv("NEO4J_GRAPH_ENV", "local").strip().lower()
        s3_prefix = os.getenv("NEO4J_S3_PREFIX", "").strip().strip("/") or graph_env
        key_path_raw = os.getenv("NEO4J_CLOUDFRONT_PRIVATE_KEY_PATH", "").strip()
        domain_raw = os.getenv("NEO4J_CLOUDFRONT_DOMAIN", "").strip()

        return cls(
            graph_env=graph_env,
            neo4j_uri=os.getenv("NEO4J_URI", "neo4j://localhost:7687"),
            neo4j_username=os.getenv("NEO4J_USERNAME", "neo4j"),
            neo4j_password=os.getenv("NEO4J_PASSWORD", "localpassword"),
            neo4j_database=os.getenv("NEO4J_DATABASE", "neo4j"),
            aws_profile=os.getenv("AWS_PROFILE") or None,
            aws_region=os.getenv("AWS_DEFAULT_REGION", "us-east-1"),
            s3_bucket=os.getenv("NEO4J_S3_BUCKET") or None,
            s3_prefix=s3_prefix,
            cloudfront_private_key_path=Path(key_path_raw) if key_path_raw else None,
            cloudfront_public_key_id=os.getenv("NEO4J_CLOUDFRONT_PUBLIC_KEY_ID") or None,
            cloudfront_domain=domain_raw or None,
            signed_url_ttl_minutes=int(os.getenv("NEO4J_SIGNED_URL_TTL_MINUTES", "15")),
        )

    def validate_remote(self) -> None:
        missing: list[str] = []
        if not self.s3_bucket:
            missing.append("NEO4J_S3_BUCKET")
        if not self.cloudfront_private_key_path:
            missing.append("NEO4J_CLOUDFRONT_PRIVATE_KEY_PATH")
        if not self.cloudfront_public_key_id:
            missing.append("NEO4J_CLOUDFRONT_PUBLIC_KEY_ID")
        if missing:
            raise ValueError(
                f"Missing required AWS/CloudFront settings for env '{self.graph_env}': "
                f"{', '.join(missing)}"
            )
        if not self.cloudfront_private_key_path.is_file():
            raise FileNotFoundError(
                f"CloudFront private key not found at {self.cloudfront_private_key_path}. "
                "Generate an RSA keypair and upload the public key to CloudFront (see README)."
            )
