import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import kit
import cli
import rag
import recover
from inventory import platform_id
from pieces import Reader, feed, parts, save
from target import destinations


class KitTests(unittest.TestCase):
    def test_pin_amd64_child_when_exporting_a_multiarch_index(self):
        c = {
            "Name": "/example",
            "Image": "sha256:index",
            "ImageManifestDescriptor": {
                "platform": {"os": "linux", "architecture": "amd64"},
                "digest": "sha256:child",
            },
        }
        self.assertEqual(platform_id(c), "sha256:child")
        c["ImageManifestDescriptor"]["platform"]["architecture"] = "arm64"
        with self.assertRaisesRegex(ValueError, "Unsupported image platform"):
            platform_id(c)
        self.assertEqual(platform_id({"Image": "sha256:legacy"}), "sha256:legacy")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_manifest_detects_mutation_missing_and_unlisted_files(self):
        data = self.root / "data.tar"
        data.write_bytes(b"payload")
        kit.manifest(self.root, False)
        kit.manifest(self.root, True)
        for value in (None, b"altered", b"payload"):
            if value is None:
                data.unlink()
            else:
                data.write_bytes(value)
            if value == b"payload":
                (self.root / "unexpected").touch()
            with self.assertRaisesRegex(ValueError, "damaged"):
                kit.manifest(self.root, True)

    def test_incomplete_export_has_no_completion_record(self):
        (self.root / "data.tar").touch()
        with self.assertRaises(FileNotFoundError):
            kit.manifest(self.root, True)

    def test_cli_passes_wsl_root_mount_opt_in_to_preflight(self):
        kit.write(self.root / "plan.json", {})
        project = self.root / "restore"
        with patch("target.preflight") as validate:
            cli.main("preflight", str(self.root), str(project), "--prepare-wsl-mount")
            validate.assert_called_with({}, project, self.root, True)
            cli.main("preflight", str(self.root), str(project))
            validate.assert_called_with({}, project, self.root, False)

    def test_recovery_starts_store_before_unpausing_command_center(self):
        journal = self.root / "stopped"
        journal.write_text("nomad_admin\nnomad_mysql\n")
        actions = []

        def docker(*args):
            cmd, *params = args[1:]
            if cmd == "unpause":
                actions.append((cmd, params[-1]))
                return ""
            template, name = params[-2:]
            if "Health" in template:
                return "healthy"
            return "true" if name == "nomad_admin" else "false"

        with patch("recover.run", side_effect=docker), patch(
            "recover.subprocess.run",
            side_effect=lambda args, **kwargs: actions.append(tuple(args[1:])),
        ):
            recover.recover(self.root)
            recover.recover(self.root)
        self.assertEqual(actions, [("start", "nomad_mysql"), ("unpause", "nomad_admin")])
        self.assertEqual((self.root / "recovered").read_text(), "nomad_admin\nnomad_mysql\n")

    def test_space_and_fat_boundary(self):
        with patch("kit.shutil.disk_usage", return_value=Mock(free=4096)):
            kit.space(self.root, 4096)
            with self.assertRaisesRegex(ValueError, "4,097"):
                kit.space(self.root, 4097)
        kit.check_media("vfat", 2**32 - 1)
        with self.assertRaisesRegex(ValueError, "single-file"):
            kit.check_media("vfat", 2**32)
        kit.check_media("ntfs", 2**34)

    def test_dotenv_preserves_quoting_and_component_boundaries(self):
        text = 'ROOT="/old/data" # host\nOTHER=/oldish\nKEY=opaque/old\n'
        self.assertEqual(
            kit.remap_env(text, {"/old": "/srv"}),
            'ROOT="/srv/data" # host\nOTHER=/oldish\nKEY=opaque/old\n',
        )

    def test_transaction_remaps_host_side_only(self):
        cfg = {
            "HostConfig": {
                "Binds": ["/old/docs:/old/docs:ro", "vault:/db"],
                "Mounts": [{"Type": "bind", "Source": "/old", "Target": "/old"}],
            }
        }
        with patch(
            "kit.mysql", side_effect=["2\t" + json.dumps(cfg).encode().hex(), ""]
        ) as sql:
            kit.rewrite_db({"/old": "/srv"}, "none", [])
        updated = json.loads(
            bytes.fromhex(sql.call_args.args[0].split("X'")[1].split("'")[0])
        )
        self.assertEqual(
            updated["HostConfig"]["Binds"], ["/srv/docs:/old/docs:ro", "vault:/db"]
        )
        self.assertEqual(updated["HostConfig"]["Mounts"][0]["Target"], "/old")
        self.assertIn("COMMIT", sql.call_args.args[0])
        self.assertIn("browse_only", sql.call_args.args[0])

    def test_archive_rejects_partial_and_symlink_traversal(self):
        path = self.root / "test.tar"
        with tarfile.open(path, "w") as out:
            entry = tarfile.TarInfo("data")
            entry.size = 1
            out.addfile(entry, io.BytesIO(b"x"))
        kit.archive_check(path)
        with path.open("r+b") as out:
            out.truncate(1024)
        with self.assertRaisesRegex(ValueError, "Truncated"):
            kit.archive_check(path)
        with tarfile.open(path, "w") as out:
            link = tarfile.TarInfo("a")
            link.type, link.linkname = tarfile.SYMTYPE, "/etc"
            out.addfile(link)
            out.addfile(tarfile.TarInfo("a/passwd"))
        with self.assertRaisesRegex(ValueError, "through a link"):
            kit.archive_check(path)

    def test_external_bind_relocation_never_targets_original(self):
        plan = {
            "project": "/opt/project-nomad",
            "records": [
                {"kind": "bind", "source": "/srv/custom", "tar": "data-003.tar"}
            ],
        }
        targets = destinations(plan, self.root / "restore")
        self.assertEqual(targets["/srv/custom"], str(self.root / "restore-data-003"))

    def test_curated_membership(self):
        self.assertTrue(rag.approved("/app/storage/kb_uploads/me.txt", "", set()))
        self.assertTrue(
            rag.approved(
                "/app/storage/zim/medicine_en_2026-01.zim", "", {"medicine_en"}
            )
        )
        self.assertFalse(
            rag.approved("/app/storage/zim/wikipedia_en_all.zim", "reference", set())
        )

    def test_split_seek_crosses_boundary_and_missing_part_fails(self):
        path = self.root / "data.tar"
        for i, data in enumerate((b"abcd", b"efgh", b"ij")):
            (self.root / f"data.tar.part-{i:06d}").write_bytes(data)
        reader = Reader(path)
        self.addCleanup(reader.close)
        reader.seek(3)
        self.assertEqual(reader.read(5), b"defgh")
        reader.seek(-3, os.SEEK_END)
        self.assertEqual(reader.read(), b"hij")
        reader.close()
        parts(path)[1].unlink()
        with self.assertRaisesRegex(ValueError, "Missing"):
            Reader(path)

    def test_split_tar_roundtrip_with_modes_and_links(self):
        source, target = self.root / "source", self.root / "target"
        source.mkdir()
        target.mkdir()
        data = source / "private"
        data.write_bytes(os.urandom(4000))
        data.chmod(0o600)
        (source / "link").symlink_to("private")
        os.link(data, source / "hard")
        archive = self.root / "payload.tar"
        save(["tar", "-cf", "-", "-C", source, "."], archive, 1024)
        kit.archive_check(archive)
        feed(["tar", "-xpf", "-", "-C", target], archive)
        self.assertEqual((target / "link").read_bytes(), data.read_bytes())
        self.assertEqual((target / "private").stat().st_mode & 0o777, 0o600)
        self.assertTrue(os.path.samefile(target / "private", target / "hard"))


if __name__ == "__main__":
    unittest.main()
