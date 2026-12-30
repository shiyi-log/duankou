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
            yield dict(IsTruncated=False, KeyCount=0)
        for i, key in enumerate(keys):
            page = dict(Contents=[dict(Key=key)], IsTruncated=i + 1 < len(keys), KeyCount=1)
            if i:
                page["ContinuationToken"] = str(i)
            if page["IsTruncated"]:
                page["NextContinuationToken"] = str(i + 1)
            yield page


class Workflow(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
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
