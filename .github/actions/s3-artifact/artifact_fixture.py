"""Shared offline workflow context and paginated in-memory object inventory."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import transfer


SHA = "a" * 40
BUCKET = "shiyi-work-repos-apse1"
PREFIX = "duankou/v1/1503368162/"
RUN_PREFIX = PREFIX + "123/"
BAD_SUFFIXES = ("0/other.zip", "1/nested/other.zip", "1/other.tar", "1/bad?.zip")


def listing(prefix=PREFIX, *keys, more=None, **fields):
    page = dict(Name=BUCKET, Prefix=prefix, IsTruncated=more is not None, KeyCount=len(keys), **fields)
    if keys:
        page["Contents"] = [dict(Key=key) for key in keys]
    if more is not None:
        page["NextContinuationToken"] = more
    return page


def missing_scope():
    for field in ("Name", "Prefix"):
        page = listing()
        del page[field]
        yield [page]


class Inventory:
    prefixes = (PREFIX, RUN_PREFIX)

    def __init__(self):
        self.objects = {}
        self.listed = []

    def get_paginator(self, operation):
        assert operation == "list_objects_v2"
        return self

    def paginate(self, Bucket, Prefix):
        assert Bucket == BUCKET and Prefix in self.prefixes
        self.listed.append(Prefix)
        keys = [key for key in self.objects if key.startswith(Prefix)]
        if not keys:
            yield listing(Prefix)
        for i, key in enumerate(keys):
            page = listing(Prefix, key, more=str(i + 1) if i + 1 < len(keys) else None)
            if i:
                page["ContinuationToken"] = str(i)
            yield page


class Workflow(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name).resolve()
        self.source = self.folder / "build"
        self.source.mkdir()
        self.dest = self.folder / "output"
        self.prefix = RUN_PREFIX
        self.outputs = self.folder / "outputs"
        self.env = dict(
            GITHUB_OUTPUT=str(self.outputs), GITHUB_SHA=SHA,
            GITHUB_REPOSITORY="shiyi-work/duankou", GITHUB_REPOSITORY_ID="1503368162",
            GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="push", GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1",
            RUNNER_TEMP=str(self.folder), ARTIFACT_BUCKET=BUCKET, ARTIFACT_REGION="ap-southeast-1", ARTIFACT_DAYS="7",
            ARTIFACT_PATH=str(self.source))
        context = patch.object(transfer, "env", self.env)
        context.start()
        self.addCleanup(context.stop)

    def check_scope(self, *operations):
        changes = dict(ARTIFACT_BUCKET="legacy-bucket", ARTIFACT_REGION="us-east-1",
                       GITHUB_REPOSITORY="shiyi-log/duankou", GITHUB_REPOSITORY_ID="1447253309",
                       GITHUB_REF="refs/heads/other", GITHUB_EVENT_NAME="pull_request",
                       GITHUB_RUN_ID="../456", GITHUB_RUN_ATTEMPT="0", GITHUB_SHA="a" * 39)
        for op in operations:
            for k, value in changes.items():
                with self.subTest(op=op, field=k), patch.dict(self.env, {k: value, "ARTIFACT_OP": op}):
                    store = Mock()
                    with self.assertRaises(ValueError):
                        transfer.run(store)
                    self.assertEqual(store.mock_calls, [])
        self.assertFalse(self.outputs.exists())
