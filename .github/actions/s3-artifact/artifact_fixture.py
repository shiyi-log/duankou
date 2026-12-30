"""Shared offline workflow context and paginated in-memory object inventory."""
from contextlib import contextmanager
from itertools import product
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


class ArtifactTest(unittest.TestCase):
    case = unittest.TestCase.subTest
    equal = unittest.TestCase.assertEqual
    false = unittest.TestCase.assertFalse
    true = unittest.TestCase.assertTrue
    raises = unittest.TestCase.assertRaises

    def calls(self, mock, n):
        self.equal(mock.call_count, n)

    def absent(self, path):
        self.false(path.exists())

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
        self.install(transfer, env=self.env)
        self.sleep = Mock()

    def install(self, target, **changes):
        patcher = patch.multiple(target, **changes)
        patcher.start()
        self.addCleanup(patcher.stop)

    def watch(self, method, effect):
        return patch.object(self.store, method, wraps=getattr(self.store, method), side_effect=effect)

    def reader(self, effect=None):
        return self.watch("get_object", effect)

    def alter_read(self, change):
        get = self.store.get_object

        def changed(**kw):
            result = get(**kw)
            change(result)
            return result

        return self.reader(changed)

    def no_output(self):
        self.absent(self.outputs)

    def expect(self, error, reason=None):
        return self.assertRaisesRegex(error, reason) if reason else self.raises(error)

    def pages(self, pages):
        return patch.object(self.store, "paginate", return_value=pages)

    @contextmanager
    def before_request(self, error=ValueError, reason=None, *, store=None):
        if store is None:
            store = Mock(spec=type(self.store))
        with patch.object(self, "store", store), self.expect(error, reason):
            yield store
        self.equal(store.mock_calls, [])

    def check_scope(self, *operations):
        changes = dict(ARTIFACT_BUCKET="legacy-bucket", ARTIFACT_REGION="us-east-1",
                       GITHUB_REPOSITORY="shiyi-log/duankou", GITHUB_REPOSITORY_ID="1447253309",
                       GITHUB_REF="refs/heads/other", GITHUB_EVENT_NAME="pull_request",
                       GITHUB_RUN_ID="../456", GITHUB_RUN_ATTEMPT="0", GITHUB_SHA="a" * 39)
        for op, (field, value) in product(operations, changes.items()):
            with self.subTest(op=op, field=field), patch.dict(self.env, {field: value, "ARTIFACT_OP": op}):
                with self.before_request(store=Mock()) as store:
                    transfer.run(store)
        self.no_output()
