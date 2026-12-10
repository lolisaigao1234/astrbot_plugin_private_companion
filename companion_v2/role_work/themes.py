"""The fixed Themes that group her Interests and Watches. The model never invents one."""

THEMES = {
    "food": "美食", "games": "游戏", "acgn": "ACGN", "vtuber": "VTuber", "music": "音乐",
    "tech": "科技/编程", "science": "科学", "travel": "旅行", "vlog": "日常/Vlog", "sports": "运动",
    "film": "影视", "other": "其他",
}
OTHER = "other"
CHOICES = "、".join(f"{theme}（{label}）" for theme, label in THEMES.items())
_LABELS = {label.casefold(): theme for theme, label in THEMES.items()}


def theme_of(value):
    """Read a model-supplied Theme or its label; anything outside the fixed list counts as other."""
    theme = value.strip().casefold() if isinstance(value, str) else None
    return theme if theme in THEMES else _LABELS.get(theme, OTHER)
