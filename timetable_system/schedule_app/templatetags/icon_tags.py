"""图标模板标签 —— **内联 SVG**，不引用任何图片文件与外部字体。

为什么不用图标字体/雪碧图：本项目零外网依赖、零 emoji，图标必须是随 HTML 一起
到达的矢量图形；内联 SVG 还能继承 ``currentColor``，不用为浅底/深底各准备一套。

用法：``{% load icon_tags %}`` → ``{% icon "calendar" %}`` / ``{% icon "plus" 18 %}``
"""

from __future__ import annotations

from django import template
from django.utils.html import format_html

register = template.Library()

#: 24×24 视口的路径表；一律描边（stroke=currentColor），不填充
_PATHS = {
    "calendar": '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M8 3v4M16 3v4M3 11h18"/>',
    "book": '<path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v15H6.5A2.5 2.5 0 0 0 4 20.5z"/><path d="M4 20.5V5.5"/>',
    "note": '<path d="M6 3h9l4 4v14H6z"/><path d="M15 3v4h4M9 12h7M9 16h5"/>',
    "chat": '<path d="M4 5h16v11H9l-5 4z"/><path d="M8 9h8M8 12h5"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "edit": '<path d="M4 20h4l11-11-4-4L4 16z"/><path d="M14 5l4 4"/>',
    "trash": '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/>',
    "arrow": '<path d="M5 12h14M13 6l6 6-6 6"/>',
    "back": '<path d="M19 12H5M11 6l-6 6 6 6"/>',
    "check": '<path d="M4 12l5 5L20 6"/>',
    "lock": '<rect x="5" y="10" width="14" height="10" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/>',
    "clock": '<circle cx="12" cy="12" r="8"/><path d="M12 8v4l3 2"/>',
    "users": '<circle cx="9" cy="8" r="3"/><path d="M3 20a6 6 0 0 1 12 0"/><path d="M16 6a3 3 0 0 1 0 6M21 20a6 6 0 0 0-4-5"/>',
    "chart": '<path d="M4 20V4"/><path d="M4 20h16"/><path d="M8 16v-5M13 16V7M18 16v-8"/>',
    "logout": '<path d="M10 5H5v14h5"/><path d="M15 12H9M18 8l4 4-4 4"/>',
    "search": '<circle cx="11" cy="11" r="6"/><path d="M16 16l4 4"/>',
    "grid": '<rect x="4" y="4" width="7" height="7"/><rect x="13" y="4" width="7" height="7"/><rect x="4" y="13" width="7" height="7"/><rect x="13" y="13" width="7" height="7"/>',
    "shield": '<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/>',
}


@register.simple_tag
def icon(name: str, size: int = 16, cls: str = "") -> str:
    """渲染一个内联 SVG 图标；未知名字渲染空串（不抛错，页面不该因图标崩掉）。"""
    path = _PATHS.get(name)
    if path is None:
        return ""
    return format_html(
        '<svg class="icon {}" width="{}" height="{}" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true">{}</svg>',
        cls, size, size, path,
    )
