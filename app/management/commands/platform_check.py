"""Inspect and normalise the host/container deployment profile."""
import json
import os
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from app.services import platform_profile
from app.utils.runtime_paths import resolve_config_path


class Command(BaseCommand):
    help = "检测 CPU/GPU/NPU、视频解码、ZLM 与依赖清单，并可修正运行配置"

    def add_arguments(self, parser):
        parser.add_argument("--json", action="store_true", help="输出 JSON")
        parser.add_argument("--probe", action="store_true",
                            help="实际探测 FFmpeg 硬件解码能力（会启动短进程）")
        parser.add_argument("--fix-config", action="store_true",
                            help="按当前架构修正 CHAOXI_CONFIG_PATH 中的媒体路径")
        parser.add_argument("--write-env", default="",
                            help="把非敏感平台变量写入指定 env 文件")
        parser.add_argument("--quiet", action="store_true", help="只输出错误")

    def handle(self, *args, **options):
        profile = platform_profile.detect_platform(probe_ffmpeg=options["probe"])
        config_path = resolve_config_path()

        if options["fix_config"]:
            try:
                platform_profile.apply_config_profile(config_path, profile)
            except (OSError, ValueError) as error:
                raise CommandError("修正配置失败: %s" % error) from error

        if options["write_env"]:
            path = Path(options["write_env"]).expanduser()
            if not path.is_absolute():
                path = Path.cwd() / path
            path.parent.mkdir(parents=True, exist_ok=True)
            lines = [
                "# 由 manage.py platform_check --write-env 生成；重新生成会覆盖本文件",
            ]
            for key, value in platform_profile.env_values(profile).items():
                lines.append("%s=%s" % (key, value))
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)

        if options["json"]:
            self.stdout.write(json.dumps(profile, ensure_ascii=False, indent=2))
            return
        if options["quiet"]:
            return

        os_info = profile["os"]
        gpu = profile["gpu"]
        video = profile["video"]
        self.stdout.write("平台: %s %s (%s)" % (
            os_info["system"], os_info["release"], os_info["machine"]))
        if os_info.get("distro", {}).get("pretty"):
            self.stdout.write("发行版: %s" % os_info["distro"]["pretty"])
        self.stdout.write("容器: %s" % ("是" if os_info["container"] else "否"))
        self.stdout.write("加速器: %s" % profile["accelerator"])
        self.stdout.write("NPU: %s%s" % (
            profile["npu"],
            " (%s)" % profile["npu_node"] if profile["npu_node"] else "",
        ))
        if gpu["nvidia"].get("name"):
            self.stdout.write("NVIDIA: %s / 驱动 %s / %s MB" % (
                gpu["nvidia"]["name"], gpu["nvidia"].get("driver", "?"),
                gpu["nvidia"].get("memory_mb", "?")))
        if gpu["amd"].get("name"):
            self.stdout.write("AMD: %s" % gpu["amd"]["name"])
        if gpu["rockchip"].get("nodes"):
            self.stdout.write("Rockchip 节点: %s" % ", ".join(gpu["rockchip"]["nodes"]))
        self.stdout.write("FFmpeg: %s" % video["ffmpeg"]["path"])
        self.stdout.write("视频解码: %s" % video["decoder"])
        if video["ffmpeg"].get("probe"):
            probe = video["ffmpeg"]["probe"]
            self.stdout.write("FFmpeg 探测: %s (%s)" % (
                probe.get("preferred", "?"), probe.get("reason", "?")))
        self.stdout.write("ZLM: %s%s" % (
            profile["zlm"]["binary"] or "无内置二进制",
            "" if profile["zlm"]["available"] else " [不可用]",
        ))
        self.stdout.write("依赖清单: %s" % profile["requirements"])
        for warning in profile.get("warnings") or []:
            self.stdout.write(self.style.WARNING("警告: %s" % warning))
