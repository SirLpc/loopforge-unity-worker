"""Validate historical PR/MR configuration used by SQLite pool policy bindings."""

import os
import re
from urllib.parse import urlsplit


class HistoricalDeliveryTarget:
    def __init__(self, provider, api, repository, token):
        if token and token == os.environ.get("UNITY_WORKER_WORKFLOW_APPROVAL_KEY"):
            raise ValueError("The historical PR/MR configuration needs its own credential")
        parsed = urlsplit(api)
        if (provider not in {"github", "gitlab"} or parsed.scheme != "https" or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or not token or "\r" in token or "\n" in token):
            raise ValueError("Configure a supported PR provider, HTTPS API origin and token")
        if not repository or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) and part not in {".", ".."}
                                     for part in repository.split("/")):
            raise ValueError("Invalid configured PR repository")
        if provider == "github" and repository.count("/") != 1:
            raise ValueError("GitHub repository must use owner/name")
        self.provider, self.api, self.repository = provider, api.rstrip("/"), repository

    @classmethod
    def from_env(cls):
        if provider := os.environ.get("UNITY_PR_PROVIDER"):
            return cls(provider, os.environ.get("UNITY_PR_API_URL", "https://api.github.com" if provider == "github" else ""),
                       os.environ.get("UNITY_PR_REPOSITORY", ""), os.environ.get("UNITY_PR_TOKEN", ""))
        return None

    @classmethod
    def from_pool_config(cls, config):
        if config is None:
            return None
        return cls(config["provider"], config["api_url"], config["repository"], os.environ.get(config["token_env"], ""))


def pool_delivery_bindings(config):
    default = HistoricalDeliveryTarget.from_env()
    bindings = {}
    for pool in config.pools.values():
        target = HistoricalDeliveryTarget.from_pool_config(pool.pr) if pool.pr else None
        if target is None and pool.id == config.default_pool:
            target = default
        if target is not None:
            bindings[pool.id] = [target.provider, target.api, target.repository]
    return bindings
