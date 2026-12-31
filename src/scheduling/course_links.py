"""课表课程 ↔ 学习通课程 的关联表（智能体侧持有）。

为什么关联表在智能体侧，而不是写回课表
--------------------------------------
产品口径（2026-09-20 涵尊确认）：

* **课表是主体** —— 学生自己上传 / 自己创建的课程，含时间与地点；
* **学习通是辅助** —— 职责是「确认这门课是不是同一门」，进而「抓这门课的作业与任务」，
  最终服务于个性化学习方案与学习路径。

由此推出三条设计结论：

1. **不从学习通往课表塞课程**。学习通课程列表只有「课程名 / 教师 / courseid」，
   没有时间地点；而课表侧 ``SyhCourse`` 的粒度是「一个上课时段」，
   ``time_slot`` / ``week_day`` 都是必填。数据上就不成立，硬凑只会往课表里灌垃圾。
   （唯一的例外是「一键建课」：那是一张**显式的、学生自己点的**空白课程卡片，
   见 ``agent_bridge`` 的 ``courses/`` 端点。）

2. **关联数据属于智能体侧**。课表系统只需要「课程」这个概念，不必知道学习通的存在。
   把学习通 id 塞进 ``SyhCourse.course_code`` 会让「课程代码」语义混乱，
   还得动课表侧的模型与迁移 —— 关联表放这里，**课表侧零改动**。

3. **关联表的直接消费方是下游**：按课程抓作业（``cx.get_my_assignments``）、
   个性化学习方案（P4）、课程推荐（P5）都靠它把「课表里的课程名」
   翻译成「学习通 courseid / clazzid」。

存储（2026-09-20 起**按学期分组**）
----------------------------------
``data/course_links/{username}.json``，**原子写**（临时文件 + ``os.replace``），
避免「写一半崩掉」留下半截 JSON 把好数据一起带走。结构::

    {
      "username": "student",
      "updated_at": "2026-09-20T09:30:00+08:00",
      "semesters": {
        "2025-2026-2": {
          "updated_at": "2026-09-20T09:30:00+08:00",
          "links": [
            {
              "timetable_course_name": "高等数学A1",   # 课表侧课程名（学期内的关联主键）
              "chaoxing_course_id": "267095290",
              "chaoxing_clazz_id": "12345678",
              "chaoxing_name": "高等数学A1 26-27（1）", # 学习通侧原名，便于人工复核
              "teacher": "陈军刚",
              "source": "align",
              "confirmed_at": "2026-09-20T09:30:00+08:00"
            }
          ]
        }
      }
    }

**为什么必须按学期分组**（涵尊 2026-09-20 决定）：同一门课在不同学期是**不同的课** ——
学习通上每学期重新开课、courseid 也变（「高等数学A1 25-26（1）」与「高等数学A1 26-27（1）」
是两个不同的 courseid）。若不分学期，换学期后旧关联会被当成仍然有效，
下游就会拿着**上学期的 courseid** 去抓作业。所以 semester 是关联的**组成部分**，不是附属标签。

关联主键是**课表侧课程名**（在学期之内）：一门课在课表里可能有多个时段（多条记录），
但对学习通而言只有一门课 —— 用课名做键，天然把多时段归并到一条关联上。

旧格式兼容
----------
2026-09-20 之前的文件是「顶层 ``links`` 数组」（没有学期概念）。读到旧结构时归入
``__legacy__`` 学期并**保持可读**；下次保存自动升格为新结构。
这样既不会丢数据，也不至于让旧数据混进某个真实学期里被误用。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from src.config import settings

#: 用户名允许的字符集 —— 它会被拼进文件名，必须防路径穿越
_SAFE_USERNAME = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")

#: 学期字段允许的字符集（形如 2025-2026-2；不在这里做语义校验，只防注入）
_SAFE_SEMESTER = re.compile(r"^[A-Za-z0-9_.\-]{0,20}$")

#: 旧版格式（无学期）的归入位置 —— 单独一格，避免混进真实学期被误用
LEGACY_SEMESTER = "__legacy__"


class CourseLinkError(ValueError):
    """关联表读写失败（用户名非法 / 文件损坏等），供上层转成可读错误。"""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _safe_username(username: str) -> str:
    u = (username or "").strip()
    if not _SAFE_USERNAME.match(u):
        raise CourseLinkError(
            f"用户名不合法：{username!r}（只允许字母、数字、下划线、点、连字符，≤64 字符）"
        )
    return u


def _safe_semester(semester: str) -> str:
    s = (semester or "").strip()
    if not _SAFE_SEMESTER.match(s):
        raise CourseLinkError(f"学期取值不合法：{semester!r}")
    return s


def links_dir() -> Path:
    return settings.data_dir / "course_links"


def links_path(username: str) -> Path:
    return links_dir() / f"{_safe_username(username)}.json"


def _atomic_write(path: Path, text: str) -> None:
    """临时文件 + os.replace 原子替换。

    直接 ``write_text`` 在写一半时崩溃会留下**半截 JSON** —— 下次读就报解析错，
    且原始数据已经没了。本项目已因「读-改-写」被覆盖踩过一次同类坑（8 处只留 3 处）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_document(username: str) -> dict[str, Any]:
    """读取整份文档（含所有学期）。文件不存在时返回空文档（首次使用是正常状态）。

    文件**损坏**时抛 :class:`CourseLinkError`，而不是静默返回空表 ——
    静默返回空表会让用户以为「以前的关联丢了」，且下一次保存就把坏文件覆盖掉，
    真实数据再无找回可能。
    """
    path = links_path(username)
    u = _safe_username(username)
    if not path.exists():
        return {"username": u, "updated_at": None, "semesters": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise CourseLinkError(
            f"关联表文件损坏，已停止读写以免覆盖：{path}（{e}）"
        ) from e
    if not isinstance(data, dict):
        raise CourseLinkError(f"关联表格式非法（应为对象）：{path}")

    semesters = data.get("semesters")
    if isinstance(semesters, dict):
        return {
            "username": data.get("username") or u,
            "updated_at": data.get("updated_at"),
            "semesters": {
                str(k): {
                    "updated_at": (v or {}).get("updated_at"),
                    "links": [dict(x) for x in ((v or {}).get("links") or [])
                              if isinstance(x, dict)],
                }
                for k, v in semesters.items() if isinstance(v, dict)
            },
        }

    # ── 旧格式（顶层 links，无学期）→ 归入 __legacy__，保持可读，不丢数据 ──
    legacy_links = data.get("links")
    if isinstance(legacy_links, list):
        return {
            "username": data.get("username") or u,
            "updated_at": data.get("updated_at"),
            "semesters": {
                LEGACY_SEMESTER: {
                    "updated_at": data.get("updated_at"),
                    "links": [dict(x) for x in legacy_links if isinstance(x, dict)],
                }
            },
        }
    raise CourseLinkError(f"关联表缺少 semesters 分组（也不是旧版 links 数组）：{path}")


def load(username: str, semester: str = "") -> dict[str, Any]:
    """读取**指定学期**的关联。

    Returns:
        ``{"username", "semester", "updated_at", "total", "links", "semesters"}``
        —— ``semesters`` 是该用户已有分组的学期清单（供界面提示）；
        ``total`` 与写入侧（``upsert``/``save``）同名同义，读方不必自己数。
    """
    s = _safe_semester(semester)
    doc = load_document(username)
    bucket = doc["semesters"].get(s) or {"updated_at": None, "links": []}
    links = [dict(x) for x in bucket.get("links") or []]
    return {
        "username": doc["username"],
        "semester": s,
        "updated_at": bucket.get("updated_at"),
        "total": len(links),
        "links": links,
        "semesters": sorted(doc["semesters"].keys()),
    }


def save(username: str, semester: str, links: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """把**指定学期**的关联整体覆盖保存（调用方负责已合并好列表）。"""
    u = _safe_username(username)
    s = _safe_semester(semester)
    doc = load_document(u)
    doc["semesters"][s] = {"updated_at": _now(), "links": [dict(x) for x in links]}
    doc["username"] = u
    doc["updated_at"] = _now()
    _atomic_write(
        links_path(u),
        json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
    )
    return {
        "username": u,
        "semester": s,
        "updated_at": doc["semesters"][s]["updated_at"],
        "links": doc["semesters"][s]["links"],
        "semesters": sorted(doc["semesters"].keys()),
    }


def upsert(username: str, semester: str, incoming: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """在**指定学期内**按 ``timetable_course_name`` 合并写入（同名校准覆盖，不产生重复）。

    幂等：同一批关联连续提交两次，第二次全部命中已有条目，列表长度不变。
    **跨学期互不干扰** —— 另一个学期的同名课程不会被这次写入碰到。
    """
    current = load(username, semester)
    by_name: dict[str, dict[str, Any]] = {
        str(x.get("timetable_course_name") or "").strip(): x for x in current["links"]
    }

    added, updated = 0, 0
    for raw in incoming:
        item = dict(raw)
        key = str(item.get("timetable_course_name") or "").strip()
        if not key:
            continue
        item["timetable_course_name"] = key
        item["semester"] = current["semester"]
        item.setdefault("source", "align")
        item["confirmed_at"] = _now()
        if key in by_name:
            if by_name[key] != item:
                updated += 1
        else:
            added += 1
        by_name[key] = item

    merged = list(by_name.values())
    payload = save(username, semester, merged)
    return {
        "added": added,
        "updated": updated,
        "total": len(merged),
        "summary": (
            f"学期 {semester}：新增 {added} 门、更新 {updated} 门，"
            f"当前共 {len(merged)} 门关联"
        ),
        **payload,
    }


def drop(username: str, semester: str, names: Iterable[str]) -> dict[str, Any]:
    """在**指定学期内**按课表课程名删除关联。返回删除条数。"""
    current = load(username, semester)
    targets = {str(n or "").strip() for n in names if str(n or "").strip()}
    kept = [x for x in current["links"]
            if str(x.get("timetable_course_name") or "").strip() not in targets]
    removed = len(current["links"]) - len(kept)
    payload = save(username, semester, kept)
    return {"removed": removed, "total": len(kept), **payload}


def list_semesters(username: str) -> list[str]:
    """该用户已有分组的学期清单（不含旧格式归档格 ``__legacy__``）。"""
    doc = load_document(username)
    return sorted(k for k in doc["semesters"] if k != LEGACY_SEMESTER)


def index_by_name(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """把关联列表转成 ``课表课程名 → 关联`` 的字典（供对齐结果标注「已关联」）。"""
    out: dict[str, dict[str, Any]] = {}
    for x in payload.get("links") or []:
        name = str(x.get("timetable_course_name") or "").strip()
        if name:
            out[name] = x
    return out


def find(payload: dict[str, Any], name: str) -> Optional[dict[str, Any]]:
    return index_by_name(payload).get((name or "").strip())
