"""Storage boundary shared by normal transfers and verified release handoffs."""

import re

from scripts.sync_main import IDS, SOURCE


BUCKET = "shiyi-work-repos-apse1"
REGION = "ap-southeast-1"
PREFIX = f"duankou/v1/{IDS[SOURCE]}/"
NUMBER = r"[1-9][0-9]*"


def run_prefix(env):
    """Reject an unintended destination or source before any storage request."""
    if (env.get("ARTIFACT_BUCKET") != BUCKET or env.get("ARTIFACT_REGION") != REGION
            or env.get("GITHUB_REPOSITORY") != SOURCE or env.get("GITHUB_REPOSITORY_ID") != str(IDS[SOURCE])
            or env.get("GITHUB_REF") != "refs/heads/main"
            or env.get("GITHUB_EVENT_NAME") not in ("workflow_dispatch", "push")
            or not re.fullmatch("[a-f0-9]{40}", env.get("GITHUB_SHA", ""))
            or not all(re.fullmatch(NUMBER, env.get(k, "")) for k in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))):
        raise ValueError("Unexpected duankou artifact destination or workflow context")
    return PREFIX + env["GITHUB_RUN_ID"] + "/"


def original_attempt(key, prefix, current):
    """Only an exact producer key from this run can be used on a retry."""
    match = re.fullmatch(re.escape(prefix) + f"({NUMBER})/([^/]+)" + r"\.zip", key)
    if not match or int(match[1]) > int(current):
        raise ValueError("Unexpected artifact key or attempt")
    return match[1]


def keys(store, bucket, prefix):
    if bucket != BUCKET or not re.fullmatch(re.escape(PREFIX) + f"(?:{NUMBER}/)?", prefix):
        raise ValueError("Invalid artifact inventory scope")
    complete = False
    token, tokens, seen = None, set(), set()
    for page in store.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        items = page.get("Contents", [])
        if (complete or type(page.get("IsTruncated")) is not bool or not isinstance(items, list)
                or type(page.get("KeyCount")) is not int or page["KeyCount"] != len(items)
                or page.get("Name", bucket) != bucket or page.get("Prefix", prefix) != prefix
                or page.get("CommonPrefixes") or page.get("Delimiter") or "StartAfter" in page
                or page.get("ContinuationToken") != token
                or ("NextContinuationToken" in page) != page["IsTruncated"]):
            raise RuntimeError("对象列表不完整")
        complete = not page["IsTruncated"]
        if not complete:
            token = page.get("NextContinuationToken")
            if not isinstance(token, str) or not token or token in tokens:
                raise RuntimeError("对象分页未前进")
            tokens.add(token)
        for item in items:
            key = item["Key"]
            if not key.startswith(prefix) or key in seen:
                raise RuntimeError("对象超出仓库范围或重复")
            seen.add(key)
            yield key
    if not complete:
        raise RuntimeError("对象列表不完整")
