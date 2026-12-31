"""WebSocket 路由。

两套模式都要能匹配：

* 独立运行（8080）：scope path 是 ``/ws/chat/<id>/``；
* 内嵌运行：挂载层剥前缀后各实现行为不一 —— channels 看到的 path 可能带
  ``/timetable`` 前缀，也可能不带。两种都写上，页面只拼一种（见 chat_room.html）。
"""

from django.urls import re_path

from . import consumers

websocket_urlpatterns = [
    re_path(r"^ws/chat/(?P<room_id>\d+)/$", consumers.ChatConsumer.as_asgi()),
    re_path(r"^timetable/ws/chat/(?P<room_id>\d+)/$", consumers.ChatConsumer.as_asgi()),
]
