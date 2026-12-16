from contextlib import nullcontext
import hashlib
from io import BytesIO
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from deploy.coding import receive_clone as receiver


class LargeCloneReceiverTests(TestCase):
    def test_incoming_and_retained_packs_share_bounded_hashing(self):
        class Chunked(BytesIO):
            def read(self, size=-1):
                if not 0 < size <= 65536:
                    raise AssertionError("expected a bounded read")
                return super().read(size)

        data = b"sample" * 25000
        expected = len(data), hashlib.sha256(data).hexdigest()
        dest = BytesIO()
        with patch.object(receiver, "PACK_LIMIT", len(data)):
            self.assertEqual(receiver.hash_pack(Chunked(data), dest), expected)
            self.assertEqual(dest.getvalue(), data)
            self.assertEqual(receiver.hash_pack(Chunked(data)), expected)
            with self.assertRaises(receiver.BadPack):
                receiver.hash_pack(Chunked(data + b"x"))

    def test_pack_object_count_includes_root_and_commit(self):
        def save(count):
            data = struct.pack(">4sII", b"PACK", 2, count) + b"x" * 20
            with TemporaryDirectory() as directory:
                return receiver.save_pack(BytesIO(data), Path(directory), hashlib.sha256(data).hexdigest())[1]
        self.assertEqual(save(131074), 131074)
        with self.assertRaises(receiver.BadPack):
            save(131075)

    def tree(self, listing):
        proc = SimpleNamespace(stdout=BytesIO(listing))
        with patch.object(receiver, "git_pipe", return_value=nullcontext(proc)):
            yield from receiver.tree_entries(None, "a" * 40)

    def test_counts_expanded_paths_including_directories_and_repeated_blobs(self):
        tree = b"040000 tree " + b"1" * 40 + b" -\tdir\0"
        repeated = b"100644 blob " + b"2" * 40 + b" 671088640\tdir/"
        exact = tree + repeated + b"a\0" + repeated + b"b\0"
        self.assertEqual(sum(row[3] for row in self.tree(exact)), 1280 * 1024 * 1024)
        with self.assertRaises(receiver.BadPack):
            list(self.tree(exact + b"100644 blob " + b"3" * 40 + b" 1\tc\0"))
        with patch.object(receiver, "ENTRY_LIMIT", 2), self.assertRaises(receiver.BadPack):
            list(self.tree(exact))

    def test_streamed_listing_crosses_old_limit_and_rejects_incomplete_tail(self):
        header = b"100644 blob " + b"4" * 40 + b" 0\t"
        records = b"".join(header + str(i).encode() + b"\0" for i in range(9000))
        self.assertEqual(sum(1 for _ in self.tree(records)), 9000)
        with self.assertRaises(receiver.BadPack):
            list(self.tree(records[:-1]))
