"""业务算法的业务域定义与旧数据归类。

业务域用于在布控弹窗里对算法做分组/筛选，也用于摄像头分组联动。
这里不依赖 Django，迁移脚本可直接复用。
"""

DOMAINS = (
    ("perimeter", "周界防范"),
    ("personnel", "人员管理"),
    ("vehicle", "车辆通行"),
    ("safety", "安全生产"),
    ("general", "综合其他"),
)

DOMAIN_LABELS = dict(DOMAINS)
DOMAIN_KEYS = tuple(key for key, _ in DOMAINS)

# 命中顺序很重要：先判断更具体的业务，再落到通用周界。
_DOMAIN_KEYWORDS = (
    ("vehicle", ("车辆", "车牌", "汽车", "货车", "违停", "车位", "停车场")),
    ("safety", ("烟火", "火点", "冒烟", "明火", "安全帽", "工服", "反光衣",
                "吸烟", "打电话", "玩手机", "摔倒", "跌倒", "睡岗", "抽烟")),
    ("personnel", ("人员", "人流", "客流", "人数", "离岗", "脱岗", "聚集",
                   "拥挤", "密度", "滞留", "徘徊", "逗留")),
    ("perimeter", ("周界", "入侵", "翻越", "攀爬", "越线", "越界", "闯入",
                   "围墙", "围栏", "禁区", "警戒")),
)


def infer_domain(name="", post_process=""):
    """按算法名称/后处理推断业务域，用于老数据补默认值。"""
    name = (name or "").strip()
    for key, words in _DOMAIN_KEYWORDS:
        for word in words:
            if word in name:
                return key
    post = (post_process or "").strip().upper()
    if post in ("LINE_CROSS", "LINE_COUNT", "DIRECTION", "AREA"):
        return "perimeter"
    if post in ("DWELL", "DENSITY", "ABSENCE"):
        return "personnel"
    return "general"


def normalize_domain(value):
    value = (value or "").strip().lower()
    return value if value in DOMAIN_KEYS else "general"
