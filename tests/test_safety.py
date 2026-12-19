"""Tests for SSRF protection, allowlist, cloud metadata block, DNS pinning, redirects, and ownership."""

from __future__ import annotations

import pytest

from miniload.config import Settings
from miniload.safety import (
    SafetyError,
    rewrite_url_with_pinned_ip,
    validate_redirect_hop,
    validate_url,
    verify_ownership_token,
)


def test_blocks_cloud_metadata_even_if_allowlisted():
    with pytest.raises(SafetyError, match="metadata"):
        validate_url("http://169.254.169.254/latest/meta-data/", allowed_hosts=["169.254.169.254"])

    with pytest.raises(SafetyError, match="metadata"):
        validate_url(
            "http://metadata.google.internal/computeMetadata/v1/",
            allowed_hosts=["metadata.google.internal"],
        )


def test_blocks_private_ips_unless_explicitly_allowlisted():
    fake_private_dns = lambda host, port: ["10.0.0.5"]
    with pytest.raises(SafetyError, match="private/local"):
        validate_url("http://internal.corp/api", allowed_hosts=["localhost"], resolver=fake_private_dns)

    # Explicitly allowlisted passes and pins IP
    res = validate_url("http://internal.corp/api", allowed_hosts=["internal.corp"], resolver=fake_private_dns)
    assert res.pinned_ip == "10.0.0.5"


def test_blocks_unlisted_public_hosts():
    fake_public_dns = lambda host, port: ["93.184.216.34"]
    with pytest.raises(SafetyError, match="MINILOAD_ALLOWED_HOSTS"):
        validate_url("https://example.com/", allowed_hosts=["127.0.0.1"], resolver=fake_public_dns)


def test_blocks_dns_rebinding_mixed_results():
    # If DNS returns one safe IP and one metadata IP, reject the entire target.
    mixed_dns = lambda host, port: ["127.0.0.1", "169.254.169.254"]
    with pytest.raises(SafetyError, match="metadata"):
        validate_url("http://rebind.local/", allowed_hosts=["rebind.local"], resolver=mixed_dns)


def test_rewrite_url_with_pinned_ip_preserves_port_and_path():
    out = rewrite_url_with_pinned_ip("http://target:8080/fast?a=1", "127.0.0.1")
    assert out == "http://127.0.0.1:8080/fast?a=1"


def test_redirect_hop_blocks_ssrf_destination():
    with pytest.raises(SafetyError, match="metadata"):
        validate_redirect_hop(
            "http://127.0.0.1:8080/redirect-test",
            "http://169.254.169.254/latest/meta-data/",
            allowed_hosts=["127.0.0.1"],
        )


def test_rejects_bad_schemes_and_embedded_credentials():
    with pytest.raises(SafetyError, match="scheme"):
        validate_url("file:///etc/passwd", allowed_hosts=["localhost"])
    with pytest.raises(SafetyError, match="credentials"):
        validate_url("http://user:pass@127.0.0.1:8080/fast", allowed_hosts=["127.0.0.1"])


async def test_ownership_token_verification(local_target_url: str):
    target = validate_url(f"{local_target_url}/fast", allowed_hosts=["127.0.0.1"])
    good_settings = Settings(ownership_token="miniload-local-owner-token", require_ownership_token=True)
    assert await verify_ownership_token(target, settings=good_settings) is True

    bad_settings = Settings(ownership_token="wrong-secret-token", require_ownership_token=True)
    with pytest.raises(SafetyError, match="Ownership verification failed"):
        await verify_ownership_token(target, settings=bad_settings)
