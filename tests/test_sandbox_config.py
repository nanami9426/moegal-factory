import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sandbox_service.config import Settings, runtime_args
from sandbox_service.host import volume


class SandboxResourceSettingsTests(unittest.TestCase):
    def test_runsc_platform_is_explicit_and_persistent(self) -> None:
        initial = runtime_args([])
        self.assertEqual(initial, ["--platform=systrap", "--overlay2=none"])
        existing = [*initial, "--debug"]
        changed = runtime_args(existing, "kvm")
        self.assertEqual(changed, ["--platform=kvm", "--overlay2=none", "--debug"])
        self.assertEqual(runtime_args(changed), changed)
        self.assertEqual(runtime_args(changed, "systrap"), existing)
        self.assertEqual(existing[0], "--platform=systrap")

    def test_runsc_rejects_unknown_and_conflicting_settings(self) -> None:
        for flags in (
            ["--platform=auto"],
            ["--platform=kvm", "--platform=systrap"],
            ["-platform=systrap", "--platform=kvm"],
            ["--platform", "systrap"],
            ["--overlay2=all:memory"],
        ):
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                runtime_args(flags)
        with self.assertRaises(ValueError):
            runtime_args([], "other")

    def load_settings(self, overrides: str = "") -> Settings:
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory) / "checkout" / "sandbox_service"
            checkout.mkdir(parents=True)
            workspace = (Path(directory) / "workspaces").resolve().as_posix()
            (checkout / "sandbox.toml").write_text(
                f'''[server]
host = "127.0.0.1"
port = 5002

[sandbox]
token = "abcdefghijklmnopqrstuvwxyz1234567890"
workspace_root = "{workspace}"
control_port = 5003
image = "moegal-sandbox:python311"
filesystem_account = "moegal-files"
{overrides}
''',
                encoding="utf-8",
            )
            with patch("sandbox_service.config.DIRECTORY", checkout):
                return Settings.load()

    def test_legacy_configuration_retains_resource_limits(self) -> None:
        settings = self.load_settings()
        self.assertEqual(
            (settings.cpu_millis, settings.memory_mib, settings.disk_mib,
             settings.project_mib, settings.project_inodes),
            (500, 512, 128, 256, 16384),
        )

    def test_custom_resource_limits(self) -> None:
        settings = self.load_settings(
            "cpu_millis = 1000\nmemory_mib = 1024\ndisk_mib = 1024\n"
            "project_mib = 2048\nproject_inodes = 65536\n"
            "foreground_slots = 4\nbackground_slots = 6"
        )
        self.assertEqual(
            (settings.cpu_millis, settings.memory_mib, settings.disk_mib,
             settings.project_mib, settings.project_inodes),
            (1000, 1024, 1024, 2048, 65536),
        )
        self.assertEqual((settings.foreground_slots, settings.background_slots), (4, 6))

    def test_invalid_resource_limits_are_rejected(self) -> None:
        for name in ("cpu_millis", "memory_mib", "disk_mib", "project_mib", "project_inodes"):
            for invalid in ("0", "-1", "true", "1.5", '"1000"'):
                with self.subTest(name=name, invalid=invalid):
                    with self.assertRaisesRegex(ValueError, name):
                        self.load_settings(f"{name} = {invalid}")

    def test_invalid_volume_size_is_rejected_before_provisioning(self) -> None:
        for invalid in (0, -1, True):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, "positive size"):
                    volume("docker", Path("/var/lib/docker"), invalid)
