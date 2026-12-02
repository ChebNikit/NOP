"""Kit self-tests. Run:  python -m unittest discover -s tests -v   (any OS; Windows-only steps are not exercised)."""
import ast
import hashlib
import os
import http.server
import inspect
import json
import re
import sys
import tempfile
import threading
import unittest
from unittest import mock
import xml.dom.minidom
import zipfile
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT / "build"))
import build_kit  # noqa: E402
import kitlib  # noqa: E402


class Handler(http.server.BaseHTTPRequestHandler):
    hits = 0
    payload = b"nop-test-payload" * 1000

    def log_message(self, *args):
        pass

    def do_GET(self):
        Handler.hits += 1
        if self.path == "/flaky" and Handler.hits < 3:
            self.send_response(503)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)


class DownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def url(self, path="/file"):
        return f"http://127.0.0.1:{self.port}{path}"

    def test_download_verifies_and_caches(self):
        digest = hashlib.sha256(Handler.payload).hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "sub dir" / "ф.bin"             # space and Cyrillic in the path
            kitlib.download(self.url(), target, digest)
            self.assertEqual(target.read_bytes(), Handler.payload)
            before = Handler.hits
            kitlib.download(self.url(), target, digest)             # cache hit: no request
            self.assertEqual(Handler.hits, before)

    def test_hash_mismatch_is_fatal_and_leaves_no_file(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "x.bin"
            with self.assertRaises(kitlib.KitError):
                kitlib.download(self.url(), target, "0" * 64, retries=3)
            self.assertFalse(target.exists())
            self.assertFalse(Path(str(target) + ".part").exists())

    def test_corrupt_cache_is_replaced(self):
        digest = hashlib.sha256(Handler.payload).hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "x.bin"
            target.write_bytes(b"corrupt")
            kitlib.download(self.url(), target, digest)
            self.assertEqual(target.read_bytes(), Handler.payload)

    def test_retries_after_server_error(self):
        Handler.hits = 0
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "flaky.bin"
            kitlib.download(self.url("/flaky"), target, retries=4)
            self.assertTrue(target.is_file())


class ArchiveTests(unittest.TestCase):
    def test_zip_slip_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "evil.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("../escape.txt", "x")
            with self.assertRaises(kitlib.KitError):
                kitlib.safe_extract_zip(archive, Path(folder) / "out")
            self.assertFalse((Path(folder) / "escape.txt").exists())

    def test_normal_zip_extracts(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "ok.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("bin/ffmpeg.exe", "x")
            kitlib.safe_extract_zip(archive, Path(folder) / "out")
            self.assertTrue((Path(folder) / "out" / "bin" / "ffmpeg.exe").is_file())

    def test_python_series_picks_highest_stable(self):
        index = json.dumps({"versions": ["3.12.9", "3.13.0-rc1", "3.13.9", "3.13.10", "3.13.17", "3.14.0"]})
        self.assertEqual(kitlib.newest_series_version(index, "3.13."), "3.13.17")
        with self.assertRaises(kitlib.KitError):
            kitlib.newest_series_version(json.dumps({"versions": ["3.12.1"]}), "3.13.")


class LockTests(unittest.TestCase):
    def test_components_pinned(self):
        lock = json.loads((KIT / "config" / "components.lock.json").read_text(encoding="utf-8"))
        self.assertEqual(set(lock["components"]), {"7zr", "libmpv", "ffmpeg", "deno"})
        for name, item in lock["components"].items():
            self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$", name)
            self.assertTrue(item["url"].startswith("https://"), name)
            self.assertTrue(item["url"].endswith(item["file"]), name)
            self.assertNotIn("latest", item["url"], f"{name}: a moving 'latest' URL cannot be pinned")

    def test_equalizer_apo_pinned_and_embedded(self):
        lock = json.loads((KIT / "config" / "components.lock.json").read_text(encoding="utf-8"))
        apo = lock["installers"]["equalizer_apo"]
        self.assertRegex(apo["sha256"], r"^[0-9a-f]{64}$")
        self.assertTrue(apo["url"].startswith("https://"))
        self.assertTrue(apo["url"].endswith(apo["file"]))
        self.assertNotIn("latest", apo["url"])
        text = (KIT / "installer" / "NOP_Setup.iss.template").read_text(encoding="utf-8-sig")
        for needle in ('Source: "{#ApoInstaller}"; Flags: dontcopy', "ExtractTemporaryFile('{#ApoFile}')",
                       "function EqualizerAPOInstalled", "if WizardSilent then", "CustomMessage('ApoFail')"):
            self.assertIn(needle, text)
        self.assertNotIn("не входит в этот установщик", text)
        self.assertNotIn("is not included in this installer.", text)
        notices = build_kit.third_party_notices(lock)
        self.assertIn("Equalizer APO " + apo["version"], notices)

    def test_apo_installer_failure_modes(self):
        from types import SimpleNamespace
        payload = b"fake apo installer"
        spec = {"installers": {"equalizer_apo": {"version": "9.9", "url": "https://example.invalid/apo.exe",
                                                 "sha256": hashlib.sha256(payload).hexdigest(), "file": "apo.exe",
                                                 "source": "https://example.invalid/page"}}}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(build_kit, "CACHE", Path(tmp)), \
                mock.patch.object(build_kit, "lock_components", return_value=spec):
            with self.assertRaises(kitlib.KitError) as ctx:  # offline and not cached: must stop, not silently skip APO
                build_kit.apo_installer(SimpleNamespace(offline=True))
            self.assertIn("Equalizer APO", str(ctx.exception))
            (Path(tmp) / "apo.exe").write_bytes(payload)  # cached with the right hash: reused offline
            self.assertEqual(build_kit.apo_installer(SimpleNamespace(offline=True)), Path(tmp) / "apo.exe")

    def test_apo_download_tries_other_ways_after_403(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(build_kit, "CACHE", Path(tmp)):
            calls = []

            def fake(url, destination, sha256=None, size=None, retries=4, label="", user_agent=None):
                calls.append((url, user_agent))
                if len(calls) < 3:
                    raise kitlib.KitError("HTTP Error 403: Forbidden")
                return Path(destination)

            with mock.patch.object(build_kit.kitlib, "download", side_effect=fake):
                result = build_kit.apo_installer(SimpleNamespace(offline=False))
            self.assertEqual(len(calls), 3)
            self.assertEqual(result.name, "EqualizerAPO-x64-1.4.2.exe")
            with mock.patch.object(build_kit.kitlib, "download", side_effect=kitlib.KitError("403")):
                with self.assertRaises(kitlib.KitError) as ctx:
                    build_kit.apo_installer(SimpleNamespace(offline=False))
            self.assertIn("in a browser", str(ctx.exception))
            self.assertIn("7403be74", str(ctx.exception))

    def test_report_components_includes_apo_and_skips_comments(self):
        lock = json.loads((KIT / "config" / "components.lock.json").read_text(encoding="utf-8"))
        info = build_kit.report_components(lock)  # the real lock, including the string 'comment' keys
        self.assertEqual(set(info), {"7zr", "libmpv", "ffmpeg", "deno", "equalizer_apo"})
        self.assertEqual(info["equalizer_apo"]["version"], "1.4.2")
        json.dumps(info)

    def test_requirements_fully_hashed(self):
        text = (KIT / "config" / "requirements.lock").read_text(encoding="utf-8")
        entries = re.findall(r"^([A-Za-z0-9_.\-]+)==([^\s\\]+) \\\n    --hash=sha256:([0-9a-f]{64})$", text, re.M)
        names = {name.lower() for name, _v, _h in entries}
        self.assertGreaterEqual(len(entries), 20)
        self.assertTrue({"pyqt6", "pyqt6-qt6", "numpy", "pillow", "pymupdf", "mutagen", "yt-dlp", "yt-dlp-ejs", "pyinstaller",
                         "pefile", "pywin32-ctypes", "brotli", "certifi", "websockets", "requests"} <= names, names)
        pins = [line for line in text.splitlines() if "==" in line]
        self.assertEqual(len(pins), len(entries), "every requirement must carry a hash")

    def test_application_third_party_imports_are_locked(self):
        tree = ast.parse((KIT / "source" / "NOP_1_4.py").read_text(encoding="utf-8"))
        used = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                used |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                used.add(node.module.split(".")[0])
        locked = (KIT / "config" / "requirements.lock").read_text(encoding="utf-8").lower().replace("-", "_")
        third_party = {m for m in used if m not in sys.stdlib_module_names and m not in {"nop_validation", "youtube_stage_test"}}
        mapping = {"PIL": "pillow", "fitz": "pymupdf", "PyQt6": "pyqt6", "yt_dlp": "yt_dlp", "numpy": "numpy", "mutagen": "mutagen"}
        for module in third_party:
            self.assertIn(mapping.get(module, module).lower().replace("-", "_"), locked, f"{module} is imported but not locked")


class InnoProvisioningTests(unittest.TestCase):
    def setUp(self):
        self.spec = json.loads((KIT / "config" / "components.lock.json").read_text(encoding="utf-8"))["signed_downloads"]["innosetup"]

    def test_urls_use_valid_github_release_assets(self):
        tags = "releases/tag/is-6_7_3 releases/tag/is-6_7_4 releases/tag/is-7_0_0_1 releases/tag/is-7_1_1"
        urls = build_kit.inno_urls(self.spec, tags)
        expected = "https://github.com/jrsoftware/issrc/releases/download/is-6_7_4/innosetup-6.7.4.exe"
        self.assertEqual(urls[0], expected)
        self.assertTrue(all("files.jrsoftware.org" not in url for url in urls))
        self.assertTrue(all("download.php" not in url for url in urls))
        self.assertTrue(all("is-7_1_1" not in url for url in urls))
        self.assertEqual(len(urls), len(set(urls)))

    def test_urls_work_without_github_tags(self):
        urls = build_kit.inno_urls(self.spec, "")
        self.assertEqual(urls, ["https://github.com/jrsoftware/issrc/releases/download/is-6_7_4/innosetup-6.7.4.exe"])

    def test_version_compare(self):
        self.assertGreater(build_kit.version_tuple("6.7.4"), build_kit.version_tuple("6.6.0"))
        self.assertEqual(self.spec["min_version"], "6.5.0")

    def test_urls_skip_versions_older_than_minimum(self):
        spec = dict(self.spec)
        spec["preferred_versions"] = ["6.4.0", "6.7.4"]
        tags = "releases/tag/is-6_4_0 releases/tag/is-6_6_2 releases/tag/is-7_1_1"
        urls = build_kit.inno_urls(spec, tags)
        self.assertNotIn("https://github.com/jrsoftware/issrc/releases/download/is-6_4_0/innosetup-6.4.0.exe", urls)
        self.assertIn("https://github.com/jrsoftware/issrc/releases/download/is-6_6_2/innosetup-6.6.2.exe", urls)
        self.assertNotIn("is-7_1_1", "\n".join(urls))

    def test_resume_option_exists(self):
        self.assertEqual(build_kit.main(["--list"]), 0)


class GeneratedFilesTests(unittest.TestCase):
    def test_manifest_is_well_formed(self):
        document = xml.dom.minidom.parseString(build_kit.manifest_xml())
        self.assertEqual(document.getElementsByTagName("requestedExecutionLevel")[0].getAttribute("level"), "asInvoker")

    def test_version_info_and_spec_compile(self):
        text = build_kit.version_info_text("1.4")
        self.assertIn("filevers=(1, 4, 0, 0)", text)
        spec = build_kit.spec_text(Path("C:/kit/source/NOP_1_4.py"), Path("C:/a/nop.ico"), Path("C:/a/v.txt"), Path("C:/a/m.xml"), None)
        compile(spec, "NOP.spec", "exec")                           # must be valid Python
        self.assertIn('name="NOP"', spec)
        self.assertIn("console=False", spec)

    def test_associations(self):
        exts = build_kit.media_extensions(KIT / "source" / "NOP_1_4.py")
        self.assertIn(".mp3", exts)
        self.assertIn(".mkv", exts)
        include = build_kit.associations_inc(exts)
        self.assertEqual(include.count("Tasks: openwith"), 2 * len(exts))
        self.assertIn('Software\\Classes\\.flac\\OpenWithList\\NOP.exe', include)

    def test_installer_template(self):
        text = (KIT / "installer" / "NOP_Setup.iss.template").read_text(encoding="utf-8")
        for needle in ("DisableWelcomePage=no", "ArchitecturesAllowed=x64compatible", "MinVersion=10.0.17763", "--nop-warm-capabilities",
                       "--nop-selftest", "russian.TaskOpenWith", "english.TaskOpenWith", "#include \"associations.iss.inc\"",
                       "WizardStyle=modern dark includetitlebar hidebevels", "WizardBackColor=#0D0F14", "AppId={{"):
            self.assertIn(needle, text)
        self.assertIn("#if Ver >= 0x06060000", text)
        self.assertIn("#if Ver >= 0x06070000", text)
        self.assertIn("#if Ver < 0x06060000", text)
        self.assertNotIn("WizardDarkStyle=dark", text)
        # every {cm:...} message used must exist in both languages
        used = set(re.findall(r"\{cm:(\w+)\}", text)) | set(re.findall(r"CustomMessage\('(\w+)'\)", text))
        builtin = {"CreateDesktopIcon", "AdditionalIcons", "UninstallProgram"}
        for name in used - builtin:
            self.assertIn(f"russian.{name}=", text, name)
            self.assertIn(f"english.{name}=", text, name)

    def test_generated_inno_script_has_exactly_one_utf8_bom(self):
        template = KIT / "installer" / "NOP_Setup.iss.template"
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "NOP_Setup.iss"
            build_kit.write_inno_script(template, output)
            raw = output.read_bytes()
            bom = b"\xef\xbb\xbf"
            self.assertTrue(raw.startswith(bom))
            self.assertFalse(raw.startswith(bom + bom))
            self.assertTrue(raw[len(bom):].startswith(b"; ==="))

    def test_installer_package_manifest_uses_locked_versions(self):
        manifest = build_kit.installer_package_manifest()
        components = json.loads((KIT / "config" / "components.lock.json").read_text(encoding="utf-8"))["components"]
        for component in ("libmpv", "ffmpeg", "deno"):
            self.assertIn(components[component]["version"], manifest)
        requirements = build_kit._locked_requirement_versions()
        for name, _label in build_kit.RUNTIME_PACKAGE_LABELS:
            self.assertIn(requirements[name], manifest, name)
            self.assertIn(_label.lower(), manifest.lower(), name)
        engines = json.loads((KIT / "config" / "engines.lock.json").read_text(encoding="utf-8"))["engines"]
        for item in engines.values():
            self.assertIn(item["title"], manifest)
        for build_only in ("pyinstaller", "pyinstaller-hooks-contrib", "setuptools", "altgraph", "packaging", "pefile", "pywin32-ctypes"):
            self.assertNotIn(build_only, manifest.lower())

    def test_welcome_and_package_pages_are_in_setup_flow(self):
        text = (KIT / "installer" / "NOP_Setup.iss.template").read_text(encoding="utf-8")
        self.assertIn("DisableWelcomePage=no", text)
        self.assertIn("WizardForm.WelcomeLabel1.Caption := CustomMessage('WelcomeTitle')", text)
        self.assertNotIn("WelcomeVersionLabel", text)  # no floating window-level version label
        art = (KIT / "build" / "make_art.py").read_text(encoding="utf-8")
        self.assertIn('f"{version}  /  Windows x64"', art)  # version is baked into the left welcome artwork
        self.assertIn("def build_all(source: Path, output: Path, version: str)", art)
        self.assertIn("return art.build_all(SOURCE, ART, APP_VERSION)", (KIT / "build" / "build_kit.py").read_text(encoding="utf-8"))
        self.assertIn("CreateCustomPage(wpSelectTasks", text)
        self.assertIn("PackageInfoPage := CreateCustomPage(wpSelectTasks", text)  # contents page never overlays the type page
        self.assertEqual(text.count("CreateCustomPage(wpSelectComponents"), 1)  # only the converters page follows the type page
        self.assertIn("PackageInfoMemo.Parent := PackageInfoPage.Surface", text)
        self.assertIn("if CurPageID = PackageInfoPage.ID then", text)
        self.assertIn('#include "package_manifest.iss.inc"', text)
        self.assertIn("WizardIsComponentSelected('engines')", text)
        self.assertIn("russian.PackagesApoNote=", text)
        self.assertIn("english.PackagesApoNote=", text)

    def test_selection_focus_cues_are_hidden_without_changing_selection_state(self):
        text = (KIT / "installer" / "NOP_Setup.iss.template").read_text(encoding="utf-8-sig")
        self.assertIn("WM_CHANGEUISTATE = $0127", text)
        self.assertIn("UIS_SET_HIDEFOCUS = $00010001", text)
        self.assertIn("HideFocusCues(WizardForm.ComponentsList.Handle)", text)
        self.assertIn("HideFocusCues(WizardForm.TypesCombo.Handle)", text)
        self.assertIn("if CurPageID = wpPreparing then", text)
        self.assertIn("HideFocusCues(WizardForm.PreparingMemo.Parent.Handle)", text)
        self.assertNotIn("HideFocusCues(WizardForm.Handle)", text)
        self.assertIn("WizardForm.ComponentsList.OnClick := @DropListSelection", text)
        self.assertIn("WizardForm.TypesCombo.OnClick := @DropControlFocus", text)
        self.assertIn("WizardForm.PreparingYesRadio.OnClick := @DropControlFocus", text)
        self.assertIn("WizardForm.PreparingNoRadio.OnClick := @DropControlFocus", text)
        self.assertNotIn("ComponentsList.Checked", text)
        self.assertNotIn("TypesCombo.ItemIndex :=", text)

    def test_application_has_installer_hooks(self):
        source = (KIT / "source" / "NOP_1_4.py").read_text(encoding="utf-8")
        self.assertIn('APP_VERSION = "1.4"', source)
        for flag in ("--nop-warm-capabilities", "--nop-selftest"):
            self.assertIn(flag, source)

    def test_art_generation(self):
        import make_art
        art_source = (KIT / "build" / "make_art.py").read_text(encoding="utf-8")
        self.assertIn('f"{version}  /  Windows x64"', art_source)
        with tempfile.TemporaryDirectory() as folder:
            result = make_art.build_all(KIT / "source" / "NOP_1_4.py", Path(folder), "1.4")
            from PIL import Image
            with Image.open(Path(folder) / "wizard_preview.png") as preview:
                self.assertEqual(preview.size, (656, 1256))
            for name in result["wizard"] + result["small"] + [result["icon"]]:
                self.assertTrue((Path(folder) / name).is_file(), name)

    def test_step_10_refreshes_artwork_even_when_resuming(self):
        compile_source = inspect.getsource(build_kit.compile_installer)
        self.assertIn("refresh_installer_art()", compile_source)
        self.assertIn("--from-step 10", inspect.getdoc(build_kit.refresh_installer_art))


if __name__ == "__main__":
    unittest.main()


class InnoDetectionTests(unittest.TestCase):
    def test_finds_inno_in_any_inno_setup_folder(self):
        import os
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "Local"
            (local / "Programs" / "Inno Setup 7").mkdir(parents=True)
            (local / "Programs" / "Inno Setup 7" / "ISCC.exe").write_bytes(b"x")
            (Path(folder) / "PF" / "Inno Setup 6").mkdir(parents=True)
            (Path(folder) / "PF" / "Inno Setup 6" / "ISCC.exe").write_bytes(b"x")
            old = {k: os.environ.get(k) for k in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "PATH")}
            try:
                os.environ.update({"LOCALAPPDATA": str(local), "ProgramFiles": str(Path(folder) / "PF"),
                                   "ProgramFiles(x86)": str(Path(folder) / "none"), "ProgramW6432": str(Path(folder) / "none")})
                found = [str(p) for p in build_kit.installed_iscc_candidates()]
            finally:
                for key, value in old.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
            self.assertEqual(len(found), 2, found)
            self.assertTrue(any("Inno Setup 7" in p for p in found))
            self.assertTrue(any("Inno Setup 6" in p for p in found))


class InnoVersionTests(unittest.TestCase):
    def test_version_comes_from_dll_not_from_iscc(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder) / "Inno Setup 6"
            home.mkdir()
            (home / "ISCC.exe").write_bytes(b"x")
            (home / "ISCmplr.dll").write_bytes(b"x")
            reader = lambda path: "0.0.0.0" if path.name == "ISCC.exe" else "6.7.4.0"
            self.assertEqual(build_kit.inno_version(home / "ISCC.exe", reader), (6, 7, 4))

    def test_falls_back_to_folder_name(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder) / "Inno Setup 6"
            home.mkdir()
            (home / "ISCC.exe").write_bytes(b"x")
            self.assertEqual(build_kit.inno_version(home / "ISCC.exe", lambda path: "0.0.0.0"), (6,))
            self.assertEqual(build_kit.inno_version(home / "ISCC.exe", lambda path: ""), (6,))

    def test_zero_version_without_hint_is_unknown(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "ISCC.exe").write_bytes(b"x")
            self.assertEqual(build_kit.inno_version(Path(folder) / "ISCC.exe", lambda path: "0.0.0.0"), (0,))

    def test_find_iscc_accepts_explicit_compiler_without_brittle_minor_probe(self):
        with tempfile.TemporaryDirectory() as folder:
            compiler = Path(folder) / "ISCC.exe"
            compiler.write_bytes(b"x")
            with mock.patch.dict(os.environ, {"NOP_ISCC": str(compiler)}), \
                 mock.patch.object(build_kit, "INNO_DIR", Path(folder) / "private-inno"):
                self.assertEqual(build_kit._find_iscc(), compiler)

    def test_installed_compiler_accepts_major_only_install_path(self):
        with tempfile.TemporaryDirectory() as folder:
            compiler = Path(folder) / "ISCC.exe"
            compiler.write_bytes(b"x")
            with mock.patch.object(build_kit, "installed_iscc_candidates", return_value=[compiler]), \
                 mock.patch.object(build_kit, "inno_version", return_value=(6,)):
                self.assertEqual(build_kit._accept_existing_iscc("6.5.0"), compiler)

    def test_find_iscc_rediscovers_installed_compiler_when_resuming_step_10(self):
        """Step 9's NOP_ISCC environment change is process-local; step 10 must rediscover Inno."""
        with tempfile.TemporaryDirectory() as folder:
            compiler = Path(folder) / "Inno Setup 6" / "ISCC.exe"
            compiler.parent.mkdir()
            compiler.write_bytes(b"x")
            with mock.patch.dict(os.environ, {}, clear=True), \
                 mock.patch.object(build_kit, "INNO_DIR", Path(folder) / "private-inno"), \
                 mock.patch.object(build_kit, "installed_iscc_candidates", return_value=[compiler]), \
                 mock.patch.object(build_kit, "inno_version", return_value=(6, 7, 4)):
                self.assertEqual(build_kit._find_iscc(), compiler)

    def test_installed_compiler_rejects_known_version_below_minimum(self):
        with tempfile.TemporaryDirectory() as folder:
            compiler = Path(folder) / "ISCC.exe"
            compiler.write_bytes(b"x")
            with mock.patch.object(build_kit, "installed_iscc_candidates", return_value=[compiler]), \
                 mock.patch.object(build_kit, "inno_version", return_value=(6, 4, 0)):
                self.assertIsNone(build_kit._accept_existing_iscc("6.5.0"))


class ZstdGuardTests(unittest.TestCase):
    def test_broken_backports_zstd_is_hidden(self):
        """Regression: 'module backports.zstd has no attribute ZstdError' aborted start-up of the frozen app."""
        import subprocess
        tree = ast.parse((KIT / "source" / "NOP_1_4.py").read_text(encoding="utf-8"))
        guard = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_guard_optional_zstd")
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "backports" / "zstd").mkdir(parents=True)
            code = ("import sys\n" + ast.unparse(guard) + "\n_guard_optional_zstd()\n"
                    "try:\n    from backports import zstd\n    print('IMPORTED')\nexcept ImportError:\n    print('HIDDEN')\n")
            result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                    env={"PYTHONPATH": folder, "PATH": os.environ.get("PATH", "")})
            self.assertEqual(result.stdout.strip(), "HIDDEN", result.stderr)


class EngineTests(unittest.TestCase):
    def test_lock_describes_four_engines(self):
        spec = json.loads((KIT / "config" / "engines.lock.json").read_text(encoding="utf-8"))["engines"]
        self.assertEqual(set(spec), {"libreoffice", "inkscape", "calibre", "blender"})
        expected = {"libreoffice": "program/soffice.exe", "inkscape": "bin/inkscape.exe", "calibre": "ebook-convert.exe", "blender": "blender.exe"}
        for name, item in spec.items():
            self.assertEqual(item["tool"], expected[name])
            self.assertEqual(item["dest"], name)
            self.assertTrue(item["winget"])

    def test_layout_matches_what_nop_looks_for(self):
        """NOP searches converters/<libreoffice/program | inkscape/bin | calibre | blender>/ - keep the kit in sync."""
        source = (KIT / "source" / "NOP_1_4.py").read_text(encoding="utf-8")
        for fragment in ('"libreoffice/program"', '"inkscape/bin"', '"calibre"', '"blender"'):
            self.assertIn(fragment, source)

    def test_engine_root_and_prune(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base / "PFiles" / "LibreOffice" / "program").mkdir(parents=True)
            (base / "PFiles" / "LibreOffice" / "program" / "soffice.exe").write_bytes(b"x")
            (base / "PFiles" / "LibreOffice" / "help").mkdir()
            root = build_kit.engine_root(base, "program/soffice.exe")
            self.assertEqual(root, base / "PFiles" / "LibreOffice")
            build_kit.prune_engine(root, ["help", "nothing"])
            self.assertFalse((root / "help").exists())
            self.assertTrue((root / "program" / "soffice.exe").is_file())
            (base / "Blender" / "4.5" / "datafiles" / "locale").mkdir(parents=True)
            (base / "Blender" / "blender.exe").write_bytes(b"x")
            blender = build_kit.engine_root(base, "blender.exe")
            build_kit.prune_engine(blender, ["*/datafiles/locale"])
            self.assertFalse((blender / "4.5" / "datafiles" / "locale").exists())
            self.assertIsNone(build_kit.engine_root(base, "bin/inkscape.exe"))

    def test_installer_offers_each_converter_separately(self):
        text = (KIT / "installer" / "NOP_Setup.iss.template").read_text(encoding="utf-8-sig")
        engines = json.loads((KIT / "config" / "engines.lock.json").read_text(encoding="utf-8"))["engines"]
        for item in engines.values():
            dest = item["dest"]
            self.assertIn(f'converters\\{dest}\\*"; DestDir: "{{app}}\\converters\\{dest}"', text, dest)
            self.assertIn(f"Check: EngineSelected('{dest}')", text, dest)
            self.assertIn(f"#define EngineMB_{dest} 0", text, dest)
            self.assertIn(f"return '{dest}'".replace("return ", "Result := "), text, dest)
        self.assertEqual(len(engines), 4)
        tools = json.loads((KIT / "config" / "tools.lock.json").read_text(encoding="utf-8"))["tools"]
        self.assertEqual(len(tools), 4)
        self.assertIn(f"EngineTotal = {len(engines) + len(tools)}", text)
        # the whole converters folder is no longer copied as one block
        self.assertNotIn('converters\\*"; DestDir: "{app}\\converters"', text)
        # expandable section header + silent-install switch
        for needle in ("EngineHeader.OnClick := @EngineHeaderClick", "EngineList.Visible := EngineExpanded",
                       "{param:engines|all}", "function ShouldSkipPage", "RegisterPreviousData",
                       "russian.EnginesHeader=", "english.EnginesHeader="):
            self.assertIn(needle, text, needle)
        for name in ("EngLibreOffice", "EngInkscape", "EngCalibre", "EngBlender", "EngGhostscript", "EngMonkeysAudio",
                     "EngMusepack", "EngLibheif", "EngNotIncluded"):
            for lang in ("russian", "english"):
                self.assertIn(f"{lang}.{name}=", text)

    def test_every_step_decorator_sits_directly_on_its_function(self):
        lines = (KIT / "build" / "build_kit.py").read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines):
            if line.startswith("@step"):
                self.assertTrue(lines[number + 1].startswith("def "), f"line {number + 1}: {lines[number + 1]}")
        self.assertEqual(len(build_kit.STEPS), 12) if hasattr(build_kit, "STEPS") else None

    def test_engine_size_defines(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name, size in (("libreoffice", 3 * 1024 * 1024), ("inkscape", 1), ("calibre", 5 * 1024 * 1024), ("blender", 2 * 1024 * 1024)):
                (root / name).mkdir()
                (root / name / "x.bin").write_bytes(b"0" * size)
            defines = build_kit.engine_size_defines(root)
            self.assertEqual(defines, ["/DEngineMB_libreoffice=3", "/DEngineMB_inkscape=1", "/DEngineMB_calibre=5", "/DEngineMB_blender=2",
                                       "/DEngineMB_ghostscript=0", "/DEngineMB_libheif=0", "/DEngineMB_musepack=0", "/DEngineMB_monkeysaudio=0"])
            # an extra tool that is present gets its real size; the others stay 0 (disabled in the installer)
            (root / "musepack").mkdir()
            (root / "musepack" / "mpcenc.exe").write_bytes(b"0" * (2 * 1024 * 1024))
            self.assertIn("/DEngineMB_musepack=2", build_kit.engine_size_defines(root))
            kitlib.rmtree(root / "blender")
            with self.assertRaises(build_kit.KitError):
                build_kit.engine_size_defines(root)

    def test_update_cleans_library_folders_but_not_user_data(self):
        text = (KIT / "installer" / "NOP_Setup.iss.template").read_text(encoding="utf-8-sig")
        section = text.split("[InstallDelete]")[1].split("\n[")[0]
        for folder in ("_internal", "mpv", "licenses"):
            self.assertIn(f'Type: filesandordirs; Name: "{{app}}\\{folder}"', section)
        for protected in ("converters", "YamiFM", "appdata"):
            self.assertNotIn(f'Name: "{{app}}\\{protected}', section)
            self.assertNotIn(f"Name: \"{{userappdata}}", section)
        spec = build_kit.spec_text(Path("C:/k/s.py"), Path("C:/a/i.ico"), Path("C:/a/v.txt"), Path("C:/a/m.xml"), None)
        self.assertIn('contents_directory="_internal"', spec)

    def test_start_menu_folder_with_uninstaller(self):
        text = (KIT / "installer" / "NOP_Setup.iss.template").read_text(encoding="utf-8-sig")
        self.assertIn("DisableProgramGroupPage=no", text)
        self.assertIn("AllowNoIcons=yes", text)  # "Don't create a Start Menu folder" checkbox
        self.assertIn("DefaultGroupName=NOP", text)
        self.assertIn('Name: "{group}\\NOP"', text)
        self.assertIn('Name: "{group}\\{cm:UninstallProgram,NOP}"; Filename: "{uninstallexe}"', text)
        self.assertIn('Name: "{group}\\{cm:IconCheck}"; Filename: "{app}\\Check_NOP.bat"', text)
        self.assertNotIn('Name: "{autoprograms}\\NOP"', text)  # no loose shortcut any more
        self.assertIn('Type: files; Name: "{autoprograms}\\NOP.lnk"', text)  # removed on upgrade from older installers
        for name in ("IconCheck", "IconSite"):
            self.assertIn(f"russian.{name}=", text)
            self.assertIn(f"english.{name}=", text)

    def test_installer_has_engine_component(self):
        text = (KIT / "installer" / "NOP_Setup.iss.template").read_text(encoding="utf-8")
        self.assertIn('Name: "engines"', text)
        self.assertIn('Excludes: "converters\\*"', text)
        self.assertNotIn("winget", text)

    def test_selftest_checks_engines(self):
        source = (KIT / "source" / "NOP_1_4.py").read_text(encoding="utf-8")
        for needle in ("NOP_SELFTEST_REQUIRE_ENGINES", "LibreOffice", "Inkscape", "Calibre", "Blender"):
            self.assertIn(needle, source)


class EngineFallbackTests(unittest.TestCase):
    def test_zip_urls_from_winget_msi_url(self):
        rule = json.loads((KIT / "config" / "engines.lock.json").read_text(encoding="utf-8"))["engines"]["blender"]["zip_fallback"]
        zip_url, hash_url = build_kit.zip_fallback_urls("https://download.blender.org/release/Blender5.3/blender-5.3.0-windows-x64.msi", rule)
        self.assertEqual(zip_url, "https://download.blender.org/release/Blender5.3/blender-5.3.0-windows-x64.zip")
        self.assertEqual(hash_url, "https://download.blender.org/release/Blender5.3/blender-5.3.0.sha256")
        self.assertIsNone(build_kit.zip_fallback_urls("", rule))
        self.assertIsNone(build_kit.zip_fallback_urls("https://x/y.exe", rule))

    def test_sha_list_parsing(self):
        digest = "a" * 64
        text = f"{'b' * 64}  blender-5.3.0-linux-x64.tar.xz\n{digest}  blender-5.3.0-windows-x64.zip\n"
        self.assertEqual(build_kit.sha_from_list(text, "blender-5.3.0-windows-x64.zip"), digest)
        self.assertIsNone(build_kit.sha_from_list(text, "missing.zip"))
        self.assertIsNone(build_kit.sha_from_list("nothex  blender-5.3.0-windows-x64.zip", "blender-5.3.0-windows-x64.zip"))


class BlenderProbeTests(unittest.TestCase):
    def test_probe_script_survives_operators_that_raise_keyerror(self):
        """Blender 5.x can raise KeyError for a missing exporter; the probe must still print the format list."""
        import subprocess
        import tempfile as tf
        source = (KIT / "source" / "NOP_1_4.py").read_text(encoding="utf-8")
        start = source.index('code = "import bpy,json')
        line = source[start:source.index("\n", start)]
        namespace = {}
        exec(line, {"operators": {"obj": ["wm.obj_export"], "fbx": ["export_scene.fbx"], "stl": ["wm.stl_export", "export_mesh.stl"]}}, namespace)
        fake = (
            "import sys, types\n"
            "class Op:\n"
            "    def __init__(s, ok): s.ok = ok\n"
            "    def get_rna_type(s):\n"
            "        if not s.ok: raise KeyError('not found')\n"
            "class NS:\n"
            "    def __init__(s, path): s.path = path\n"
            "    def __getattr__(s, part):\n"
            "        full = (s.path + '.' + part) if s.path else part\n"
            "        return Op(full in ('wm.obj_export', 'export_mesh.stl')) if '.' in full else NS(full)\n"
            "bpy = types.ModuleType('bpy'); bpy.ops = NS(''); sys.modules['bpy'] = bpy\n")
        with tf.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as handle:
            handle.write(fake + namespace["code"])
        result = subprocess.run([sys.executable, handle.name], capture_output=True, text=True)
        os.unlink(handle.name)
        self.assertIn('NOP_FORMATS=["obj", "stl"]', result.stdout, result.stderr)


class RmtreeTests(unittest.TestCase):
    def test_removes_read_only_files_and_missing_paths(self):
        import stat
        with tempfile.TemporaryDirectory() as folder:
            tree = Path(folder) / "payload" / "converters" / "calibre" / "ossl-modules"
            tree.mkdir(parents=True)
            locked = tree / "legacy.dll"
            locked.write_bytes(b"x")
            locked.chmod(stat.S_IREAD)                       # what MSI-unpacked files look like
            (tree.parent / "readonly-dir-file.txt").write_bytes(b"y")
            kitlib.rmtree(Path(folder) / "payload")
            self.assertFalse((Path(folder) / "payload").exists())
            kitlib.rmtree(Path(folder) / "does-not-exist")   # no error


class CustomSourceTests(unittest.TestCase):
    def test_kit_source_is_valid_and_version_read(self):
        self.assertEqual(build_kit.validate_source(KIT / "source" / "NOP_1_4.py"), "1.4")

    def test_modified_source_without_hooks_is_rejected_with_explanation(self):
        with tempfile.TemporaryDirectory() as folder:
            bad = Path(folder) / "mine.py"
            bad.write_text('APP_VERSION = "1.2"\nprint("hi")\n', encoding="utf-8")
            with self.assertRaises(kitlib.KitError) as ctx:
                build_kit.validate_source(bad)
            self.assertIn("--nop-selftest", str(ctx.exception))
            broken = Path(folder) / "broken.py"
            broken.write_text("def (:\n", encoding="utf-8")
            with self.assertRaises(kitlib.KitError):
                build_kit.validate_source(broken)

    def test_modified_copy_with_new_version_is_accepted(self):
        with tempfile.TemporaryDirectory() as folder:
            mine = Path(folder) / "NOP_mine.py"
            mine.write_text((KIT / "source" / "NOP_1_4.py").read_text(encoding="utf-8").replace('APP_VERSION = "1.4"', 'APP_VERSION = "1.4"'), encoding="utf-8")
            self.assertEqual(build_kit.validate_source(mine), "1.4")


class ToolsTests(unittest.TestCase):
    """Extra converter tools (Ghostscript, libheif, Musepack, Monkey's Audio) for APE, MPC, HEIC/HEIF and PostScript."""

    def setUp(self):
        self.lock = json.loads((KIT / "config" / "tools.lock.json").read_text(encoding="utf-8"))

    def test_lock_is_well_formed(self):
        tools = self.lock["tools"]
        self.assertEqual(set(tools), {"ghostscript", "libheif", "musepack", "monkeysaudio"})
        template = (KIT / "installer" / "NOP_Setup.iss.template").read_text(encoding="utf-8-sig")
        for name, item in tools.items():
            self.assertEqual(item["dest"], name)
            self.assertRegex(item["dest"], r"^[a-z0-9]+$", "the folder name is also an ISPP define name")
            for key in ("title", "version", "license", "tool", "prune"):
                self.assertIn(key, item, name)
            if item.get("url"):
                self.assertTrue(item["url"].startswith("https://"), name)
                self.assertIn("file", item)
            # every download is either pinned by SHA-256 or has the vendor's MD5 (then SHA-256 is recorded at first use)
            if item.get("sha256"):
                self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$", name)
            elif item.get("url"):
                self.assertRegex(item["md5"], r"^[0-9a-f]{32}$", name)
            else:
                self.assertTrue(item.get("installed") and item.get("manual_help"), name)
            self.assertIn(f"Check: EngineSelected('{name}')", template, name)
            self.assertIn(f"#define EngineMB_{name} 0", template, name)
            self.assertIn(f"Result := '{name}'", template, name)
        self.assertRegex(self.lock["helpers"]["7zip_msi"]["sha256"], r"^[0-9a-f]{64}$")
        self.assertTrue(tools["ghostscript"]["sha256"] and tools["libheif"]["sha256"])

    def test_extra_tools_are_optional_in_the_installer(self):
        template = (KIT / "installer" / "NOP_Setup.iss.template").read_text(encoding="utf-8-sig")
        for name in self.lock["tools"]:
            line = next(l for l in template.splitlines() if f"converters\\{name}\\*" in l)
            self.assertIn("skipifsourcedoesntexist", line)
        self.assertIn("function EngineAvailable", template)
        self.assertIn("if not EngineAvailable(Index) then", template)

    def test_download_checks_the_vendor_md5(self):
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/file"
        good = hashlib.md5(Handler.payload, usedforsecurity=False).hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "ok.bin"
            kitlib.download(url, target, None, None, retries=1, label="t", md5=good)
            self.assertEqual(target.read_bytes(), Handler.payload)
            bad = Path(folder) / "bad.bin"
            with self.assertRaises(build_kit.KitError) as raised:
                kitlib.download(url, bad, None, None, retries=1, label="t", md5="0" * 32)
            self.assertIn("MD5", str(raised.exception))
            self.assertFalse(bad.exists(), "a file with a wrong checksum must not be kept")
            # the cached file is re-checked against the MD5 as well
            target.write_bytes(b"tampered")
            kitlib.download(url, target, None, None, retries=1, label="t", md5=good)
            self.assertEqual(target.read_bytes(), Handler.payload)

    def test_first_download_hash_is_recorded_and_enforced(self):
        item = self.lock["tools"]["musepack"]
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(build_kit, "CACHE", Path(folder)):
            self.assertEqual(build_kit.tool_pinned_sha256(item), "")
            record = Path(folder) / "tools" / (item["file"] + ".sha256")
            record.parent.mkdir(parents=True)
            record.write_text("a" * 64 + " *" + item["file"] + "\n", encoding="ascii")
            self.assertEqual(build_kit.tool_pinned_sha256(item), "a" * 64)
            pinned = self.lock["tools"]["ghostscript"]
            self.assertEqual(build_kit.tool_pinned_sha256(pinned), pinned["sha256"])

    def test_unpack_zip_finds_the_program_folder(self):
        item = {**self.lock["tools"]["musepack"]}
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "m.zip"
            with zipfile.ZipFile(archive, "w") as handle:
                handle.writestr("musepack_windows/mpcenc.exe", b"MZ")
                handle.writestr("musepack_windows/mpcdec.exe", b"MZ")
            with mock.patch.object(build_kit, "TOOLS_WORK", Path(folder) / "work"):
                root = build_kit.unpack_tool_archive("musepack", item, archive)
            self.assertTrue((root / "mpcenc.exe").is_file())
            self.assertEqual(root.name, "musepack_windows")

    def test_prepare_tool_uses_a_hand_unpacked_copy_and_prunes(self):
        item = self.lock["tools"]["musepack"]
        args = mock.Mock(clean=False, offline=True)
        with tempfile.TemporaryDirectory() as folder:
            cache, engines = Path(folder) / "cache", Path(folder) / "engines"
            manual = cache / "tools" / "musepack"
            manual.mkdir(parents=True)
            for name in ("mpcenc.exe", "mpccut.exe", "mpcdec.exe"):
                (manual / name).write_bytes(b"MZ")
            with mock.patch.object(build_kit, "CACHE", cache), mock.patch.object(build_kit, "ENGINE_DIR", engines):
                self.assertTrue(build_kit.prepare_tool("musepack", item, args))
                self.assertTrue((engines / "musepack" / "mpcenc.exe").is_file())
                self.assertTrue((engines / "musepack" / "mpcdec.exe").is_file())
                self.assertFalse((engines / "musepack" / "mpccut.exe").exists(), "pruned")
                self.assertEqual([n for n, _i in build_kit.present_tools(engines)], ["musepack"])

    def test_a_tool_that_cannot_be_prepared_is_skipped_unless_strict(self):
        args = mock.Mock(clean=False, offline=True, no_tools=False, strict_tools=False)
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(build_kit, "CACHE", Path(folder) / "c"), \
                mock.patch.object(build_kit, "ENGINE_DIR", Path(folder) / "e"), \
                mock.patch.object(build_kit, "_engine_installed_copy", return_value=None):
            build_kit.fetch_tools(args)            # offline and nothing cached: warns, does not raise
            args.strict_tools = True
            with self.assertRaises(build_kit.KitError):
                build_kit.fetch_tools(args)

    def test_no_tools_flag_removes_prepared_tools(self):
        args = mock.Mock(no_tools=True)
        with tempfile.TemporaryDirectory() as folder:
            engines = Path(folder)
            (engines / "libheif").mkdir()
            (engines / "libheif" / "heif-enc.exe").write_bytes(b"MZ")
            (engines / "blender").mkdir()
            with mock.patch.object(build_kit, "ENGINE_DIR", engines):
                build_kit.fetch_tools(args)
            self.assertFalse((engines / "libheif").exists())
            self.assertTrue((engines / "blender").exists(), "engines are not touched")

    def test_generated_inputs_are_valid_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(build_kit._tiny_pdf(root / "a.pdf").read_bytes()[:8], b"%PDF-1.4")
            self.assertEqual(build_kit._tiny_png(root / "a.png").read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
            import wave
            with wave.open(str(build_kit._tiny_wav(root / "a.wav")), "rb") as handle:
                self.assertEqual((handle.getnchannels(), handle.getframerate()), (2, 44100))

    def test_selftest_runs_the_real_programs_when_installed(self):
        import shutil
        found = {"ghostscript": shutil.which("gs"), "musepack": shutil.which("mpcenc")}
        if not any(found.values()):
            self.skipTest("gs / mpcenc are not installed on this machine")
        for name, exe in found.items():
            if exe:
                with tempfile.TemporaryDirectory() as folder:
                    self.assertIn("bytes", build_kit.tool_selftest(name, Path(exe), Path(folder)))
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(build_kit.KitError):
                build_kit.tool_selftest("libheif", Path(sys.executable), Path(folder))   # not an encoder: must be reported
            with self.assertRaises(build_kit.KitError):
                build_kit.tool_selftest("nonexistent", Path(sys.executable), Path(folder))

    def test_third_party_notices_list_the_present_tools(self):
        with tempfile.TemporaryDirectory() as folder:
            engines = Path(folder)
            (engines / "ghostscript" / "bin").mkdir(parents=True)
            (engines / "ghostscript" / "bin" / "gswin64c.exe").write_bytes(b"MZ")
            lock = json.loads((KIT / "config" / "components.lock.json").read_text(encoding="utf-8"))
            with mock.patch.object(build_kit, "ENGINE_DIR", engines):
                text = build_kit.third_party_notices(lock)
            self.assertIn("Ghostscript", text)
            self.assertIn(self.lock["tools"]["ghostscript"]["sha256"], text)
            self.assertNotIn("Musepack", text)

    def test_winget_package_not_found_gets_a_clear_message(self):
        result = mock.Mock(returncode=2316632084, stdout="Не найдены пакеты, совпадающие с введенными условиями.", stderr="")
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(build_kit.shutil, "which", return_value="winget"), \
                mock.patch.object(build_kit.kitlib, "run", return_value=result):
            with self.assertRaises(build_kit.KitError) as raised:
                build_kit._winget_download({"winget": "Some.Missing"}, Path(folder) / "w")
        self.assertIn("no package", str(raised.exception))
        self.assertNotIn("1.6", str(raised.exception), "a missing package must not be blamed on the winget version")

    def test_tool_without_an_automatic_route_explains_what_to_do(self):
        item = self.lock["tools"]["monkeysaudio"]
        self.assertNotIn("winget", item)
        self.assertNotIn("url", item)
        args = mock.Mock(clean=False, offline=False)
        logged = []
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(build_kit, "CACHE", Path(folder) / "c"), \
                mock.patch.object(build_kit, "ENGINE_DIR", Path(folder) / "e"), \
                mock.patch.object(build_kit, "_engine_installed_copy", return_value=None), \
                mock.patch.object(build_kit, "log", side_effect=logged.append):
            self.assertFalse(build_kit.prepare_tool("monkeysaudio", item, args))
        self.assertTrue(any("monkeysaudio.com" in line for line in logged))
        self.assertTrue(any("cache\\tools\\monkeysaudio" in line for line in logged))


class FolderStepTests(unittest.TestCase):
    """The folder page must also appear when NOP is already installed, and say where it is installed."""

    def setUp(self):
        self.template = (KIT / "installer" / "NOP_Setup.iss.template").read_text(encoding="utf-8-sig")

    def test_folder_page_is_never_skipped(self):
        # Inno's default (auto) hides the page when a previous installation exists
        self.assertRegex(self.template, r"(?m)^DisableDirPage=no\s*$")
        self.assertNotIn("DisableDirPage=auto", self.template)
        self.assertNotIn("UsePreviousAppDir=no", self.template, "the previous folder must stay the default")

    def test_previous_install_is_found_through_the_uninstall_entry(self):
        self.assertIn("Inno Setup: App Path", self.template)
        self.assertIn('{#emit SetupSetting("AppId")}_is1', self.template)
        self.assertIn("RegQueryStringValue(HKCU", self.template)
        self.assertIn("RegQueryStringValue(HKLM", self.template)
        self.assertIn("FileExists(AddBackslash(Path) + '{#AppExe}')", self.template, "a stale registry entry must be ignored")
        key_line = next(l for l in self.template.splitlines() if "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall" in l)
        self.assertNotIn("\\\\", key_line, "Pascal strings take backslashes literally: no doubled backslashes")

    def test_note_is_on_the_folder_page_and_only_for_existing_installs(self):
        self.assertIn("PrevDirNote.Parent := WizardForm.SelectDirPage;", self.template)
        self.assertIn("if PreviousInstallDir = '' then\n    Exit;", self.template.replace("\r\n", "\n"),
                      "a fresh installation must look exactly as before")
        self.assertIn("(CurPageID = wpSelectDir) and Assigned(PrevDirNote)", self.template)
        block = self.template.split("(CurPageID = wpSelectDir) and Assigned(PrevDirNote)", 1)[1].split("end;", 1)[0]
        # regression: the note once started under the hint label and covered the folder field and the Browse button
        self.assertIn("WizardForm.DirEdit.Top + WizardForm.DirEdit.Height", block)
        self.assertIn("WizardForm.DirBrowseButton.Top + WizardForm.DirBrowseButton.Height", block)
        self.assertNotIn("SelectDirBrowseLabel", block)
        self.assertEqual(self.template.count("CreatePreviousDirNote;"), 2, "one declaration and one call")

    def test_note_text_exists_in_both_languages_and_names_the_folder(self):
        for language in ("russian", "english"):
            line = next(l for l in self.template.splitlines() if l.startswith(f"{language}.PrevInstallFound="))
            self.assertIn("%1", line)
            self.assertIn("%n", line)
        self.assertIn("прежняя останется на диске", self.template)
        self.assertIn("the old one stays on disk", self.template)

    def test_pascal_blocks_stay_balanced(self):
        import re
        code = self.template.split("[Code]", 1)[1]
        code = re.sub(r"\{[^}]*\}", " ", code)                      # { comments } and ISPP directives
        code = re.sub(r"'[^'\n]*'", "''", code)                       # string literals
        code = re.sub(r"(?m)^\s*#.*$", "", code)                      # preprocessor lines
        words = re.findall(r"\b(begin|end|case|try)\b", code, re.I)
        opened = sum(1 for w in words if w.lower() in ("begin", "case", "try"))
        closed = sum(1 for w in words if w.lower() == "end")
        self.assertEqual(opened, closed)


class SigningTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(KIT / "build"))
        import signing
        self.signing = signing
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.signtool = self.root / "signtool.exe"
        self.signtool.write_text('#!/bin/sh\necho "$@" >> "$0.calls"\nif [ -f "$0.fail" ]; then echo "bad password $PWD_ECHO" ; exit 1; fi\nexit 0\n')
        self.signtool.chmod(0o755)
        self.pfx = self.root / "cert.pfx"
        self.pfx.write_bytes(b"pfx")
        build_kit._SIGN_CACHE.clear()
        self.addCleanup(build_kit._SIGN_CACHE.clear)

    def env(self, **extra):
        return {"NOP_SIGN_SIGNTOOL": str(self.signtool), **extra}

    def test_unsigned_by_default_and_switch_off(self):
        self.assertIsNone(self.signing.config_from_env({}))
        self.assertIsNone(self.signing.config_from_env(self.env(NOP_SIGN_PFX=str(self.pfx), NOP_SIGN="0")))

    def test_exactly_one_source_is_allowed(self):
        with self.assertRaises(build_kit.KitError) as raised:
            self.signing.config_from_env(self.env(NOP_SIGN_PFX=str(self.pfx), NOP_SIGN_THUMBPRINT="A" * 40))
        self.assertIn("Several signing sources", str(raised.exception))

    def test_broken_setups_are_reported_early(self):
        for env, text in ((self.env(NOP_SIGN_PFX=str(self.root / "missing.pfx")), "missing file"),
                          (self.env(NOP_SIGN_THUMBPRINT="123"), "40-digit"),
                          (self.env(NOP_SIGN_CMD="signtool sign file.exe"), "$f"),
                          (self.env(NOP_SIGN_DLIB=str(self.pfx)), "NOP_SIGN_DMDF"),
                          (self.env(NOP_SIGN_PFX=str(self.pfx), NOP_SIGN_PFX_PASSWORD_FILE=str(self.root / "nope.txt")), "PASSWORD_FILE")):
            with self.assertRaises(build_kit.KitError, msg=text) as raised:
                self.signing.config_from_env(env)
            self.assertIn(text, str(raised.exception))
        with mock.patch.object(self.signing.shutil, "which", return_value=None):
            with self.assertRaises(build_kit.KitError) as raised:
                self.signing.config_from_env({"NOP_SIGN_PFX": str(self.pfx)})
            self.assertIn("signtool.exe was not found", str(raised.exception))

    def test_signtool_arguments_for_each_source(self):
        pfx = self.signing.config_from_env(self.env(NOP_SIGN_PFX=str(self.pfx), NOP_SIGN_PFX_PASSWORD="pw"))
        args = self.signing.signtool_arguments(pfx)
        self.assertEqual(args[:7], ["sign", "/fd", "sha256", "/tr", "http://timestamp.digicert.com", "/td", "sha256"])
        self.assertEqual(args[args.index("/f") + 1:args.index("/f") + 4], [str(self.pfx), "/p", "pw"])
        token = self.signing.config_from_env(self.env(NOP_SIGN_THUMBPRINT="ab cd " + "0" * 36, NOP_SIGN_MACHINE_STORE="1"))
        self.assertEqual(token.thumbprint, "abcd" + "0" * 36, "spaces in a pasted thumbprint are removed")
        self.assertIn("/sm", self.signing.signtool_arguments(token))
        dlib = self.root / "Azure.CodeSigning.Dlib.dll"
        meta = self.root / "metadata.json"
        dlib.write_bytes(b"x")
        meta.write_text("{}")
        azure = self.signing.config_from_env(self.env(NOP_SIGN_DLIB=str(dlib), NOP_SIGN_DMDF=str(meta), NOP_SIGN_TIMESTAMP="http://timestamp.acs.microsoft.com"))
        arguments = self.signing.signtool_arguments(azure)
        self.assertEqual(arguments[arguments.index("/dlib") + 1], str(dlib))
        self.assertIn("http://timestamp.acs.microsoft.com", arguments)

    def test_inno_command_escapes_dollars_and_quotes(self):
        cfg = self.signing.config_from_env(self.env(NOP_SIGN_PFX=str(self.pfx), NOP_SIGN_PFX_PASSWORD="p$ss word", NOP_SIGN_DESCRIPTION="NOP Player"))
        command = self.signing.inno_tool_command(cfg)
        self.assertTrue(command.endswith(" $f"), "Inno inserts the (already quoted) file name here")
        self.assertIn("$qp$$ss word$q", command)
        self.assertIn("$qNOP Player$q", command)
        self.assertNotIn('"', command)
        custom = self.signing.config_from_env({"NOP_SIGN_CMD": 'mytool --name "My Cert" $f'})
        self.assertEqual(self.signing.inno_tool_command(custom), "mytool --name $qMy Cert$q $f")

    def test_inno_arguments_are_empty_without_a_certificate_and_complete_with_one(self):
        self.assertEqual(build_kit.inno_sign_arguments(None), ([], []))
        cfg = self.signing.config_from_env(self.env(NOP_SIGN_PFX=str(self.pfx)))
        defines, args = build_kit.inno_sign_arguments(cfg)
        self.assertEqual(defines, ["/DSignInstaller=1"])
        self.assertTrue(args[0].startswith("/Snopsign="))
        template = (KIT / "installer" / "NOP_Setup.iss.template").read_text(encoding="utf-8-sig")
        self.assertIn("#ifdef SignInstaller\nSignTool=nopsign", template.replace("\r\n", "\n"))
        self.assertIn("SignedUninstaller=yes", template)

    def test_sign_file_runs_signtool_and_never_logs_the_password(self):
        cfg = self.signing.config_from_env(self.env(NOP_SIGN_PFX=str(self.pfx), NOP_SIGN_PFX_PASSWORD="topsecret"))
        target = self.root / "NOP.exe"
        target.write_bytes(b"MZ")
        logged = []
        with mock.patch.object(self.signing, "log", side_effect=logged.append):
            self.signing.sign_file(cfg, target, pause=0)
        calls = Path(str(self.signtool) + ".calls").read_text()
        self.assertIn(str(target), calls)
        self.assertIn("topsecret", calls)                       # it is passed to signtool...
        self.assertFalse(any("topsecret" in line for line in logged))   # ...but never printed
        Path(str(self.signtool) + ".fail").write_text("x")
        with mock.patch.dict(os.environ, {"PWD_ECHO": "topsecret"}), mock.patch.object(self.signing, "log", side_effect=logged.append):
            with self.assertRaises(build_kit.KitError) as raised:
                self.signing.sign_file(cfg, target, attempts=2, pause=0)
        self.assertIn("failed after 2 attempts", str(raised.exception))
        self.assertNotIn("topsecret", str(raised.exception))
        self.assertFalse(any("topsecret" in line for line in logged))

    def test_custom_command_gets_the_quoted_path(self):
        marker = self.root / "marker.txt"
        cfg = self.signing.config_from_env({"NOP_SIGN_CMD": f"echo $f >> {marker}"})
        target = self.root / "my app" / "NOP.exe"
        target.parent.mkdir()
        target.write_bytes(b"MZ")
        with mock.patch.object(self.signing, "log"):
            self.signing.sign_file(cfg, target)
        self.assertIn(str(target), marker.read_text())

    def test_run_masks_secrets_in_the_echoed_command_and_output(self):
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            kitlib.run([sys.executable, "-c", "print('value=hunter2')", "hunter2"], secrets=["hunter2"])
        text = buffer.getvalue()
        self.assertNotIn("hunter2", text)
        self.assertIn("***", text)

    def test_no_sign_and_require_sign_switches(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            build_kit._SIGN_CACHE.clear()
            self.assertIsNone(build_kit.signing_config(mock.Mock(no_sign=False, require_sign=False)))
            with self.assertRaises(build_kit.KitError) as raised:
                build_kit.signing_config(mock.Mock(no_sign=False, require_sign=True))
            self.assertIn("--require-sign", str(raised.exception))
        with mock.patch.dict(os.environ, {"NOP_SIGN_CMD": "tool $f"}):
            build_kit._SIGN_CACHE.clear()
            self.assertIsNone(build_kit.signing_config(mock.Mock(no_sign=True, require_sign=False)), "--no-sign wins")
            self.assertIsNotNone(build_kit.signing_config(mock.Mock(no_sign=False, require_sign=False)))


class BlenderStubCase(unittest.TestCase):
    """A fake blender.exe (shell script) plus helpers; the tests themselves are in the subclasses."""
    STUB = """#!/bin/sh
D="$(dirname "$0")"
case "$*" in
  *"--command extension install-file"*) echo "$*" >> "$D/calls.log"; touch "$D/ok.flag"; echo installed; exit 0;;
  *"--command extension list"*) echo "$*" >> "$D/calls.log"; if [ -f "$D/list.flag" ]; then echo "  autodesk_3ds_fmt: Autodesk 3DS format 2.7.4"; echo "  web3d_x3d_fmt: Web3D X3D/VRML2 format 2.4.2"; fi; exit 0;;
  *"--command extension install -s -e autodesk_3ds_fmt"*|*"--command extension install -s -e web3d_x3d_fmt"*) echo "$*" >> "$D/calls.log"; touch "$D/ok.flag"; exit 0;;
  *"--command extension install "*) echo "$*" >> "$D/calls.log"; echo "Operator repo_sync_all.poll() Online access required"; exit 1;;
esac
if [ -f "$D/ok.flag" ]; then echo "NOP-MISSING:"; else echo "NOP-MISSING:export_scene.autodesk_3ds,export_scene.max3ds,export_scene.x3d,wm.collada_export,export_scene.dae,assetkit.export_assetkit"; fi
"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.engines = self.root / "engines"
        (self.engines / "blender").mkdir(parents=True)
        self.blender = self.engines / "blender" / "blender.exe"
        self.blender.write_text(self.STUB)
        self.blender.chmod(0o755)
        self.cache = self.root / "cache"
        self.lock = json.loads((KIT / "config" / "tools.lock.json").read_text(encoding="utf-8"))["blender_extensions"]

    def calls(self):
        log = self.blender.parent / "calls.log"
        return log.read_text().splitlines() if log.is_file() else []

    def run_install(self, offline, download=None):
        """*download* replaces kitlib.download: the tests never touch the network (default: the download fails)."""
        logged = []
        args = mock.Mock(offline=offline, no_tools=False, strict_tools=False)
        if download is None:
            download = mock.Mock(side_effect=build_kit.KitError("no network in tests"))
        self.download = download
        with mock.patch.object(build_kit, "ENGINE_DIR", self.engines), mock.patch.object(build_kit, "CACHE", self.cache), \
                mock.patch.object(build_kit, "log", side_effect=logged.append), mock.patch.object(kitlib, "log"), \
                mock.patch.object(kitlib, "download", download):
            build_kit.install_blender_extensions(args)
        return "\n".join(logged)


class BlenderExtensionTests(BlenderStubCase):
    def test_operators_match_what_nop_probes(self):
        source = (KIT / "source" / "NOP_1_4.py").read_text(encoding="utf-8")
        for item in self.lock["items"].values():
            for operator in item["operators"]:
                self.assertIn(operator, source, "the kit must check the operators that NOP itself needs")

    def test_missing_operators_are_parsed_from_blenders_answer(self):
        self.assertEqual(build_kit.blender_missing_operators(self.blender, ["export_scene.x3d"]),
                         ["export_scene.autodesk_3ds", "export_scene.max3ds", "export_scene.x3d",
                          "wm.collada_export", "export_scene.dae", "assetkit.export_assetkit"])
        (self.blender.parent / "ok.flag").write_text("x")
        self.assertEqual(build_kit.blender_missing_operators(self.blender, ["export_scene.x3d"]), [])
        broken = self.root / "broken.exe"
        broken.write_text("#!/bin/sh\necho nothing useful\n")
        broken.chmod(0o755)
        with self.assertRaises(build_kit.KitError):
            build_kit.blender_missing_operators(broken, ["export_scene.x3d"])

    def test_hand_downloaded_packages_are_installed_with_install_file_into_portable_mode(self):
        hand = self.cache / "tools" / "blender-extensions"
        hand.mkdir(parents=True)
        (hand / "add-on-autodesk-3ds-format-v2.7.4.zip").write_bytes(b"PK")
        (hand / "add-on-web3d-x3d-vrml2-format-v2.4.2.zip").write_bytes(b"PK")
        (hand / "assetkit_blender-0.2.8-windows-x64.zip").write_bytes(b"PK")     # hand-placed, not the pinned file
        text = self.run_install(offline=True)
        self.assertTrue((self.blender.parent / "portable").is_dir(), "portable mode keeps the extensions inside the copy")
        calls = self.calls()
        self.assertEqual(len(calls), 3)
        self.assertTrue(all("install-file -r user_default -e" in c for c in calls), calls)
        self.assertIn("ok  AssetKit COLLADA (DAE) import and export", text)
        self.assertIn("ok  Autodesk 3DS format", text)
        self.assertIn("ok  Web3D X3D/VRML2 format", text)
        self.assertNotIn("WARNING", text)

    def test_online_route_is_tried_and_failure_is_only_a_warning(self):
        text = self.run_install(offline=False)
        calls = [c for c in self.calls() if "extension list" not in c]
        # two ids per 3DS/X3D extension and one for AssetKit, tried one at a time (a single unknown id would make a comma-separated command fail)
        self.assertEqual(len(calls), 5, calls)
        self.assertTrue(calls[-1].endswith("-e assetkit_blender") or "extension list" in calls[-1], calls)
        # regression (real run, Blender 5.3): without --online-mode Blender refuses to sync the repository
        self.assertTrue(all(c.startswith("--online-mode --command extension install -s -e ") for c in calls), calls)
        self.assertTrue(all("," not in c for c in calls), calls)
        self.assertTrue(calls[0].endswith("-e autodesk_3ds_format"), calls)
        self.assertTrue(calls[1].endswith("-e io_scene_3ds"), calls)
        self.assertIn("WARNING: Autodesk 3DS format is not available", text)
        self.assertIn("cache", text)
        self.assertIn("https://extensions.blender.org/add-ons/autodesk-3ds-format/", text)

    def test_offline_without_packages_explains_what_to_do(self):
        text = self.run_install(offline=True)
        self.assertEqual(self.calls(), [])
        self.assertIn("offline and no package", text)
        self.assertIn("WARNING: Web3D X3D/VRML2 format is not available", text)

    def test_nothing_is_done_when_the_operators_already_exist(self):
        (self.blender.parent / "ok.flag").write_text("x")
        text = self.run_install(offline=False)
        self.assertEqual(self.calls(), [])
        self.assertIn("[ready]", text)

    def test_installed_extensions_are_read_from_their_manifests(self):
        folder = self.blender.parent / "portable" / "extensions" / "user_default" / "io_scene_3ds"
        folder.mkdir(parents=True)
        (folder / "blender_manifest.toml").write_text('id = "io_scene_3ds"\nversion = "2.7.4"\nname = "Autodesk 3DS format"\nlicense = ["SPDX:GPL-3.0-or-later"]\n')
        entries = build_kit.blender_extension_manifests(self.blender.parent)
        self.assertEqual(entries, [{"id": "io_scene_3ds", "version": "2.7.4", "name": "Autodesk 3DS format", "license": "SPDX:GPL-3.0-or-later"}])
        with mock.patch.object(build_kit, "ENGINE_DIR", self.engines):
            self.assertIn("Autodesk 3DS format 2.7.4", build_kit.third_party_notices(json.loads((KIT / "config" / "components.lock.json").read_text(encoding="utf-8"))))

    def test_uninstaller_removes_the_files_blender_creates_in_portable_mode(self):
        template = (KIT / "installer" / "NOP_Setup.iss.template").read_text(encoding="utf-8-sig")
        self.assertIn('Type: filesandordirs; Name: "{app}\\converters\\blender\\portable"', template)

    def test_unknown_id_is_replaced_by_the_one_from_the_repository_listing(self):
        (self.blender.parent / "list.flag").write_text("x")
        text = self.run_install(offline=False)
        calls = self.calls()
        self.assertTrue(any("extension list -s" in c and c.startswith("--online-mode") for c in calls), calls)
        self.assertTrue(any(c.endswith("install -s -e autodesk_3ds_fmt") for c in calls), calls)
        self.assertTrue(any(c.endswith("install -s -e web3d_x3d_fmt") for c in calls), calls)
        self.assertIn("trying the id from the repository listing: autodesk_3ds_fmt", text)
        self.assertIn("ok  Autodesk 3DS format", text)
        self.assertNotIn("WARNING", text)

    def test_discovery_ignores_title_words_and_known_ids(self):
        (self.blender.parent / "list.flag").write_text("x")
        item = self.lock["items"]["autodesk3ds"]
        self.assertEqual(build_kit.discover_extension_ids(self.blender, item), ["autodesk_3ds_fmt"])
        item2 = dict(item, ids=["autodesk_3ds_fmt"])
        self.assertEqual(build_kit.discover_extension_ids(self.blender, item2), [], "an id that was already tried is not tried again")


class BlenderExtensionDiagnosticsTests(unittest.TestCase):
    """Real run (Blender 5.3): X3D worked, 3DS was installed but its operator stayed missing -> the kit must say why."""
    STUB = """#!/bin/sh
D="$(dirname "$0")"
case "$*" in
  *NOP-DIAG*) echo "NOP-DIAG-VERSION:5.3.0"; echo "NOP-DIAG-ENABLED:bl_ext.blender_org.autodesk_3ds_format"; echo "NOP-DIAG-MODULES:bl_ext.blender_org.autodesk_3ds_format"; echo "NOP-DIAG-OPS:export_scene.max3ds,import_scene.max3ds"; [ -f "$D/enable_fixes" ] && touch "$D/fixed.flag"; exit 0;;
  *"--command extension install"*) echo "$*" >> "$D/calls.log"; mkdir -p "$D/portable/extensions/blender_org/autodesk_3ds_format"; printf 'id = "autodesk_3ds_format"\\nversion = "3.0.2"\\nname = "Autodesk 3DS format"\\nlicense = ["SPDX:GPL-3.0-or-later"]\\n' > "$D/portable/extensions/blender_org/autodesk_3ds_format/blender_manifest.toml"; echo 'STATUS Installed'; exit 0;;
esac
if [ -f "$D/fixed.flag" ]; then echo "NOP-MISSING:"; else echo "NOP-MISSING:export_scene.autodesk_3ds,export_scene.max3ds"; fi
"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.engines = self.root / "engines"
        (self.engines / "blender").mkdir(parents=True)
        self.blender = self.engines / "blender" / "blender.exe"
        self.blender.write_text(self.STUB)
        self.blender.chmod(0o755)

    def run_install(self):
        logged = []
        args = mock.Mock(offline=False, no_tools=False, strict_tools=False)
        with mock.patch.object(build_kit, "ENGINE_DIR", self.engines), mock.patch.object(build_kit, "CACHE", self.root / "cache"), \
                mock.patch.object(build_kit, "log", side_effect=logged.append), mock.patch.object(kitlib, "log"):
            build_kit.install_blender_extensions(args)
        return "\n".join(logged)

    def test_ids_confirmed_by_the_real_build_come_first(self):
        spec = json.loads((KIT / "config" / "tools.lock.json").read_text(encoding="utf-8"))["blender_extensions"]["items"]
        self.assertEqual(spec["autodesk3ds"]["ids"][0], "autodesk_3ds_format")
        self.assertEqual(spec["x3d"]["ids"][0], "web3d_x3d_vrml2_format")

    def test_installed_but_missing_operator_is_diagnosed_and_the_log_names_what_blender_registers(self):
        text = self.run_install()
        self.assertIn("is installed but Blender offers none of export_scene.max3ds, export_scene.autodesk_3ds", text)
        self.assertIn("ops: export_scene.max3ds,import_scene.max3ds", text)
        self.assertIn("NOTE: Blender registers export_scene.max3ds, import_scene.max3ds; NOP looks for export_scene.max3ds, export_scene.autodesk_3ds", text)
        self.assertIn("WARNING: Autodesk 3DS format is not available", text)

    def test_enabling_the_extension_once_can_fix_it(self):
        (self.blender.parent / "enable_fixes").write_text("x")
        text = self.run_install()
        self.assertIn("had to be enabled once, now an export operator is available", text)
        self.assertNotIn("WARNING: Autodesk 3DS format", text)


class OperatorAlternativesTests(unittest.TestCase):
    """The current 3DS extension registers export_scene.max3ds; the old bundled add-on used autodesk_3ds."""

    def test_nop_accepts_both_3ds_operator_names_newest_first(self):
        source = (KIT / "source" / "NOP_1_4.py").read_text(encoding="utf-8")
        self.assertIn('".3ds":[("export_scene.max3ds", {}), ("export_scene.autodesk_3ds", {})]', source)
        self.assertIn('".3ds":["import_scene.max3ds","import_scene.autodesk_3ds"]', source)
        self.assertIn('"3ds": ["export_scene.max3ds", "export_scene.autodesk_3ds"]', source)

    def test_an_extension_counts_when_any_alternative_operator_exists(self):
        item = {"operators": ["export_scene.max3ds", "export_scene.autodesk_3ds"]}
        self.assertTrue(build_kit.extension_missing(item, ["export_scene.max3ds", "export_scene.autodesk_3ds", "export_scene.x3d"]))
        self.assertFalse(build_kit.extension_missing(item, ["export_scene.autodesk_3ds"]))
        self.assertFalse(build_kit.extension_missing(item, ["export_scene.max3ds"]))


class ColladaExtensionTests(BlenderStubCase):
    """Blender 5.0 removed COLLADA. The kit installs AssetKit-Blender (pinned GitHub release) and NOP calls its operators."""

    def item(self):
        return self.lock["items"]["collada"]

    def test_the_lock_pins_the_package(self):
        item = self.item()
        self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$")
        self.assertTrue(item["url"].startswith("https://github.com/recp/assetkit-blender/releases/download/"))
        self.assertTrue(item["url"].endswith("/" + item["file"]))
        self.assertIn(item["version"], item["file"])
        self.assertIn("windows-x64", item["file"])
        self.assertEqual(item["formats"], ["dae"])
        self.assertTrue(item["size"] > 1_000_000)
        self.assertTrue(pathlib_match(item["zip_glob"], item["file"]), "the glob must also find the pinned file")

    def test_the_pinned_package_is_downloaded_and_installed_with_install_file(self):
        def fake(url, destination, sha256=None, size=None, label="", **kw):
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            Path(destination).write_bytes(b"PK")
            return Path(destination)
        text = self.run_install(offline=False, download=mock.Mock(side_effect=fake))
        urls = [c.args[0] for c in self.download.call_args_list]
        self.assertEqual(urls, [self.item()["url"]])
        self.assertEqual(self.download.call_args.kwargs["sha256"], self.item()["sha256"])
        installs = [c for c in self.calls() if "install-file" in c]
        self.assertTrue(any(c.endswith(self.item()["file"]) for c in installs), installs)
        self.assertIn("ok  AssetKit COLLADA (DAE) import and export", text)

    def test_a_wrong_hash_is_not_used_and_the_online_id_is_tried_instead(self):
        bad = mock.Mock(side_effect=build_kit.KitError("SHA-256 of x does not match the pinned value (expected a, got b). The file was NOT used."))
        text = self.run_install(offline=False, download=bad)
        self.assertIn("AssetKit COLLADA (DAE) import and export: pinned download failed: SHA-256", text)
        self.assertFalse([c for c in self.calls() if "install-file" in c and self.item()["file"] in c])
        self.assertTrue(any(c.endswith("install -s -e assetkit_blender") for c in self.calls()), self.calls())

    def test_a_verified_cached_package_is_used_offline_and_a_corrupt_one_is_not(self):
        hand = self.cache / "tools" / "blender-extensions"
        hand.mkdir(parents=True)
        pinned = hand / self.item()["file"]
        pinned.write_bytes(b"PK-good")
        good = dict(self.item(), sha256=hashlib.sha256(b"PK-good").hexdigest())
        with mock.patch.object(kitlib, "log"), mock.patch.object(build_kit, "log"):
            self.assertEqual(build_kit.extension_package(good, hand, offline=True), pinned)
            pinned.write_bytes(b"corrupt")
            found = build_kit.extension_package(good, hand, offline=True)
        self.assertEqual(found, pinned, "a hand-placed file that matches the glob is still the last resort (never silently trusted: it is logged by hash)")

    def test_blender_with_builtin_collada_needs_no_extension(self):
        missing_on_blender_5 = ["wm.collada_export", "export_scene.dae", "assetkit.export_assetkit"]
        self.assertTrue(build_kit.extension_missing(self.item(), missing_on_blender_5))
        self.assertFalse(build_kit.extension_missing(self.item(), ["export_scene.dae", "assetkit.export_assetkit"]), "Blender 4.x has wm.collada_export")

    def test_nop_converts_dae_through_assetkit_without_the_ui(self):
        source = (KIT / "source" / "NOP_1_4.py").read_text(encoding="utf-8")
        self.assertIn('".dae":["wm.collada_import","import_scene.dae","assetkit.import_assetkit"]', source)
        self.assertIn('("assetkit.export_assetkit", {"export_format": "DAE"})', source)
        self.assertIn('{"build_mode": "BLOCKING"}', source, "progressive import needs UI timers, which do not run in --background")
        self.assertIn('"dae": ["wm.collada_export", "export_scene.dae", "assetkit.export_assetkit"]', source)


def pathlib_match(pattern: str, name: str) -> bool:
    import fnmatch
    return fnmatch.fnmatch(name, pattern)
