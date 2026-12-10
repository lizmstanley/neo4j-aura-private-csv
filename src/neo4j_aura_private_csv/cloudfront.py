from __future__ import annotations

import datetime
import fnmatch
import logging
from pathlib import Path
from typing import Any

import boto3
from botocore.signers import CloudFrontSigner
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from neo4j_aura_private_csv.config import Settings

logger = logging.getLogger(__name__)


class CloudFrontCsvProvider:
    """Uploads CSVs to a private S3 bucket and signs short-lived CloudFront URLs."""

    def __init__(
        self,
        settings: Settings,
        s3_client: Any | None = None,
        cloudfront_client: Any | None = None,
    ) -> None:
        settings.validate_remote()
        self._settings = settings

        session = boto3.Session(
            profile_name=settings.aws_profile,
            region_name=settings.aws_region,
        )
        self._s3 = s3_client or session.client("s3")
        self._cf = cloudfront_client or session.client("cloudfront")
        self._private_key = self._load_private_key(settings.cloudfront_private_key_path)
        self._distribution_domain: str | None = (
            self._normalize_domain(settings.cloudfront_domain)
            if settings.cloudfront_domain
            else None
        )

    @staticmethod
    def _load_private_key(path: Path | None) -> rsa.RSAPrivateKey:
        assert path is not None
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise TypeError(f"Expected an RSA private key at {path}, got {type(key).__name__}")
        return key

    @staticmethod
    def _normalize_domain(domain: str) -> str:
        stripped = domain.rstrip("/")
        if stripped.startswith(("https://", "http://")):
            return stripped
        return f"https://{stripped}"

    def _rsa_signer(self, message: bytes) -> bytes:
        # CloudFront signed URLs require RSA PKCS#1 v1.5 with SHA-1.
        return self._private_key.sign(message, padding.PKCS1v15(), hashes.SHA1())

    def get_distribution_domain(self) -> str:
        if self._distribution_domain is not None:
            return self._distribution_domain

        assert self._settings.s3_bucket is not None
        bucket_prefix = f"{self._settings.s3_bucket}.s3."
        paginator = self._cf.get_paginator("list_distributions")
        for page in paginator.paginate():
            dist_list = page.get("DistributionList", {})
            for dist in dist_list.get("Items", []):
                for origin in dist.get("Origins", {}).get("Items", []):
                    origin_domain = origin.get("DomainName", "")
                    if origin_domain.startswith(bucket_prefix) or origin_domain == (
                        f"{self._settings.s3_bucket}.s3.amazonaws.com"
                    ):
                        self._distribution_domain = self._normalize_domain(dist["DomainName"])
                        logger.info(
                            "Resolved CloudFront distribution %s for bucket %s",
                            dist["DomainName"],
                            self._settings.s3_bucket,
                        )
                        return self._distribution_domain

        raise RuntimeError(
            f"No CloudFront distribution found with S3 bucket origin '{self._settings.s3_bucket}'. "
            "Verify the distribution origin or set NEO4J_CLOUDFRONT_DOMAIN explicitly."
        )

    def s3_key_for(self, filename: str) -> str:
        clean_name = Path(filename).name
        return f"{self._settings.s3_prefix}/{clean_name}"

    def upload_csv(self, local_path: Path) -> str:
        if not local_path.is_file():
            raise FileNotFoundError(f"CSV file not found: {local_path}")
        assert self._settings.s3_bucket is not None
        key = self.s3_key_for(local_path.name)
        logger.info("Uploading %s to s3://%s/%s", local_path.name, self._settings.s3_bucket, key)
        self._s3.upload_file(str(local_path), self._settings.s3_bucket, key)
        return key

    def list_s3_csv_keys(self, filename_pattern: str) -> list[str]:
        assert self._settings.s3_bucket is not None
        prefix = f"{self._settings.s3_prefix}/"
        paginator = self._s3.get_paginator("list_objects_v2")
        matches: list[str] = []
        for page in paginator.paginate(Bucket=self._settings.s3_bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                basename = Path(key).name
                if fnmatch.fnmatch(basename, filename_pattern):
                    matches.append(key)
        return sorted(matches)

    def sign_s3_key(self, s3_key: str) -> str:
        assert self._settings.cloudfront_public_key_id is not None
        base_url = f"{self.get_distribution_domain()}/{s3_key.lstrip('/')}"
        expires_at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
            minutes=self._settings.signed_url_ttl_minutes
        )
        signer = CloudFrontSigner(self._settings.cloudfront_public_key_id, self._rsa_signer)
        # Do not log the returned URL; it carries a live signature until expires_at.
        logger.info(
            "Signed CloudFront URL for %s (valid for %d minutes)",
            s3_key,
            self._settings.signed_url_ttl_minutes,
        )
        return signer.generate_presigned_url(base_url, date_less_than=expires_at)

    def upload_and_sign(self, local_path: Path) -> str:
        key = self.upload_csv(local_path)
        return self.sign_s3_key(key)
