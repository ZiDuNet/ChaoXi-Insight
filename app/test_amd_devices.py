"""AMD GPU / NPU device mapping tests (MAX395 branch)."""
import unittest
import os
import tempfile
from unittest.mock import patch

from app.analysis.engines import ort_devices
from app.analysis.engines import amd_capabilities
from app.analysis.engines.factory import (
    _DEVICE_OPTIONS,
    _apply_vendor_gate,
    device_options,
)


class ProviderMappingTests(unittest.TestCase):

    def test_gfx_target_version_becomes_arch_name(self):
        """KFD reports 110501 for Strix Halo; the UI needs ``gfx1151``."""
        self.assertEqual(amd_capabilities.gfx_name(110501), "gfx1151")
        self.assertEqual(amd_capabilities.gfx_name("110000"), "gfx1100")
        self.assertEqual(amd_capabilities.gfx_name(0), "")
        self.assertEqual(amd_capabilities.gfx_name(None), "")

    def test_ort_rocm_arch_without_kernels_is_reported_not_installed(self):
        """A provider that cannot run here must read "not applicable"."""
        with patch.object(amd_capabilities, "_gfx_target", return_value="gfx1151"):
            self.assertFalse(amd_capabilities.ort_rocm_kernels_for_host())
        with patch.object(amd_capabilities, "_gfx_target", return_value="gfx1100"):
            self.assertTrue(amd_capabilities.ort_rocm_kernels_for_host())
        with patch.object(amd_capabilities, "_gfx_target", return_value=""):
            self.assertTrue(amd_capabilities.ort_rocm_kernels_for_host())

    def test_rocm_maps_to_rocm_provider_and_keeps_cpu_last(self):
        with patch.object(ort_devices, "available_providers",
                          return_value=("ROCMExecutionProvider", "CPUExecutionProvider")):
            self.assertEqual(ort_devices.providers_for_device("rocm"),
                             ["ROCMExecutionProvider", "CPUExecutionProvider"])

    def test_missing_provider_is_dropped_instead_of_failing_session(self):
        """A CUDA wheel must not be asked for ROCM: ORT raises, it does not fall back."""
        with patch.object(ort_devices, "available_providers",
                          return_value=("CPUExecutionProvider",)):
            self.assertEqual(ort_devices.providers_for_device("rocm"), ["CPUExecutionProvider"])
            self.assertEqual(ort_devices.providers_for_device("npu"), ["CPUExecutionProvider"])

    def test_npu_without_vaip_config_falls_back_to_cpu(self):
        """VitisAI EP raises at session creation without vaip_config.json."""
        ort_devices._VITIS_CONFIG = None
        ort_devices._VITIS_CONFIG_CHECKED = True
        with patch.object(ort_devices, "available_providers",
                          return_value=("VitisAIExecutionProvider", "CPUExecutionProvider")):
            self.assertEqual(ort_devices.providers_for_device("npu"), ["CPUExecutionProvider"])

    def test_npu_with_vaip_config_passes_provider_options(self):
        ort_devices._VITIS_CONFIG = "/opt/ryzen_ai/vaip_config.json"
        ort_devices._VITIS_CONFIG_CHECKED = True
        with patch.object(ort_devices, "available_providers",
                          return_value=("VitisAIExecutionProvider", "CPUExecutionProvider")):
            chain = ort_devices.providers_for_device("npu")
        self.assertEqual(chain[0][0], "VitisAIExecutionProvider")
        self.assertEqual(chain[0][1]["config_file"], "/opt/ryzen_ai/vaip_config.json")
        self.assertTrue(os.path.isdir(chain[0][1]["cache_dir"]))
        self.assertEqual(chain[-1], "CPUExecutionProvider")
        self.assertTrue(ort_devices.provider_chain_effective("npu", chain))

    def test_project_local_vaip_config_is_discovered(self):
        """Staged configs avoid writing to /opt on appliance installs."""
        with tempfile.TemporaryDirectory() as root:
            staged = os.path.join(root, ".runtime", "vaip_config.json")
            os.makedirs(os.path.dirname(staged))
            with open(staged, "w", encoding="utf-8") as handle:
                handle.write("{}")
            with patch.object(ort_devices, "_project_roots", return_value=[root]), \
                    patch.dict(os.environ, {"CHAOXI_VITIS_CONFIG": ""}):
                ort_devices._VITIS_CONFIG = None
                ort_devices._VITIS_CONFIG_CHECKED = False
                self.assertEqual(ort_devices.vitis_config_path(), staged)

    def test_migraphx_chain_includes_rocm_fallback(self):
        with patch.object(ort_devices, "available_providers",
                          return_value=("MIGraphXExecutionProvider", "ROCMExecutionProvider",
                                        "CPUExecutionProvider")):
            self.assertEqual(ort_devices.providers_for_device("migraphx"),
                             ["MIGraphXExecutionProvider", "CPUExecutionProvider"])

    def test_effective_chain_accepts_any_requested_provider(self):
        self.assertTrue(ort_devices.provider_chain_effective(
            "rocm", ["ROCMExecutionProvider", "CPUExecutionProvider"]))
        self.assertTrue(ort_devices.provider_chain_effective(
            "amd", ["MIGraphXExecutionProvider", "CPUExecutionProvider"]))
        self.assertFalse(ort_devices.provider_chain_effective(
            "npu", ["CPUExecutionProvider"]))
        self.assertTrue(ort_devices.provider_chain_effective(
            "cpu", ["CPUExecutionProvider"]))

    def test_cpu_request_never_reports_fallback(self):
        self.assertTrue(ort_devices.provider_chain_effective("cpu", ["CPUExecutionProvider"]))


class DeviceOptionsTests(unittest.TestCase):
    def test_onnxruntime_offers_amd_gpu_and_npu(self):
        values = [item["value"] for item in device_options("onnxruntime")]
        self.assertIn("rocm", values)
        self.assertIn("migraphx", values)
        self.assertIn("npu", values)
        self.assertIn("cpu", values)
        self.assertIn("cuda", values)


class VendorGateTests(unittest.TestCase):
    def _status(self, names):
        return {name: {"applicable": True, "dependencies": []} for name in names}

    def test_amd_host_disables_nvidia_only_options(self):
        options = [dict(item) for item in _DEVICE_OPTIONS["onnxruntime"]]
        status = self._status([item["value"] for item in options])
        _apply_vendor_gate(options, status, {"amd": True, "nvidia": False, "intel": False})
        self.assertFalse(status["cuda"]["applicable"])
        self.assertFalse(status["tensorrt"]["applicable"])
        self.assertIn("NVIDIA", status["cuda"]["note"])
        for name in ("cpu", "rocm", "migraphx", "npu"):
            self.assertTrue(status[name]["applicable"])

    def test_nvidia_host_disables_amd_only_options(self):
        options = [dict(item) for item in _DEVICE_OPTIONS["onnxruntime"]]
        status = self._status([item["value"] for item in options])
        _apply_vendor_gate(options, status, {"amd": False, "nvidia": True, "intel": False})
        for name in ("rocm", "migraphx", "npu"):
            self.assertFalse(status[name]["applicable"])
        self.assertTrue(status["cuda"]["applicable"])
        self.assertTrue(status["tensorrt"]["applicable"])

    def test_cpu_only_host_keeps_all_options(self):
        options = [dict(item) for item in _DEVICE_OPTIONS["onnxruntime"]]
        status = self._status([item["value"] for item in options])
        _apply_vendor_gate(options, status, {"amd": False, "nvidia": False, "intel": False})
        for name in ("cpu", "cuda", "tensorrt", "rocm", "migraphx", "npu"):
            self.assertTrue(status[name]["applicable"])
        # DirectML is Windows-only, which is a platform limit, not a vendor one.
        self.assertFalse(status["dml"]["applicable"])

    def test_engine_options_carry_selectable_flag(self):
        from app.analysis.engines import factory
        snapshot = {
            "gpu": {"present": True},
            "npu": {"present": True, "node": "/dev/accel/accel0",
                    "vitis_config": True, "xrt": True},
            "ratings": {},
        }
        with patch.object(factory, "_nvidia_gpu_present", return_value=False), \
                patch.object(factory, "_intel_gpu_present", return_value=False), \
                patch.object(factory, "_intel_npu_present", return_value=False), \
                patch.object(factory, "_rockchip_npu_present", return_value=False), \
                patch("app.analysis.engines.ort_devices.provider_library_present",
                      side_effect=lambda name: name.startswith("VitisAI")):
            item = factory._build_engine_item("onnxruntime", True, "1.30.0", snapshot)
        by_value = {opt["value"]: opt for opt in item["device_options"]}
        self.assertFalse(by_value["cuda"]["selectable"])
        self.assertTrue(by_value["npu"]["selectable"])
        self.assertEqual(by_value["cuda"]["reason"], "本机为 AMD 平台，NVIDIA 专用")

    def test_torch_cuda_build_detection(self):
        from app.analysis.engines import factory
        with patch.object(factory, "_package_version", return_value="2.9.0"):
            self.assertTrue(factory._torch_cuda_build())
        with patch.object(factory, "_package_version", return_value="2.10.0+cpu"):
            self.assertFalse(factory._torch_cuda_build())
        with patch.object(factory, "_package_version", return_value="2.10.0+rocm6.4"):
            self.assertFalse(factory._torch_cuda_build())

    def test_provider_without_local_kernels_reports_not_applicable(self):
        """gfx1151 has no ORT ROCm kernels: the reason is the arch, not a package."""
        from app.analysis.engines import factory
        snapshot = {
            "gpu": {"present": True, "kfd": True, "gfx": "gfx1151",
                    "ort_rocm_kernels": False},
            "npu": {"present": True, "node": "/dev/accel/accel0",
                    "vitis_config": True, "xrt": True},
            "ratings": {},
        }
        with patch.object(factory, "_nvidia_gpu_present", return_value=False), \
                patch.object(factory, "_intel_gpu_present", return_value=False), \
                patch.object(factory, "_intel_npu_present", return_value=False), \
                patch("app.analysis.engines.ort_devices.provider_library_present",
                      side_effect=lambda name: name.startswith("VitisAI")):
            item = factory._build_engine_item("onnxruntime", True, "1.30.0", snapshot)
        by_value = {opt["value"]: opt for opt in item["device_options"]}
        self.assertFalse(by_value["rocm"]["selectable"])
        self.assertIn("不适用", by_value["rocm"]["reason"])
        self.assertIn("gfx1151", by_value["rocm"]["reason"])
        # The NPU is unaffected: it uses the Ryzen AI build of ORT.
        self.assertTrue(by_value["npu"]["selectable"])

    def test_pytorch_offers_rocm_but_not_npu(self):
        """PyTorch has no generic XDNA backend; offering it would silently fail."""
        values = [item["value"] for item in device_options("yolo_pytorch")]
        self.assertIn("rocm", values)
        self.assertNotIn("npu", values)

    def test_openvino_offers_npu(self):
        values = [item["value"] for item in device_options("openvino")]
        self.assertIn("npu", values)

    def test_unknown_engine_falls_back_to_default_options(self):
        self.assertEqual(device_options("nonexistent"),
                         device_options("yolo_pytorch"))


class OpenVinoDeviceMappingTests(unittest.TestCase):
    def test_npu_and_amd_gpu_map_to_real_openvino_devices(self):
        from app.analysis.engines.openvino_engine import _device_for
        self.assertEqual(_device_for("npu"), "NPU")
        self.assertEqual(_device_for("amd_npu"), "NPU")
        self.assertEqual(_device_for("rocm"), "GPU")
        self.assertEqual(_device_for("migraphx"), "GPU")
        self.assertEqual(_device_for("cpu"), "CPU")
        self.assertEqual(_device_for("cuda"), "GPU")


class PytorchDeviceMappingTests(unittest.TestCase):
    def test_rocm_is_treated_as_torch_cuda_device(self):
        from app.analysis.engines import yolo_pytorch_engine

        class FakeCuda(object):
            @staticmethod
            def is_available():
                return True

        class FakeTorch(object):
            cuda = FakeCuda()

        with patch.object(yolo_pytorch_engine, "_TORCH_AVAILABLE", True), \
                patch.object(yolo_pytorch_engine, "torch", FakeTorch()):
            self.assertEqual(
                yolo_pytorch_engine._normalize_device("rocm", "yolo8"), "cuda")

    def test_npu_falls_back_to_cpu(self):
        from app.analysis.engines.yolo_pytorch_engine import _normalize_device
        self.assertEqual(_normalize_device("npu", "yolo8"), "cpu")


class AmdProbeTests(unittest.TestCase):
    def test_backend_rounded_npu_provider_is_accepted(self):
        """Ryzen AI 1.2+ names the EP RyzenAI, older stacks name it VitisAI."""
        ort_devices._AVAILABLE_PROVIDERS = ("RyzenAIExecutionProvider", "CPUExecutionProvider")
        ort_devices._VITIS_CONFIG = "/opt/ryzen_ai/vaip_config.json"
        ort_devices._VITIS_CONFIG_CHECKED = True
        try:
            chain = ort_devices.providers_for_device("npu")
        finally:
            ort_devices._AVAILABLE_PROVIDERS = None
            ort_devices._VITIS_CONFIG = None
            ort_devices._VITIS_CONFIG_CHECKED = False
        self.assertEqual(chain[0][0], "RyzenAIExecutionProvider")
        self.assertEqual(chain[-1], "CPUExecutionProvider")

    def test_rocm_requires_compute_node_not_just_a_card(self):
        from app.analysis.engines.amd_capabilities import _rocm_ready
        self.assertTrue(_rocm_ready(True, True, True))
        self.assertFalse(_rocm_ready(True, False, True))
        self.assertFalse(_rocm_ready(True, True, False))

    def test_npu_needs_all_three_layers(self):
        from app.analysis.engines.amd_capabilities import _npu_ready
        self.assertTrue(_npu_ready(True, True, True))
        self.assertFalse(_npu_ready(True, False, True))
        self.assertFalse(_npu_ready(True, True, False))
        self.assertFalse(_npu_ready(False, True, True))


class ListEnginesTests(unittest.TestCase):
    SNAPSHOT = {
        "gpu": {"present": True, "kfd": False, "rocm": False, "migraphx": False},
        "npu": {"present": True, "node": False, "xrt": False, "vitis_config": ""},
        "ratings": {"rocm": False, "migraphx": False, "npu": False},
    }

    def test_lightweight_listing_never_imports_engines(self):
        from app.analysis.engines import factory
        with patch.object(factory, "_amd_snapshot", return_value=self.SNAPSHOT), \
                patch.object(factory, "_load_engine_class",
                             side_effect=AssertionError("must not import engines")):
            engines = factory.list_engines()
        self.assertEqual([item["name"] for item in engines],
                         ["yolo_pytorch", "onnxruntime", "rknn", "openvino"])
        for item in engines:
            self.assertIsInstance(item["device_status"], dict)
            self.assertIsInstance(item["missing_dependencies"], list)
            if item["name"] != "rknn":
                self.assertTrue(item["device_status"]["cpu"]["applicable"])

    def test_openvino_gpu_and_npu_are_not_applicable_on_amd(self):
        """An AMD host where OpenVINO enumerates CPU only must not offer GPU/NPU.

        Newer OpenVINO releases can drive GPUs from other vendors, so the
        gate follows the runtime enumeration instead of the host vendor.  The
        stub pins that enumeration to CPU so the test does not depend on what
        the CI machine happens to expose.
        """
        from app.analysis.engines import factory
        with patch.object(factory, "_amd_snapshot", return_value=self.SNAPSHOT), \
                patch.object(factory, "_intel_gpu_present", return_value=False), \
                patch.object(factory, "_intel_npu_present", return_value=False), \
                patch.object(factory, "_openvino_devices", return_value=["CPU"]), \
                patch.object(factory, "_openvino_plugin", return_value=False), \
                patch.object(factory, "_first_dri_render", return_value=""):
            openvino = [item for item in factory.list_engines()
                        if item["name"] == "openvino"][0]
        self.assertFalse(openvino["device_status"]["gpu"]["applicable"])
        self.assertFalse(openvino["device_status"]["npu"]["applicable"])
        self.assertIn("GPU", openvino["device_status"]["gpu"]["note"])
        self.assertIn("NPU", openvino["device_status"]["npu"]["note"])

    def test_openvino_gpu_follows_runtime_enumeration(self):
        """An enumerated GPU wins over the host-vendor label.

        Recent OpenVINO builds run on NVIDIA GPUs, so a detected ``GPU``
        device must stay selectable on a non-Intel host.
        """
        from app.analysis.engines import factory
        with patch.object(factory, "_amd_snapshot", return_value=self.SNAPSHOT), \
                patch.object(factory, "_intel_gpu_present", return_value=False), \
                patch.object(factory, "_intel_npu_present", return_value=False), \
                patch.object(factory, "_openvino_devices",
                             return_value=["CPU", "GPU"]), \
                patch.object(factory, "_openvino_plugin", return_value=True), \
                patch.object(factory, "_first_dri_render", return_value="/dev/dri/renderD128"):
            openvino = [item for item in factory.list_engines()
                        if item["name"] == "openvino"][0]
        self.assertTrue(openvino["device_status"]["gpu"]["applicable"])
        self.assertFalse(openvino["device_status"]["npu"]["applicable"])

    def test_rknn_is_arm_only(self):
        """RKNN is a Rockchip NPU runtime, not an x86 fallback engine.

        On x86 the UI must say "not compatible" instead of "not installed":
        no pip package can make a Rockchip NPU appear.
        """
        from app.analysis.engines import factory
        with patch.object(factory.platform, "machine", return_value="x86_64"):
            self.assertFalse(factory._engine_compatible("rknn"))
        with patch.object(factory.platform, "machine", return_value="aarch64"):
            self.assertTrue(factory._engine_compatible("rknn"))


if __name__ == "__main__":
    unittest.main()
