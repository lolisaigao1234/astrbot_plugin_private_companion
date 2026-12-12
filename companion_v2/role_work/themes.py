"""The fixed Themes that group her Interests and Watches. The model never invents one."""

THEMES = {
    "food": "美食", "games": "游戏", "acgn": "ACGN", "vtuber": "VTuber", "music": "音乐",
    "tech": "科技/编程", "science": "科学", "travel": "旅行", "vlog": "日常/Vlog", "sports": "运动",
    "film": "影视", "other": "其他",
}
OTHER = "other"
_DISPLAY = {theme: f"{theme}（{label}）" for theme, label in THEMES.items()}
CHOICES = "、".join(_DISPLAY.values())
_BY_TEXT = {text.casefold(): theme for theme, label in THEMES.items()
            for text in (theme, label, _DISPLAY[theme])}


def theme_of(value):
    """Read a fixed Theme ID, label or full prompt choice. Anything else counts as other."""
    return _BY_TEXT.get(value.strip().casefold(), OTHER) if isinstance(value, str) else OTHER
