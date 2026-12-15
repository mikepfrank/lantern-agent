from contextlib import nullcontext, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from deploy.coding import verify_extracts as helper


def digest(data):
    return hashlib.sha256(data).hexdigest()


class ExtractVerificationTests(unittest.TestCase):
    def test_only_plain_pdf_names_and_complete_digests_reach_the_workspace(self):
        with patch.object(helper, "imports_directory") as opened:
            for name in ("../paper.pdf", "/work/imports/a.pdf", ".pdf", "name.txt", "a.pdf\n",
                         "imports/a.pdf", "a" * 117 + ".pdf"):
                self.assertEqual(helper.verify(name, digest(b"pdf")), {"status": "unavailable"})
            self.assertEqual(helper.verify("paper.pdf", "a" * 63), {"status": "unavailable"})
            for args in ([], ["paper.pdf"], ["paper.pdf", digest(b"doc")] * 3):
                with redirect_stdout(io.StringIO()) as result:
                    helper.main(args)
                self.assertEqual(json.loads(result.getvalue()), [])
            opened.assert_not_called()

    def test_two_files_verified_in_order_without_returning_file_contents(self):
        files = {"a.pdf": b"first", "a.txt": b"first layout", "b.pdf": b"second", "b.txt": b"second default"}
        results = [digest(b"first layout"), digest(b"second layout"), digest(b"second default")]
        buffer = io.StringIO()
        with patch.object(helper, "imports_directory", return_value=nullcontext(1)), \
             patch.object(helper, "plain_file", side_effect=lambda _, name: io.BytesIO(files[name])), \
             patch.object(helper, "extracted_digest", side_effect=results) as extract, redirect_stdout(buffer):
            helper.main(["a.pdf", digest(b"first"), "b.pdf", digest(b"second")])
        self.assertEqual([call.args[1] for call in extract.call_args_list], [True, True, False])
        self.assertEqual(json.loads(buffer.getvalue()), [
            {"status": "verified", "method": "layout", "sha256": digest(b"first layout")},
            {"status": "verified", "method": "default", "sha256": digest(b"second default")}])

    def test_swapped_source_edited_text_and_interrupted_extraction_reveal_no_hashes(self):
        with patch.object(helper, "imports_directory", return_value=nullcontext(1)), \
             patch.object(helper, "plain_file", side_effect=lambda _, name: io.BytesIO(name.encode())), \
             patch.object(helper, "extracted_digest", return_value=digest(b"paper.txt\n")) as extract:
            self.assertEqual(helper.verify("paper.pdf", digest(b"other")), {"status": "source_mismatch"})
            extract.assert_not_called()
            self.assertEqual(helper.verify("paper.pdf", digest(b"paper.pdf")), {"status": "text_mismatch"})
            for error in (subprocess.TimeoutExpired("helper", 5), subprocess.CalledProcessError(1, "helper"),
                          OSError("missing"), ValueError("too large")):
                extract.side_effect = error
                self.assertEqual(helper.verify("paper.pdf", digest(b"paper.pdf")), {"status": "unavailable"})

    def test_only_the_pinned_descriptor_reaches_poppler_and_output_is_bounded(self):
        def render(args, **options):
            self.assertEqual(args, ["/usr/bin/pdftotext", "-layout", "/proc/self/fd/12", "-"])
            self.assertEqual(options["pass_fds"], (12,))
            self.assertIs(options["stderr"], subprocess.DEVNULL)
            self.assertTrue(options["check"])
            options["stdout"].write(b"12345")
        with patch.object(helper.subprocess, "run", side_effect=render):
            source = Mock()
            source.fileno.return_value = 12
            self.assertEqual(helper.extracted_digest(source, True), digest(b"12345"))
            with patch.object(helper, "LIMIT", 4), self.assertRaises(ValueError):
                helper.extracted_digest(source, True)


@unittest.skipUnless(os.name == "posix", "Requires POSIX directory descriptors")
class ExtractFileTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.imports = Path(folder) / "imports"
        self.imports.mkdir()
        native_open = os.open

        def open_fixture(name, *args, **kwargs):
            return native_open(folder if name == "/work" else name, *args, **kwargs)

        self.enterContext(patch.object(os, "open", side_effect=open_fixture))

    def test_links_special_files_and_oversized_inputs_are_rejected(self):
        ordinary = self.imports / "ordinary"
        ordinary.write_bytes(b"data")
        with helper.imports_directory() as parent:
            with helper.plain_file(parent, "ordinary") as stream:
                self.assertEqual(stream.read(), b"data")
            with patch.object(helper, "LIMIT", 3), self.assertRaises(ValueError):
                with helper.plain_file(parent, "ordinary"):
                    self.fail("Opened oversized file")
            os.mkfifo(self.imports / "fifo")
            (self.imports / "alias").symlink_to(ordinary)
            (self.imports / "other").write_bytes(b"other")
            os.link(self.imports / "other", self.imports / "hard")
            for name in ("fifo", "other", "hard", "alias"):
                with self.subTest(name=name), self.assertRaises((OSError, ValueError)):
                    with helper.plain_file(parent, name):
                        self.fail("Opened linked or special file")
        target = self.imports.rename(self.imports.with_name("other"))
        self.imports.symlink_to(target, target_is_directory=True)
        with self.assertRaises(OSError), helper.imports_directory():
            self.fail("Entered a linked imports directory")

    @unittest.skipUnless(shutil.which("pdftotext") and Path("/proc/self/fd").is_dir(),
                         "Requires Linux with Poppler")
    def test_reproduces_an_existing_layout_file_without_modifying_it(self):
        from test_pdf_renderer import two_page_pdf
        pdf = self.imports / "pages.pdf"
        pdf.write_bytes(two_page_pdf())
        text = pdf.with_suffix(".txt")
        self.enterContext(patch.object(helper, "PDFTOTEXT", shutil.which("pdftotext")))
        subprocess.run([helper.PDFTOTEXT, "-layout", str(pdf), str(text)], check=True, timeout=5)
        original = text.read_bytes()
        sha = digest(pdf.read_bytes())
        self.assertEqual(helper.verify(pdf.name, sha),
                         {"status": "verified", "method": "layout", "sha256": digest(original)})
        self.assertEqual(text.read_bytes(), original)
        text.write_bytes(original + b"modified")
        self.assertEqual(helper.verify(pdf.name, sha), {"status": "text_mismatch"})
