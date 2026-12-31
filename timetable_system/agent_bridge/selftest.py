"""Agent Bridge 自检 —— 不起服务、进程内直打端点，含写后自清理。

用法（在课表项目根目录）：
    .venv/Scripts/python.exe agent_bridge/selftest.py

覆盖：
  1. 鉴权：无 Token / 错 Token → 401；正确 → 200；未配置 Token → 503（单独断言）
  2. 读：学期去重、课程字段完整、未知用户 404
  3. 幂等：把读到的课程原样导回，必须 0 新建
  4. 校验：非法学期 / 节次 / 星期 / 周次一律被拒（ok=false，且不落库）
  5. 写：新建一门测试课 → 计数 +1/+1 → 重复导入为已存在 → **清理并复核回基线**
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "schedule_system.settings")

import django  # noqa: E402

django.setup()

from django.test import Client  # noqa: E402

from schedule_app.models import SyhCourse, SyhSchedule  # noqa: E402

TEST_COURSE = "__bridge_selftest__"
TEST_WEEKDAY = 7
TEST_SLOT = "11-12节"

PASS, FAIL = [], []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"  {'[OK]' if ok else '[!!]'} {name}" + (f"  —— {detail}" if detail else ""))


def main() -> int:
    token = ""
    token_file = Path(__file__).resolve().parent / ".token"
    if token_file.exists():
        token = token_file.read_text(encoding="utf-8").strip()
    if not token:
        print("！！未找到 agent_bridge/.token，请先配置 Token 再运行自检")
        return 1

    auth = {"HTTP_X_AGENT_TOKEN": token}
    c = Client()

    print("═══ 1. 鉴权 ═══")
    check("无 Token → 401", c.get("/agent-bridge/ping/").status_code == 401)
    check("错 Token → 401",
          c.get("/agent-bridge/ping/", HTTP_X_AGENT_TOKEN="wrong-token").status_code == 401)
    r = c.get("/agent-bridge/ping/", **auth)
    check("正确 Token → 200", r.status_code == 200, str(r.json()))

    username = input_user(c, auth)
    if username is None:
        return 1

    print("\n═══ 2. 读 ═══")
    r = c.get(f"/agent-bridge/semesters/?username={username}", **auth)
    body = r.json()
    sems = body["semesters"]
    check("学期已去重", len(sems) == len(set(sems)), str(sems))
    check("标注不规范学期", "invalid_semesters" in body, f"invalid={body['invalid_semesters']}")

    r = c.get(f"/agent-bridge/courses/?username={username}", **auth)
    courses = r.json()["courses"]
    check("课程可读且字段完整", bool(courses) and all(
        {"course_name", "time_slot", "week_day", "start_week", "end_week", "semester"} <= set(x)
        for x in courses), f"{len(courses)} 门")
    check("未知用户 → 404",
          c.get("/agent-bridge/courses/?username=__nobody__", **auth).status_code == 404)

    print("\n═══ 3. 幂等回放 ═══")
    if courses:
        sample = courses[0]
        # ⚠ 必须回放**全部身份字段**：去重键含 week_text，而 week_text / weeks_csv /
        # periods_csv 都是课程身份的一部分。2026-09-18 实测教训：本项原先只回放 8 个字段，
        # 漏了 week_text，于是库里带 week_text 的记录被当成「另一条」而各复制一份（15 → 30）。
        identity = ("course_name", "course_code", "teacher", "classroom", "time_slot",
                    "week_day", "start_week", "end_week", "week_text", "week_parity",
                    "weeks_csv", "periods_csv", "credits")
        payload = {"username": username, "semester": sample["semester"], "courses": [
            {k: x[k] for k in identity if k in x}
            for x in courses if x["semester"] == sample["semester"]]}
        c0, s0 = SyhCourse.objects.count(), SyhSchedule.objects.count()
        res = c.post("/agent-bridge/import/", data=json.dumps(payload),
                     content_type="application/json", **auth).json()
        check("回放不新建任何数据",
              res["created_courses"] == 0 and res["created_schedules"] == 0,
              f"新建课程 {res['created_courses']} / 新建选课 {res['created_schedules']}")
        check("表计数未变",
              (SyhCourse.objects.count(), SyhSchedule.objects.count()) == (c0, s0))

        # ── 回归锁：**故意**用缺 week_text 的旧式载荷回放 ──
        # 这是 2026-09-18 那次「15 条课表被复制成 30 条」的原始触发条件。
        # 光修调用方治标；桥接必须在「调用方没给周次原文」时按「未指定」处理，
        # 复用已有记录并回填，而不是新建一条近重复。
        incomplete = [{k: x[k] for k in ("course_name", "teacher", "classroom", "time_slot",
                                        "week_day", "start_week", "end_week", "credits")}
                      for x in courses if x["semester"] == sample["semester"]]
        c1, s1 = SyhCourse.objects.count(), SyhSchedule.objects.count()
        res2 = c.post("/agent-bridge/import/",
                      data=json.dumps({"username": username, "semester": sample["semester"],
                                       "courses": incomplete}),
                      content_type="application/json", **auth).json()
        check("缺 week_text 的旧式载荷也不再产生近重复（兜底复用）",
              res2["created_courses"] == 0 and res2["created_schedules"] == 0
              and res2.get("week_fallback", 0) > 0,
              f"新建 {res2['created_courses']} / 兜底命中 {res2.get('week_fallback')}")
        check("兜底回放后表计数仍未变",
              (SyhCourse.objects.count(), SyhSchedule.objects.count()) == (c1, s1),
              f"{c1}/{s1} → {SyhCourse.objects.count()}/{SyhSchedule.objects.count()}")

    print("\n═══ 4. 校验拒绝（均不应落库）═══")
    c0, s0 = SyhCourse.objects.count(), SyhSchedule.objects.count()
    bad_cases = [
        ("学期格式非法", {"semester": "2025-2026-9", "courses": [ok_item()]}),
        ("节次非规范", {"semester": "2025-2026-2",
                      "courses": [ok_item() | {"time_slot": "上午"}]}),
        ("星期越界", {"semester": "2025-2026-2", "courses": [ok_item() | {"week_day": 9}]}),
        ("周次倒置", {"semester": "2025-2026-2",
                    "courses": [ok_item() | {"start_week": 9, "end_week": 3}]}),
        ("课程名为空", {"semester": "2025-2026-2", "courses": [ok_item() | {"course_name": " "}]}),
        ("courses 非数组", {"semester": "2025-2026-2", "courses": "nope"}),
    ]
    for label, body in bad_cases:
        payload = {"username": username, **body}
        rr = c.post("/agent-bridge/import/", data=json.dumps(payload),
                    content_type="application/json", **auth)
        j = rr.json()
        rejected = j.get("ok") is False or rr.status_code >= 400
        check(f"拒绝：{label}", rejected,
              (j.get("detail") or (j["errors"][0]["reason"] if j.get("errors") else ""))[:44])
    check("拒绝用例零落库",
          (SyhCourse.objects.count(), SyhSchedule.objects.count()) == (c0, s0))

    print("\n═══ 5. 真实写入与自清理 ═══")
    c0, s0 = SyhCourse.objects.count(), SyhSchedule.objects.count()
    try:
        payload = {"username": username, "semester": "2025-2026-2",
                   "courses": [ok_item(TEST_COURSE)]}
        res = c.post("/agent-bridge/import/", data=json.dumps(payload),
                     content_type="application/json", **auth).json()
        check("写入成功", res.get("ok") is True and res["created_schedules"] == 1,
              f"新建课程 {res['created_courses']} / 新建选课 {res['created_schedules']}")
        check("计数 +1/+1",
              (SyhCourse.objects.count(), SyhSchedule.objects.count()) == (c0 + 1, s0 + 1))

        res2 = c.post("/agent-bridge/import/", data=json.dumps(payload),
                      content_type="application/json", **auth).json()
        check("重复导入转为已存在",
              res2["created_schedules"] == 0 and res2["already_present"] == 1,
              f"已存在 {res2['already_present']}")
    finally:
        n_sched = SyhSchedule.objects.filter(course__course_name=TEST_COURSE).delete()[0]
        n_course = SyhCourse.objects.filter(course_name=TEST_COURSE).delete()[0]
        print(f"     （已清理：选课 {n_sched} 条、课程 {n_course} 条）")

    check("清理后回基线",
          (SyhCourse.objects.count(), SyhSchedule.objects.count()) == (c0, s0),
          f"{SyhCourse.objects.count()}/{SyhSchedule.objects.count()} == {c0}/{s0}")

    print(f"\n═══ 汇总 ═══\n  {len(PASS)}/{len(PASS) + len(FAIL)} 项通过")
    if FAIL:
        print("  失败项：" + "、".join(FAIL))
    return 0 if not FAIL else 1


def ok_item(name: str = "__tmp_valid__") -> dict:
    return {"course_name": name, "teacher": "t", "classroom": "c", "time_slot": TEST_SLOT,
            "week_day": TEST_WEEKDAY, "start_week": 1, "end_week": 16, "credits": 2}


def input_user(c: Client, auth: dict) -> str | None:
    """选一个有课的学生做样本"""
    from django.contrib.auth.models import User

    for u in User.objects.all().order_by("id"):
        r = c.get(f"/agent-bridge/courses/?username={u.username}", **auth)
        if r.status_code == 200 and r.json()["count"] > 0:
            print(f"  样本学生：{u.username}（{r.json()['count']} 门课）")
            return u.username
    print("！！库中没有带课的学生，无法继续自检")
    return None


if __name__ == "__main__":
    raise SystemExit(main())
