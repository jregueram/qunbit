"""Comportamiento del HP, clientes y contenido de una entrega de Render."""

import hashlib
import io
import json
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import os
from pathlib import Path
import shutil
import subprocess
import venv
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from scripts import package
from scripts.publish_android import ORIGIN, committed_source, ready_revision, verified_online, versioned_manifest


class Release(unittest.TestCase):
    def test_functional_commit_without_marker_uses_committed_files_even_with_dirty_worktree(self):
        # The fixture has no remotes. Keep host signing policies and injected
        # credential helpers out of all Git subprocesses, including the hook.
        isolated_git = {"GIT_CONFIG_COUNT": "0", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        with patch.dict(os.environ, isolated_git), TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir)
            def git(*args):
                result = subprocess.run(["git", "-C", repo, *args], capture_output=True,
                                        text=True, encoding="utf-8", errors="replace")
                self.assertEqual(result.returncode, 0, f"git {args[0]}: {result.stderr.strip()}")
            git("init", "-b", "main")
            git("config", "user.name", "Qunbit tests")
            git("config", "user.email", "test@example.invalid")
            # Run the installed hook with the real interpreter and a network-free publisher.
            if os.name == "nt":
                (repo / ".githooks").mkdir()
                shutil.copyfile(package.ROOT / ".githooks/post-commit", repo / ".githooks/post-commit")
                (repo / "scripts").mkdir()
                (repo / "scripts/publish_android.py").write_text(
                    "from pathlib import Path\nimport sys\n"
                    f"sys.path.insert(0, {str(package.ROOT)!r})\n"
                    "from scripts.publish_android import ready_revision\n"
                    "rev = ready_revision(Path.cwd())\n"
                    "if rev: Path('hook-observed').write_text(rev)\n", encoding="utf-8"
                )
                venv.EnvBuilder(with_pip=False).create(repo / ".venv")
                git("config", "core.hooksPath", ".githooks")
            (repo / ".tools").mkdir()
            (repo / ".tools/fixture").write_text("ok")
            (repo / "dashboard").mkdir()
            app = repo / "dashboard/app.js"
            app.write_text("committed")
            git("add", "dashboard/app.js")
            git("commit", "-m", "Interfaz de prueba")
            revision = ready_revision(repo)
            self.assertTrue(revision)
            if os.name == "nt":
                self.assertEqual((repo / "hook-observed").read_text(), revision)
            app.write_text("unfinished")
            with committed_source(repo, revision) as src:
                self.assertEqual((src / "dashboard/app.js").read_text(), "committed")
                self.assertEqual((src / ".tools/fixture").read_text(), "ok")
            self.assertEqual(app.read_text(), "unfinished")
            self.assertTrue((repo / ".tools/fixture").exists())
            (repo / "README.md").write_text("documentation")
            git("add", "README.md")
            git("commit", "-m", "Documentación")
            self.assertIsNone(ready_revision(repo))
            if os.name == "nt":
                self.assertEqual((repo / "hook-observed").read_text(), revision)

    def test_delivery_requires_public_binary_matching_the_announced_version(self):
        body = b"signed-fixture"
        meta = {"versionCode": 12, "versionName": "1.1.0-beta.4",
                "size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
        for content, redirect, accepted in (
            (body, "qunbit-12.apk", True), (b"incorrect", "qunbit-12.apk", False),
            (body, "qunbit-11.apk", False),
        ):
            with self.subTest(redirect=redirect, accepted=accepted):
                artifact = io.BytesIO(content)
                artifact.url = ORIGIN + "/android/" + redirect
                with patch("scripts.publish_android.urlopen", side_effect=[io.BytesIO(json.dumps(meta).encode()), artifact]):
                    self.assertEqual(verified_online(meta), accepted)

    def test_release_advances_installed_beta_or_uses_declared_new_series(self):
        xml = '<manifest android:versionCode="11" android:versionName="1.1.0-beta.3"/>'
        latest = {"versionCode": 11, "versionName": "1.1.0-beta.3"}
        self.assertEqual(versioned_manifest(xml, latest), '<manifest android:versionCode="12" android:versionName="1.1.0-beta.4"/>')
        new_series = '<manifest android:versionCode="20" android:versionName="1.2.0"/>'
        self.assertEqual(versioned_manifest(new_series, latest), new_series)
        with self.assertRaises(ValueError):
            versioned_manifest(xml, {"versionCode": 13, "versionName": "1.1.0"})

    def test_owner_pc_client_and_local_modes(self):
        loader = SourceFileLoader(
            "qunbit_launcher_test", str(package.ROOT / "Qunbit.pyw")
        )
        app = module_from_spec(spec_from_loader(loader.name, loader))
        loader.exec_module(app)
        public = "https://qunbit-release-test.example-tailnet.ts.net"
        with (
            TemporaryDirectory() as temp,
            patch.dict(os.environ, {"QUNBIT_PUBLIC_ORIGIN": ""}),
            patch.object(app, "start_local_services") as engine,
            patch.object(app, "start_if_configured") as connector,
            patch.object(app, "confirm_start", return_value=True) as confirm,
            patch.object(app, "open_panel") as panel,
            patch.object(app, "shutdown") as shutdown,
            patch.object(app, "wait_for_shutdown") as wait,
        ):
            app.ROOT = Path(temp)
            origin = app.ROOT / "config/public-origin.txt"
            origin.parent.mkdir()
            origin.write_text("")
            app.run([])
            engine.assert_called_once()
            shutdown.assert_called_once_with()
            wait.assert_not_called()
            connector.assert_not_called()
            self.assertEqual(panel.call_args.args, (app.LOCAL_ORIGIN,))
            self.assertTrue(panel.call_args.kwargs["local"])
            confirm.assert_called_with(True)
            engine.reset_mock()
            origin.write_text(public)
            app.run([])
            engine.assert_not_called()
            connector.assert_not_called()
            self.assertEqual(panel.call_args.args, (public,))
            self.assertFalse(panel.call_args.kwargs["local"])
            confirm.assert_called_with(False)
            profile = app.ROOT / ".tools/qunbit-tailnet"
            (profile / "android").mkdir(parents=True)
            meta = {"versionCode": 85, "versionName": "2.0.0-beta.34"}
            (profile / "android/latest.json").write_text(json.dumps(meta))
            (app.ROOT / ".tools/approved-android.json").write_text(json.dumps({
                "channel": "tailnet", "origin": public, "apk": meta}))
            engine.reset_mock()
            connector.reset_mock()
            origin.write_text(public)
            app.run([])
            engine.assert_called_once()
            connector.assert_called_once_with(app.ROOT, public)
            self.assertEqual(panel.call_args.args, (app.LOCAL_ORIGIN,))
            self.assertEqual(panel.call_args.kwargs["relay"], public)
            # Old Render origins must not launch an owner or a remote client.
            engine.reset_mock()
            connector.reset_mock()
            origin.write_text("https://qunbit-release-test.onrender.com")
            with self.assertRaises(ValueError):
                app.run([])
            engine.assert_not_called()
            connector.assert_not_called()
            origin.write_text(public)
            engine.reset_mock()
            connector.reset_mock()
            panel.reset_mock()
            confirm.return_value = False
            app.run([])
            engine.assert_not_called()
            connector.assert_not_called()
            panel.assert_not_called()
            confirm.reset_mock()
            shutdown.reset_mock()
            app.run(["--solo-motor"])
            wait.assert_called_once_with()
            shutdown.assert_called_once_with()
            engine.assert_called_once()
            connector.assert_called_once()
            confirm.assert_not_called()
            panel.assert_not_called()
            (app.ROOT / "data").mkdir()
            with (
                patch.dict(os.environ, {"QUNBIT_PUBLIC_ORIGIN": public}),
                patch.object(app, "spawn") as proc,
            ):
                app.start_local_process("python", ["-m", "backend.server"])
                self.assertEqual(
                    proc.call_args.kwargs["env"]["QUNBIT_PUBLIC_ORIGIN"],
                    app.LOCAL_ORIGIN,
                )

    def test_minimal_portal_and_matching_public_apk(self):
        with TemporaryDirectory() as temp, io.BytesIO() as raw:
            dist = Path(temp)
            with ZipFile(raw, "w") as src:
                for name in package.PORTAL:
                    src.writestr(name, (package.ROOT / name).read_bytes())
                src.writestr("config/public-origin.txt", "")
                src.writestr("backend/server.py", "fixture")
            with ZipFile(dist / package.APK, "w") as apk:
                for name in package.DASHBOARD:
                    apk.writestr(
                        "assets/terminal/" + name.removeprefix("dashboard/"),
                        (package.ROOT / name).read_bytes(),
                    )
                for name in ("AndroidManifest.xml", "resources.arsc", "classes.dex"):
                    apk.writestr(name, b"fixture")
            metadata = {"versionCode": 12, "versionName": "test", "size": (dist / package.APK).stat().st_size,
                        "sha256": hashlib.sha256((dist / package.APK).read_bytes()).hexdigest()}
            with ZipFile(raw) as src, patch.object(package.android_release, "describe", return_value=metadata):
                package.package(dist, src, "test-revision")
            with (
                ZipFile(dist / package.GATEWAY) as portal,
                ZipFile(dist / package.RELEASE) as release,
            ):
                location = package.android_release.DIRECTORY + "/"
                self.assertEqual(set(portal.namelist()), package.PORTAL | {location + "latest.json", location + "qunbit-12.apk"})
                self.assertEqual(portal.read(location + "latest.json"), package.android_release.encode(metadata))
                self.assertEqual(portal.read(location + "qunbit-12.apk"), (dist / package.APK).read_bytes())
                self.assertEqual(release.read("REVISION.txt"), b"test-revision\n")
                self.assertEqual(
                    release.read("dist/" + package.GATEWAY),
                    (dist / package.GATEWAY).read_bytes(),
                )
            sums = (dist / "SHA256SUMS.txt").read_text().splitlines()
            for line in sums:
                digest, name = line.split("  ")
                self.assertEqual(
                    digest, hashlib.sha256((dist / name).read_bytes()).hexdigest()
                )
            previous = (dist / package.RELEASE).read_bytes()
            with ZipFile(dist / package.APK, "a") as apk:
                apk.writestr("res/raw/qunbit_lan_ca.der", b"fixture")
            with ZipFile(raw) as src, self.assertRaisesRegex(ValueError, "privada"):
                package.package(dist, src, "test")
            self.assertEqual((dist / package.RELEASE).read_bytes(), previous)
            for bad in (
                ".tools/qunbit-render/device.token",
                "database/identity.sqlite3",
                "backend/.env",
                "credentials/service.token",
                "docs/SPOT_SIGNAL_INCIDENTS.json",
                "incidentes-repetidos.json",
                "infrastructure/render/gateway/node_modules/ws/package.json",
            ):
                with self.subTest(path=bad), self.assertRaises(ValueError):
                    package.check_path(bad)

    def test_renamed_personal_report_is_not_distributable(self):
        import gzip

        with io.BytesIO() as raw:
            with ZipFile(raw, "w") as src:
                src.writestr("docs/other.json.gz", gzip.compress(b'{"recibos_normalizados":[]}'))
                src.writestr("docs/other.md", "# Informe privado de la cartera paper del titular")
                src.writestr("docs/renamed.json", '{"capital_movements":[],"operations":[]}')
                src.writestr("docs/recuperado.txt", '{"recibos_normalizados":[]}')
                src.writestr("docs/manual.txt", b"texto\n-----BEGIN PRIVATE KEY-----\nfixture\n")
                src.writestr("docs/ohlc.json", '{"velas":[]}')
            with ZipFile(raw) as src:
                for name in ("docs/other.json.gz", "docs/other.md", "docs/renamed.json", "docs/recuperado.txt"):
                    with self.subTest(path=name), self.assertRaisesRegex(ValueError, "privado"):
                        package.check_content(src, name)
                package.check_content(src, "docs/ohlc.json")
                with self.assertRaisesRegex(ValueError, "clave privada"):
                    package.check_content(src, "docs/manual.txt")

    def test_android_release_preserves_immutable_versions_and_rejects_downgrade(self):
        release = package.android_release
        with TemporaryDirectory() as temp:
            relay = Path(temp)
            directory = relay / release.DIRECTORY
            directory.parent.mkdir(parents=True)
            (directory.parent / "server.mjs").touch()
            apk = relay / "app.apk"
            apk.write_bytes(b"first")
            metadata = {"versionCode": 10, "versionName": "first"}
            with patch.object(release, "describe", return_value=metadata):
                release.stage(apk, relay)
                release.stage(apk, relay)
                apk.write_bytes(b"second")
                with self.assertRaisesRegex(ValueError, "otro APK"):
                    release.stage(apk, relay)
                self.assertEqual((directory / "qunbit-10.apk").read_bytes(), b"first")
                metadata.update(versionCode=11, versionName="second")
                release.stage(apk, relay)
                metadata["versionCode"] = 10
                with self.assertRaisesRegex(ValueError, "superior"):
                    release.stage(apk, relay)
            self.assertEqual((directory / "qunbit-11.apk").read_bytes(), b"second")
            self.assertIn(b'"versionCode": 11', (directory / "latest.json").read_bytes())


if __name__ == "__main__":
    unittest.main()
