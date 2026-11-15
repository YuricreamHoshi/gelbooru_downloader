from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import gelbooru_downloader as app
from gelbooru_core import cleanup
from gelbooru_core.storage import DownloadStore, StorageError


class CleanupTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.setup_store("files")

    def setup_store(self, folder):
        self.output_root = self.root / folder
        self.store = DownloadStore(output_root=self.output_root, tags=["landscape"], base_url="https://example.test")
        self.directory = self.output_root / "landscape"
        self.trash = self.directory / ".trash"
        self.manifest = self.directory / "manifest.json"

    def add(self, post_id, tags="comic"):
        data = f"image {post_id}".encode()
        temporary = self.store.prepare(post_id, ".png")
        temporary.write_bytes(data)
        self.store.commit(post_id, ".png", {"tags": tags}, temporary, len(data), sha256(data).hexdigest())

    def run_cleanup(self, command="delete", *extra, tags=("comic",), ids=None, all_posts=False, directory=None):
        with (
            patch.object(app.Config, "load", side_effect=AssertionError("cleanup must not load config")),
            patch.object(app, "GelbooruClient", side_effect=AssertionError("cleanup must stay offline")),
            redirect_stdout(StringIO()) as output,
            redirect_stderr(StringIO()) as error,
        ):
            selector = ["--tag", *tags] if ids is None else ["--id", *map(str, ids)]
            if all_posts:
                selector = ["--all"]
            status = app.main([command, "--directory", str(directory or self.directory), *selector, *extra])
        return status, output.getvalue(), error.getvalue()

    def records(self):
        return json.loads(self.manifest.read_text(encoding="utf-8"))["posts"]

    def snapshot(self):
        return {
            str(path.relative_to(self.directory)): path.read_bytes() if path.is_file() else None
            for path in self.directory.rglob("*")
        }

    def test_exact_or_matching_two_stages_and_read_only_preview(self):
        for post_id, tags in ((1, "comic sky"), (2, "animated"), (3, "comic_strip"), (4, "landscape")):
            self.add(post_id, tags)
        (self.directory / "999.json").write_text('{"id":999,"tags":"comic"}')
        nested = self.directory / "nested"
        nested.mkdir()
        (nested / "1.png").write_bytes(b"unrelated")
        before = self.snapshot()
        status, output, error = self.run_cleanup("delete", "--tag", "animated", "--dry-run")
        self.assertEqual(status, 0, error)
        self.assertIn("matched=2 moved=0 purged=0 skipped=2 failed=0", output)
        self.assertEqual(self.snapshot(), before)

        status, output, error = self.run_cleanup("delete", "--tag", "animated")
        self.assertEqual(status, 0, error)
        self.assertIn("matched=2 moved=2", output)
        for post_id in (1, 2):
            for extension in ("png", "json"):
                self.assertFalse((self.directory / f"{post_id}.{extension}").exists())
                self.assertTrue((self.trash / f"{post_id}.{extension}").is_file())
        self.assertEqual(self.run_cleanup()[0], 0)
        self.assertEqual(self.run_cleanup(tags=("landscape",))[0], 0)
        self.assertTrue((self.directory / "3.png").exists())
        self.assertTrue((self.trash / "4.png").exists())
        before = self.snapshot()
        self.assertEqual(self.run_cleanup("purge", "--dry-run")[0], 0)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.run_cleanup(tags=("Comic", "absent"))[0], 0)
        self.assertEqual(self.snapshot(), before)

        status, output, error = self.run_cleanup("purge")
        self.assertEqual(status, 0, error)
        self.assertIn("matched=1 moved=0 purged=1", output)
        self.assertFalse((self.trash / "1.png").exists())
        self.assertFalse((self.trash / "1.json").exists())
        self.assertTrue((self.trash / "2.png").exists())
        self.assertEqual(self.records()["1"]["deletion"]["state"], "purged")
        self.assertEqual(self.records()["2"]["deletion"]["state"], "trashed")
        self.assertEqual((nested / "1.png").read_bytes(), b"unrelated")
        self.assertTrue((self.directory / "999.json").exists())
        before = self.snapshot()
        self.assertEqual(self.run_cleanup("purge")[0], 0)
        self.assertEqual(self.snapshot(), before)

    def test_invalid_inputs_and_manifest_do_not_write(self):
        self.add(1)
        before = self.snapshot()
        for tags in (("",), ("two tags",), ("comic\n",)):
            self.assertEqual(self.run_cleanup(tags=tags)[0], 2)
            self.assertEqual(self.snapshot(), before)
        for contents in (None, b"{", b"[]", b'{"version":2,"query":{},"posts":{}}'):
            with self.subTest(contents=contents):
                if contents is None:
                    self.manifest.unlink()
                else:
                    self.manifest.write_bytes(contents)
                before = self.snapshot()
                self.assertEqual(self.run_cleanup()[0], 1)
                self.assertEqual(self.snapshot(), before)
        missing = self.root / "missing"
        self.assertEqual(self.run_cleanup(directory=missing)[0], 1)
        self.assertFalse(missing.exists())

    def test_id_selection_previews_deduplicates_and_ignores_unselected_posts(self):
        self.add(1, "sky")
        self.add(2, "comic")
        self.add(3, "comic")
        (self.directory / "3.json").write_text("{")
        (self.directory / "999.png").write_bytes(b"unrecorded")
        (self.directory / "999.json").write_text('{"id":999,"tags":"comic"}')
        before = self.snapshot()
        status, output, error = self.run_cleanup("delete", "--id", "2", "--dry-run", ids=(1, 1, 999))
        self.assertEqual(status, 0, error)
        self.assertIn("matched=2 moved=0 purged=0 skipped=1 failed=0", output)
        self.assertIn("post 999 is not recorded", output)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.run_cleanup("purge", ids=(1, 2))[0], 0)
        self.assertEqual(self.snapshot(), before)

        status, output, error = self.run_cleanup("delete", "--id", "2", ids=(1, 1, 999))
        self.assertEqual(status, 0, error)
        self.assertIn("matched=2 moved=2 purged=0 skipped=1 failed=0", output)
        self.assertTrue((self.directory / "3.png").exists())
        self.assertEqual((self.directory / "3.json").read_text(), "{")
        self.assertEqual((self.directory / "999.png").read_bytes(), b"unrecorded")
        before = self.snapshot()
        self.assertEqual(self.run_cleanup(ids=(1, 2))[0], 0)
        self.assertEqual(self.run_cleanup("purge", "--dry-run", ids=(1,))[0], 0)
        self.assertEqual(self.snapshot(), before)

        status, output, error = self.run_cleanup("purge", ids=(1, 1))
        self.assertEqual(status, 0, error)
        self.assertIn("matched=1 moved=0 purged=1 skipped=0 failed=0", output)
        self.assertFalse((self.trash / "1.png").exists())
        self.assertFalse((self.trash / "1.json").exists())
        self.assertTrue((self.trash / "2.png").exists())
        self.assertEqual(self.run_cleanup("purge", tags=("comic",))[0], 0)
        self.assertEqual(self.records()["2"]["deletion"]["state"], "purged")
        self.assertEqual(self.run_cleanup(ids=(3,))[0], 1)
        self.assertTrue((self.directory / "3.png").exists())

    def test_id_selection_rejects_invalid_or_combined_selectors_without_writing(self):
        self.add(1)
        before = self.snapshot()
        for command in ("delete", "purge", "restore"):
            for ids in ((0,), (-1,), (1, 0)):
                self.assertEqual(self.run_cleanup(command, ids=ids)[0], 2)
            for args in (("--id",), ("--id", "invalid"), ("--id", "1.5"), ("--id", "1", "--tag", "comic"), ()):
                with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                    app.main([command, "--directory", str(self.directory), *args])
                self.assertEqual(error.exception.code, 2)
            invalid_all = (("--all", "--id", "1"), ("--all", "--tag", "comic")) if command == "restore" else (("--all",),)
            for args in invalid_all:
                with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                    app.main([command, "--directory", str(self.directory), *args])
                self.assertEqual(error.exception.code, 2)
            self.assertEqual(self.snapshot(), before)
        for selector in ({"ids": []}, {"ids": [True]}, {}, {"ids": [1], "tags": ["comic"]}):
            for operation in (cleanup.clean_posts, cleanup.restore_posts):
                with self.assertRaises(ValueError):
                    operation(self.directory, **selector)
        with self.assertRaises(ValueError):
            cleanup.restore_posts(self.directory, ids=[1], all_posts=True)
        self.assertEqual(self.snapshot(), before)

    def test_restore_selectors_preview_and_repeated_restore(self):
        for post_id, tags in ((1, "comic"), (2, "animated"), (3, "comic_strip"), (4, "sky"), (5, "comic"), (6, "comic")):
            self.add(post_id, tags)
        original_records = self.records()
        original_files = self.snapshot()
        self.assertEqual(self.run_cleanup(ids=(1, 2, 3, 4, 5))[0], 0)
        self.assertEqual(self.run_cleanup("purge", ids=(5,))[0], 0)
        purged = self.records()["5"]
        (self.trash / "999.png").write_bytes(b"unrecorded")
        nested = self.directory / "nested"
        nested.mkdir()
        (nested / "1.png").write_bytes(b"unrelated")
        before = self.snapshot()
        status, output, error = self.run_cleanup("restore", "--tag", "animated", "--dry-run")
        self.assertEqual(status, 0, error)
        self.assertIn("matched=2 restored=0 skipped=4 failed=0", output)
        self.assertIn("post 5 was permanently deleted", output)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.run_cleanup("restore", "--tag", "animated")[0], 0)
        self.assertTrue((self.trash / "3.png").exists())
        before = self.snapshot()
        self.assertEqual(self.run_cleanup("restore", "--dry-run", ids=(3, 3, 999))[0], 0)
        self.assertEqual(self.snapshot(), before)
        status, output, error = self.run_cleanup("restore", ids=(3, 3, 999))
        self.assertEqual(status, 0, error)
        self.assertIn("matched=1 restored=1 skipped=1 failed=0", output)
        before = self.snapshot()
        self.assertEqual(self.run_cleanup("restore", "--dry-run", all_posts=True)[0], 0)
        self.assertEqual(self.snapshot(), before)
        status, output, error = self.run_cleanup("restore", all_posts=True)
        self.assertEqual(status, 0, error)
        self.assertIn("matched=1 restored=1 skipped=5 failed=0", output)
        self.assertEqual(self.records()["5"], purged)
        self.assertFalse((self.directory / "5.png").exists())
        for post_id in (1, 2, 3, 4, 6):
            self.assertEqual(self.records()[str(post_id)], original_records[str(post_id)])
            for extension in ("png", "json"):
                name = f"{post_id}.{extension}"
                self.assertEqual((self.directory / name).read_bytes(), original_files[name])
        self.assertEqual((self.trash / "999.png").read_bytes(), b"unrecorded")
        self.assertEqual((nested / "1.png").read_bytes(), b"unrelated")
        before = self.snapshot()
        self.assertEqual(self.run_cleanup("restore", ids=(1, 5, 999))[0], 0)
        self.assertEqual(self.run_cleanup("restore", all_posts=True)[0], 0)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.run_cleanup(ids=(1,))[0], 0)
        self.assertEqual(self.run_cleanup("restore", ids=(1,))[0], 0)
        self.assertEqual(self.records()["1"], original_records["1"])

    def test_restore_interrupted_deletion_requires_both_intact_files(self):
        for command, filename in (("delete", "1.png"), ("delete", "1.json"), ("purge", "1.png"), ("purge", "1.json")):
            with self.subTest(command=command, filename=filename):
                self.setup_store(f"restore-{command}-{filename}")
                self.add(1)
                original_record = self.records()["1"]
                if command == "purge":
                    self.assertEqual(self.run_cleanup()[0], 0)
                operation = "rename" if command == "delete" else "unlink"
                original = getattr(Path, operation)
                failure_path = (self.directory if command == "delete" else self.trash) / filename

                def fail(current, *args, **kwargs):
                    if current == failure_path:
                        raise PermissionError("injected deletion failure")
                    return original(current, *args, **kwargs)

                with patch.object(Path, operation, fail):
                    self.assertEqual(self.run_cleanup(command)[0], 1)
                before = self.snapshot()
                status, output, error = self.run_cleanup("restore", ids=(1,))
                if command == "purge" and filename == "1.json":
                    self.assertEqual(status, 1)
                    self.assertIn("missing file", error)
                    self.assertEqual(self.snapshot(), before)
                else:
                    self.assertEqual(status, 0, error)
                    self.assertEqual(self.records()["1"], original_record)
                    self.assertEqual((self.directory / "1.png").read_bytes(), b"image 1")
                    self.assertTrue((self.directory / "1.json").exists())

    def test_restore_preflight_rejects_conflicts_damage_and_unsafe_paths_per_post(self):
        for case in ("media-conflict", "metadata-conflict", "media-missing", "metadata-missing", "media-changed", "metadata-changed", "path"):
            with self.subTest(case=case):
                self.setup_store(case)
                self.add(1)
                self.add(2)
                self.assertEqual(self.run_cleanup()[0], 0)
                path = self.trash / ("1.json" if case.startswith("metadata") else "1.png")
                if case.endswith("conflict"):
                    (self.directory / path.name).write_bytes(path.read_bytes())
                elif case.endswith("missing"):
                    path.unlink()
                elif case.endswith("changed"):
                    path.write_bytes(b"x" * path.stat().st_size)
                else:
                    manifest = json.loads(self.manifest.read_text())
                    manifest["posts"]["1"]["file"] = "../outside.png"
                    self.manifest.write_text(json.dumps(manifest))
                before = self.snapshot()
                record = self.records()["1"]
                self.assertEqual(self.run_cleanup("restore", "--dry-run", all_posts=True)[0], 1)
                self.assertEqual(self.snapshot(), before)
                status, output, error = self.run_cleanup("restore", all_posts=True)
                self.assertEqual(status, 1)
                self.assertIn("restored=1 skipped=0 failed=1", output)
                self.assertIn("Post 1:", error)
                self.assertEqual(self.records()["1"], record)
                for name, content in before.items():
                    if Path(name).name in ("1.png", "1.json"):
                        self.assertEqual((self.directory / name).read_bytes(), content)
                self.assertNotIn("deletion", self.records()["2"])

    def test_restore_interrupt_can_resume_and_blocks_deletion(self):
        rename = Path.rename
        for failure in (PermissionError, KeyboardInterrupt):
            with self.subTest(failure=failure):
                self.setup_store(failure.__name__)
                self.add(1)
                self.assertEqual(self.run_cleanup()[0], 0)

                def interrupt(path, destination):
                    if path == self.trash / "1.json":
                        raise failure("injected restoration failure")
                    return rename(path, destination)

                with patch.object(Path, "rename", interrupt):
                    status, output, error = self.run_cleanup("restore", ids=(1,))
                self.assertEqual(status, 130 if failure is KeyboardInterrupt else 1)
                self.assertEqual(self.records()["1"]["deletion"]["state"], "restoring")
                self.assertTrue((self.directory / "1.png").exists())
                self.assertTrue((self.trash / "1.json").exists())
                store = DownloadStore(output_root=self.output_root, tags=["landscape"], base_url="https://example.test")
                self.assertTrue(store.is_deleted(1))
                before = self.snapshot()
                for command in ("delete", "purge"):
                    status, output, error = self.run_cleanup(command, ids=(1,))
                    self.assertEqual(status, 1)
                    self.assertIn("rerun restore", error)
                    self.assertEqual(self.run_cleanup(command, tags=("absent",))[0], 0)
                self.assertEqual(self.run_cleanup("restore", "--dry-run", ids=(1,))[0], 0)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.run_cleanup("restore", ids=(1,))[0], 0)
                self.assertNotIn("deletion", self.records()["1"])

    def test_restore_checkpoint_failures_remain_recoverable(self):
        write_json = cleanup._write_json
        for final_checkpoint in (False, True):
            with self.subTest(final_checkpoint=final_checkpoint):
                self.setup_store(f"restore-checkpoint-{final_checkpoint}")
                self.add(1)
                self.add(2)
                original_records = self.records()
                self.assertEqual(self.run_cleanup()[0], 0)

                def fail_checkpoint(path, manifest):
                    state = manifest["posts"]["1"].get("deletion", {}).get("state")
                    if state == (None if final_checkpoint else "restoring"):
                        raise PermissionError("injected restoration checkpoint failure")
                    return write_json(path, manifest)

                with patch.object(cleanup, "_write_json", fail_checkpoint):
                    status, output, error = self.run_cleanup("restore", all_posts=True)
                self.assertEqual(status, 1)
                self.assertIn("restored=1 skipped=0 failed=1", output)
                self.assertEqual(self.records()["1"]["deletion"]["state"], "restoring" if final_checkpoint else "trashed")
                self.assertEqual((self.directory / "1.png").exists(), final_checkpoint)
                self.assertEqual((self.directory / "1.json").exists(), final_checkpoint)
                self.assertEqual(self.records()["2"], original_records["2"])
                self.assertEqual(self.run_cleanup("restore", ids=(1,))[0], 0)
                self.assertEqual(self.records(), original_records)

    def test_bad_posts_fail_individually_and_unrecorded_files_are_untouched(self):
        for post_id in range(1, 8):
            self.add(post_id)
        (self.directory / "1.json").write_text('{"id":1}')
        (self.directory / "2.json").write_text("{")
        (self.directory / "3.png").unlink()
        (self.directory / "4.json").unlink()
        (self.directory / "5.json").write_text('{"id":99,"tags":"comic"}')
        manifest = json.loads(self.manifest.read_text())
        manifest["posts"]["6"]["file"] = "../outside.png"
        self.manifest.write_text(json.dumps(manifest))
        outside = self.output_root / "outside.png"
        outside.write_bytes(b"keep")
        status, output, error = self.run_cleanup()
        self.assertEqual(status, 1)
        self.assertIn("moved=1 purged=0 skipped=0 failed=6", output)
        self.assertIn("Post 6:", error)
        self.assertEqual(outside.read_bytes(), b"keep")
        self.assertTrue((self.trash / "7.png").exists())
        self.assertTrue(all("deletion" not in self.records()[str(i)] for i in range(1, 7)))

    def test_conflicts_and_changed_files_are_not_overwritten_or_deleted(self):
        self.add(1)
        self.add(2)
        self.trash.mkdir()
        conflict = self.trash / "1.json"
        conflict.write_bytes(b"keep")
        status, output, error = self.run_cleanup()
        self.assertEqual(status, 1)
        self.assertIn("refusing to overwrite", error)
        self.assertEqual(conflict.read_bytes(), b"keep")
        self.assertTrue((self.directory / "1.png").exists())
        self.assertNotIn("deletion", self.records()["1"])
        media = self.trash / "2.png"
        for content in (b"different size", b"image X"):
            media.write_bytes(content)
            before = self.snapshot()
            self.assertEqual(self.run_cleanup("purge")[0], 1)
            self.assertEqual(self.snapshot(), before)
        media.write_bytes(b"image 2")
        self.assertEqual(self.run_cleanup("purge")[0], 0)
        self.assertTrue((self.directory / "1.png").exists())

    def test_interrupted_move_resumes_and_cannot_be_purged_early(self):
        self.add(1)
        self.add(2)
        rename = Path.rename

        def fail_metadata(path, target):
            if path == self.directory / "1.json":
                raise PermissionError("injected move failure")
            return rename(path, target)

        with patch.object(Path, "rename", fail_metadata):
            self.assertEqual(self.run_cleanup()[0], 1)
        self.assertEqual(self.records()["1"]["deletion"]["state"], "moving")
        self.assertTrue((self.trash / "1.png").exists())
        self.assertTrue((self.directory / "1.json").exists())
        store = DownloadStore(output_root=self.output_root, tags=["landscape"], base_url="https://example.test")
        self.assertTrue(store.is_deleted(1))
        with self.assertRaises(StorageError):
            store.prepare(1, ".png")
        status, output, error = self.run_cleanup("purge")
        self.assertEqual(status, 1)
        self.assertIn("rerun delete", error)
        self.assertIn("purged=1", output)
        self.assertTrue((self.directory / "1.json").exists())
        (self.trash / "1.png").write_bytes(b"image X")
        self.assertEqual(self.run_cleanup()[0], 1)
        (self.trash / "1.png").write_bytes(b"image 1")
        self.assertEqual(self.run_cleanup()[0], 0)
        self.assertEqual(self.records()["1"]["deletion"]["state"], "trashed")

    def test_interrupted_purge_resumes_with_cached_tags(self):
        self.add(1)
        self.assertEqual(self.run_cleanup()[0], 0)
        unlink = Path.unlink

        def fail_metadata(path, *args, **kwargs):
            if path == self.trash / "1.json":
                raise PermissionError("injected purge failure")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_metadata):
            self.assertEqual(self.run_cleanup("purge")[0], 1)
        self.assertEqual(self.records()["1"]["deletion"]["state"], "purging")
        self.assertFalse((self.trash / "1.png").exists())
        self.assertTrue((self.trash / "1.json").exists())
        before = self.snapshot()
        self.assertEqual(self.run_cleanup()[0], 0)
        self.assertEqual(self.snapshot(), before)
        (self.trash / "1.json").unlink()
        self.assertEqual(self.run_cleanup("purge")[0], 0)
        self.assertEqual(self.records()["1"]["deletion"]["state"], "purged")

    def test_checkpoint_failures_keep_recoverable_state(self):
        write_json = cleanup._write_json
        for state in ("moving", "trashed", "purging", "purged"):
            with self.subTest(state=state):
                self.setup_store(state)
                self.add(1)
                self.add(2)
                command = "purge" if state in ("purging", "purged") else "delete"
                if command == "purge":
                    self.assertEqual(self.run_cleanup()[0], 0)

                def fail_checkpoint(path, manifest):
                    if manifest["posts"]["1"].get("deletion", {}).get("state") == state:
                        raise PermissionError("injected checkpoint failure")
                    return write_json(path, manifest)

                with patch.object(cleanup, "_write_json", fail_checkpoint):
                    status, output, error = self.run_cleanup(command)
                self.assertEqual(status, 1)
                self.assertIn("failed=1", output)
                expected = {"moving": None, "trashed": "moving", "purging": "trashed", "purged": "purging"}[state]
                self.assertEqual(self.records()["1"].get("deletion", {}).get("state"), expected)
                self.assertEqual(self.run_cleanup(command)[0], 0)
                self.assertEqual(self.records()["1"]["deletion"]["state"], "purged" if command == "purge" else "trashed")

    def test_links_are_rejected_without_touching_their_targets(self):
        outside = self.root / "outside"
        outside.mkdir()
        target = outside / "keep.json"
        target.write_bytes(b"keep")
        probe = self.root / "probe"
        try:
            probe.symlink_to(target)
        except OSError as error:
            self.skipTest(f"symlinks unavailable: {error}")
        probe.unlink()
        cases = [("delete", name) for name in ("1.png", "1.json", "manifest.json", ".trash")]
        cases += [("restore", name) for name in ("1.png", "1.json", ".trash/1.png", ".trash/1.json", "manifest.json", ".trash")]
        for command, name in cases:
            with self.subTest(command=command, name=name):
                self.setup_store(f"link-{command}-{name.replace('/', '-')}")
                self.add(1)
                if command == "restore":
                    self.assertEqual(self.run_cleanup()[0], 0)
                path = self.directory / name
                if path.is_file():
                    path.unlink()
                elif path.is_dir():
                    backup = self.directory / ".saved-trash"
                    self.assertTrue(path.resolve().is_relative_to(self.root))
                    self.assertTrue(backup.resolve().is_relative_to(self.root))
                    path.rename(backup)
                path.symlink_to(outside if name == ".trash" else target, target_is_directory=name == ".trash")
                try:
                    self.assertEqual(self.run_cleanup(command)[0], 1)
                    self.assertEqual(target.read_bytes(), b"keep")
                    if command == "delete" and name != "1.png":
                        self.assertTrue((self.directory / "1.png").is_file())
                finally:
                    path.unlink()

    @unittest.skipUnless(os.name == "nt", "Windows junctions only")
    def test_trash_junction_is_rejected(self):
        self.add(1)
        self.assertEqual(self.run_cleanup()[0], 0)
        record = self.records()["1"]
        backup = self.directory / ".saved-trash"
        self.assertTrue(self.trash.resolve().is_relative_to(self.root))
        self.assertTrue(backup.resolve().is_relative_to(self.root))
        self.trash.rename(backup)
        outside = self.root / "junction-target"
        outside.mkdir()
        keep = outside / "1.png"
        keep.write_bytes(b"keep")
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(self.trash), str(outside)],
            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        try:
            self.assertTrue(self.trash.is_junction())
            for command in ("delete", "purge", "restore"):
                self.assertEqual(self.run_cleanup(command)[0], 1)
            self.assertEqual(keep.read_bytes(), b"keep")
            self.assertTrue((backup / "1.png").exists())
            self.assertEqual(self.records()["1"], record)
        finally:
            # Remove only the junction itself, never recurse into its target.
            self.trash.rmdir()

    def test_keyboard_interrupt_leaves_each_stage_resumable(self):
        self.add(1)
        for command, operation, path, pending in (
            ("delete", "rename", self.directory / "1.json", "moving"),
            ("purge", "unlink", self.trash / "1.json", "purging"),
        ):
            with self.subTest(command=command):
                original = getattr(Path, operation)

                def interrupt(current, *args, **kwargs):
                    if current == path:
                        raise KeyboardInterrupt
                    return original(current, *args, **kwargs)

                with patch.object(Path, operation, interrupt):
                    status, output, error = self.run_cleanup(command, ids=(1,))
                self.assertEqual(status, 130)
                self.assertIn("Rerun", error)
                self.assertEqual(self.records()["1"]["deletion"]["state"], pending)
                self.assertEqual(self.run_cleanup(command, ids=(1,))[0], 0)


if __name__ == "__main__":
    unittest.main()
