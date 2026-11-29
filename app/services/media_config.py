"""把页面上的流媒体配置写进 ZLM config.ini，并支持重启。"""
import logging
import os
import re
import shutil

logger = logging.getLogger("services.media_config")


def _desired():
    from app.utils.GlobalUtils import g_config
    return {
        ("http", "port"): str(g_config.mediaHttpPort),
        ("rtsp", "port"): str(g_config.mediaRtspPort),
        ("rtmp", "port"): str(g_config.mediaRtmpPort),
        ("rtc", "port"): str(g_config.mediaRtcUdpPort),
        ("rtc", "tcpPort"): str(g_config.mediaRtcTcpPort),
        ("api", "secret"): str(g_config.mediaSecret or ""),
        ("protocol", "enable_rtmp"): "1" if g_config.mediaEnableRtmp else "0",
        ("protocol", "enable_rtsp"): "1" if g_config.mediaEnableRtsp else "0",
        ("protocol", "enable_hls"): "1" if g_config.mediaEnableHls else "0",
        ("protocol", "enable_hls_fmp4"): "1" if g_config.mediaEnableHls else "0",
    }


def sync_zlm_config(backup=True):
    """返回被修改的 key 列表；文件不存在或无需修改时返回空列表。"""
    from app.utils.GlobalUtils import g_config
    path = getattr(g_config, "mediaStartConfigPath", "") or ""
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            lines = handle.read().splitlines()
    except Exception as exc:
        logger.warning("读取 ZLM 配置失败: %s", exc)
        return []

    desired = _desired()
    section = ""
    changed = []
    output = []
    seen = set()
    for line in lines:
        stripped = line.strip()
        match = re.match(r"^\[([^\]]+)\]$", stripped)
        if match:
            section = match.group(1).strip()
            output.append(line)
            continue
        if not stripped or stripped.startswith(";") or stripped.startswith("#"):
            output.append(line)
            continue
        key_match = re.match(r"^([A-Za-z0-9_]+)\s*=", stripped)
        if not key_match:
            output.append(line)
            continue
        key = key_match.group(1)
        pair = (section, key)
        if pair not in desired:
            output.append(line)
            continue
        seen.add(pair)
        value = desired[pair]
        if stripped.split("=", 1)[1].strip() != value:
            output.append("%s=%s" % (key, value))
            changed.append("%s.%s" % (section, key))
        else:
            output.append(line)

    missing = [pair for pair in desired if pair not in seen]
    if missing:
        insert_at = len(output)
        for index, line in enumerate(output):
            match = re.match(r"^\[([^\]]+)\]$", line.strip())
            if match and match.group(1).strip() == missing[0][0]:
                insert_at = index + 1
                break
        additions = []
        for section_name, key in missing:
            additions.append("%s=%s" % (key, desired[(section_name, key)]))
            changed.append("%s.%s" % (section_name, key))
        output[insert_at:insert_at] = additions

    if not changed:
        return []
    try:
        if backup:
            shutil.copyfile(path, path + ".bak")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(output) + "\n")
    except Exception as exc:
        logger.warning("写入 ZLM 配置失败: %s", exc)
        return []
    logger.info("ZLM 配置已同步: %s", ", ".join(changed))
    return changed


def restart_media():
    try:
        from app.utils.MediaServerManager import get_media_server_manager
        return get_media_server_manager().restart()
    except Exception as exc:
        logger.exception("重启流媒体失败")
        return False, str(exc)
