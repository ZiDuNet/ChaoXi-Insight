import json
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase

from app.services import platform_profile
from app.utils.runtime_paths import resolve_config_path, resolve_settings_path


class RuntimePathTests(SimpleTestCase):
    def test_config_path_defaults_to_project_root(self):
        path = resolve_config_path("/srv/chaoxi", {})
        self.assertEqual(path, "/srv/chaoxi/config.json")

    def test_config_path_env_supports_relative_and_absolute_values(self):
        self.assertEqual(
            resolve_config_path("/srv/chaoxi", {"CHAOXI_CONFIG_PATH": "etc/config.json"}),
            "/srv/chaoxi/etc/config.json",
        )
        self.assertEqual(
            resolve_config_path("/srv/chaoxi", {"CHAOXI_CONFIG_PATH": "/data/config.json"}),
            "/data/config.json",
        )

    def test_settings_path_is_independent(self):
        self.assertEqual(
            resolve_settings_path("/srv/chaoxi", {"CHAOXI_SETTINGS_PATH": "settings-prod.json"}),
            "/srv/chaoxi/settings-prod.json",
        )


class PlatformProfileTests(SimpleTestCase):
    def _detect(self, machine="x86_64", nvidia=False, amd=False, rockchip=False):
        with patch.object(platform_profile.platform, "machine", return_value=machine), \
                patch.object(platform_profile, "_nvidia_info",
                             return_value={"present": nvidia, "name": "GPU"} if nvidia else {"present": False}), \
                patch.object(platform_profile, "_amd_info",
                             return_value={"present": amd} if amd else {"present": False}), \
                patch.object(platform_profile, "_rockchip_info",
                             return_value={"present": rockchip, "nodes": ["/dev/rknpu"] if rockchip else []}), \
                patch.object(platform_profile, "_intel_npu", return_value={"present": False}), \
                patch.object(platform_profile, "_ffmpeg_profile",
                             return_value={"path": "ffmpeg", "probe": None}):
            return platform_profile.detect_platform(root="/tmp/nonexistent-chaoxi")

    def test_accelerator_priority_and_zlm_arch(self):
        rockchip = self._detect("aarch64", nvidia=True, rockchip=True)
        self.assertEqual(rockchip["accelerator"], "rockchip")
        self.assertEqual(rockchip["npu"], "rockchip-rknpu")
        self.assertEqual(rockchip["zlm"]["binary"], "zlm/bin.arm.gcc9.4/chaoxi_insight_zlm")
        self.assertEqual(rockchip["requirements"], "requirements-linux-arm64.txt")

        nvidia = self._detect("x86_64", nvidia=True)
        self.assertEqual(nvidia["accelerator"], "nvidia")
        self.assertEqual(nvidia["zlm"]["binary"], "zlm/bin.x86.gcc9.4/chaoxi_insight_zlm")
        self.assertEqual(nvidia["docker_target"], "nvidia")

    def test_amd_npu_and_vaapi_device(self):
        with patch.object(platform_profile, "_exists", side_effect=lambda p: p == "/dev/accel/accel0"):
            with patch.object(platform_profile.platform, "machine", return_value="x86_64"), \
                    patch.object(platform_profile, "_nvidia_info", return_value={"present": False}), \
                    patch.object(platform_profile, "_amd_info",
                                 return_value={"present": True, "render_node": "/dev/dri/renderD128"}), \
                    patch.object(platform_profile, "_rockchip_info",
                                 return_value={"present": False, "nodes": []}), \
                    patch.object(platform_profile, "_intel_npu", return_value={"present": False}), \
                    patch.object(platform_profile, "_ffmpeg_profile",
                                 return_value={"path": "ffmpeg", "probe": None}):
                profile = platform_profile.detect_platform(root="/tmp/nonexistent-chaoxi")
        self.assertEqual(profile["accelerator"], "amd")
        self.assertEqual(profile["npu"], "amd-xdna")
        self.assertEqual(profile["video"]["vaapi_device"], "/dev/dri/renderD128")

    def test_apply_config_profile_only_rewrites_machine_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({
                "mediaStartPath": "zlm/bin.arm.gcc9.4/chaoxi_insight_zlm",
                "mediaStartConfigPath": "zlm/bin.arm.gcc9.4/config.ini",
                "adminPort": 10001,
                "analysisVaapiDevice": "",
            }), encoding="utf-8")
            os.chmod(path, 0o600)
            profile = {
                "os": {"machine": "x86_64"},
                "accelerator": "nvidia",
                "gpu": {},
            }
            data = platform_profile.apply_config_profile(path, profile, root=directory)
            self.assertEqual(
                data["mediaStartPath"], "zlm/bin.x86.gcc9.4/chaoxi_insight_zlm")
            self.assertEqual(data["adminPort"], 10001)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


class PlatformCheckCommandTests(SimpleTestCase):
    def test_json_output_and_env_file(self):
        profile = {
            "os": {"system": "Linux", "release": "test", "machine": "x86_64",
                   "distro": {}, "container": False},
            "accelerator": "nvidia", "npu": "none", "npu_node": "",
            "gpu": {"nvidia": {}, "amd": {}, "rockchip": {}},
            "video": {"decoder": "ffmpeg_cuda", "ffmpeg": {"path": "ffmpeg", "probe": None},
                      "vaapi_device": ""},
            "zlm": {"dir": "", "binary": "", "available": False},
            "requirements": "requirements-linux.txt", "docker_target": "nvidia",
            "warnings": [],
        }
        with tempfile.TemporaryDirectory() as directory, \
                patch("app.management.commands.platform_check.platform_profile.detect_platform",
                      return_value=profile):
            env_file = Path(directory) / "platform.env"
            stdout = io.StringIO()
            call_command(
                "platform_check", "--json", "--write-env", str(env_file), stdout=stdout)
            self.assertIn('"accelerator": "nvidia"', stdout.getvalue())
            text = env_file.read_text(encoding="utf-8")
            self.assertIn("CHAOXI_PLATFORM=nvidia", text)
            self.assertIn("CHAOXI_VIDEO_DECODER=ffmpeg_cuda", text)


if __name__ == "__main__":
    unittest.main()
