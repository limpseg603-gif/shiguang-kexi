"""Agent Bridge —— 智能体调用面。

智能体对课表的**全部**读写都走这里：HTTP（独立运行）或进程内
``django.test.Client``（内嵌运行，见 ``src/timetable_embed.call_bridge``）。
学生页面不经过这个包。
"""
