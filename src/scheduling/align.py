"""课程对齐：把学习通抓到的课程与拾光课表里的课程对应起来。

为什么要做这件事
----------------
学生的学习通账号里有**全部历史课程**（实测 28 门，横跨大一到大三）。若不做筛选，
这些课会整体涌入下游（学习方案、时间排程），噪声极大。

为什么基准只能是课表
--------------------
实测确认**学习通侧不存在可用的学期信息**，因此任何"按学期自动筛选"都不可靠：

* 课程列表 DOM 的属性只有 ``courseid / clazzid / personid / id``，无学期；
* 页面无任何筛选控件（tab / 下拉均为 0 个）；
* 数据接口 ``visit/courselistdata`` 里虽有「开课时间」，但
  **覆盖仅 3/28**，且那是**课程在平台上的首次开课时间**，不是学生的选课学期
  （``高等数学A1 25-26（1）`` 与 ``高等数学A1 24-25（1）`` 都写着 ``2020-09-14~2021-01-10``）；
* 课程名里带学期标记的只有 2/28。

而课表里的课程是**学生自己确认过的**，且 ``semester`` 字段取值规范（``YYYY-YYYY-N``）。
所以对齐基准 = 课表，学习通课程名里的学期后缀只作**二次确认**用。

分类口径（三段 + 一类提示）
--------------------------
按**学习通课程**逐条判定，落到三段之一：

* ``confirmed`` 已确认：归一化名称完全一致，且（无同名歧义 **或** 学期二次确认唯一命中）
* ``fuzzy``     模糊：名称相似但非完全一致，或同名多条且学期无法区分 —— 交学生确认
* ``unrelated`` 不在课表中：与课表所有课程的相似度都低于阈值

另有一类不参与勾选、只作提示：``timetable_only`` —— 课表里有但学习通里找不到对应的课程
（真实存在，如课表里的「恋爱观」在学习通 28 门中无匹配）。它无法被导入，故不放进勾选列表。

设计取舍
--------
1. **歧义不猜**。同名多条时若学期也区分不了，标为模糊并附候选清单，而不是取第一条。
2. **不静默丢弃**。任何一条学习通课程都会出现在三段之一里，没有"被过滤掉"的黑洞。
3. **每条给依据**。理由文本写明是"名称完全一致"还是"学期二次确认"，可人工复核。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Iterable, Optional

from src.scheduling.slots import normalize_semester

# ═══════════════════════════════════════
# 阈值
# ═══════════════════════════════════════

#: 达到此分视为「已确认」（归一化后完全一致 = 1.0）
CONFIRM_SCORE = 0.95

#: 低于此分视为「与课表无关」；介于两者之间为「模糊」
#:
#: 取 0.4 是权衡后的结果（实测分数分布）：「机器学习数学基础」vs「机器学习」= 0.85、
#: 「网络数据库系统与开发」vs「数据库原理」≈ 0.43、「统计分析基础」vs「统计与概率」≈ 0.36、
#: 「算法设计与分析」vs「数据分析程序设计」≈ 0.27。
#: 定得过高（如 0.55）会把 0.43 这类**真有可能对应**的课直接判成"不在课表"，
#: 而三段的选择权在学生手里，宁可让它进「模糊」段引起注意，也不要被静默归到末尾。
FUZZY_FLOOR = 0.4

#: 名称完全一致时的得分
SCORE_EXACT = 1.0

#: 一方是另一方子串时的得分
SCORE_SUBSTRING = 0.85

BUCKET_CONFIRMED = "confirmed"
BUCKET_FUZZY = "fuzzy"
BUCKET_UNRELATED = "unrelated"

# ═══════════════════════════════════════
# 学期后缀（实测到的三种写法）
# ═══════════════════════════════════════

_CN_DIGIT = {"一": "1", "二": "2", "三": "3", "1": "1", "2": "2", "3": "3"}

_L, _R = r"[（(【\[]", r"[）)】\]]"

#: 后缀模式 → (分组含义)
_SUFFIX_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # ① 「（2025-2026学年第二学期）」
    (re.compile(
        rf"{_L}\s*(\d{{4}})\s*[-–—]\s*(\d{{4}})\s*学年\s*第?\s*([一二三123])\s*学期\s*{_R}"
    ), "cn"),
    # ② 「【2024-2025-2】」
    (re.compile(
        rf"{_L}\s*(\d{{4}})\s*[-–—]\s*(\d{{4}})\s*[-–—]\s*([123])\s*{_R}"
    ), "num"),
    # ③ 「 25-26（1）」——两位年份 + 括号学期号，且不带外层括号
    (re.compile(r"\s*(\d{2})\s*[-–—]\s*(\d{2})\s*[（(]\s*([123])\s*[）)]"), "short"),
]


def extract_semester_hint(raw: str) -> Optional[str]:
    """从课程名里解析出学期（``YYYY-YYYY-N``）；解析不到返回 None。

    这是「二次确认」的依据，**不是**筛选依据 —— 它只在名称重复时用来区分。
    """
    if not raw:
        return None
    text = str(raw)
    for pattern, kind in _SUFFIX_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        a, b, term = m.group(1), m.group(2), m.group(3)
        if kind == "cn":
            term = _CN_DIGIT.get(term, "")
            candidate = f"{a}-{b}-{term}"
        elif kind == "num":
            candidate = f"{a}-{b}-{term}"
        else:  # short：两位年份
            candidate = f"20{a}-20{b}-{term}"
        sem = normalize_semester(candidate)
        if sem:
            return sem
    return None


def strip_semester_suffix(raw: str) -> str:
    """去掉课程名里的学期后缀，保留其余文本"""
    text = str(raw or "")
    for pattern, _kind in _SUFFIX_PATTERNS:
        text = pattern.sub(" ", text)
    return text


def normalize_course_name(raw: str) -> str:
    """课程名归一化，用于匹配比较（不用于展示）。

    做四件事：去学期后缀 → 全角转半角 → 去空白与常见分隔符 → 统一小写。

    ⚠️ 只剥离**明确的学期模式**，不做通用的数字清洗 ——
    ``2025习近平新时代中国特色社会主义思想概论`` 里的 ``2025`` 是课程名的一部分，
    盲目去数字会把不同课程压成同一个名字。
    """
    text = strip_semester_suffix(raw)
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[\s\u3000]+", "", text)
    text = re.sub(r"[·・\-—–_/、,，。.()（）\[\]【】《》\"'“”‘’]", "", text)
    return text.lower()


# ═══════════════════════════════════════
# 相似度
# ═══════════════════════════════════════

def name_similarity(a: str, b: str) -> float:
    """两个**已归一化**课程名的相似度，取值 0..1。

    完全一致 1.0；一方含另一方 0.85；其余取 difflib 比值。
    刻意保持简单可解释 —— 打分依据要能直接写给学生看。
    """
    if not a or not b:
        return 0.0
    if a == b:
        return SCORE_EXACT
    if a in b or b in a:
        return SCORE_SUBSTRING
    return round(SequenceMatcher(None, a, b).ratio(), 4)


# ═══════════════════════════════════════
# 结果模型
# ═══════════════════════════════════════

@dataclass
class MatchCandidate:
    """一个候选课表课程及其得分"""

    name: str
    teacher: str
    semester: str
    score: float
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "teacher": self.teacher,
            "semester": self.semester,
            "score": self.score,
            "reason": self.reason,
        }


@dataclass
class AlignedCourse:
    """一条学习通课程的归类结果"""

    chaoxing_name: str
    bucket: str
    teacher: str = ""
    course_id: str = ""
    clazz_id: str = ""
    #: 从课程名后缀解析出的学期（二次确认用；解析不到为 None）
    semester_hint: Optional[str] = None
    score: float = 0.0
    matched_name: str = ""
    matched_semester: str = ""
    #: 人类可读的判定依据，直接展示给学生
    reason: str = ""
    candidates: list[MatchCandidate] = field(default_factory=list)

    @property
    def is_usable(self) -> bool:
        """是否与课表对得上（confirmed / fuzzy 都属于"课表内有对应"）"""
        return self.bucket in (BUCKET_CONFIRMED, BUCKET_FUZZY)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.chaoxing_name,
            "teacher": self.teacher,
            "course_id": self.course_id,
            "clazz_id": self.clazz_id,
            "bucket": self.bucket,
            "semester_hint": self.semester_hint,
            "score": self.score,
            "matched_name": self.matched_name,
            "matched_semester": self.matched_semester,
            "reason": self.reason,
            "candidates": [c.to_dict() for c in self.candidates],
        }


@dataclass
class AlignmentResult:
    """对齐结果：三段分类 + 一类提示"""

    semester: str = ""
    confirmed: list[AlignedCourse] = field(default_factory=list)
    fuzzy: list[AlignedCourse] = field(default_factory=list)
    unrelated: list[AlignedCourse] = field(default_factory=list)
    #: 课表有、学习通无 —— 不参与勾选，只作提示
    timetable_only: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total_chaoxing(self) -> int:
        return len(self.confirmed) + len(self.fuzzy) + len(self.unrelated)

    def counts(self) -> dict[str, int]:
        return {
            "chaoxing_total": self.total_chaoxing,
            "confirmed": len(self.confirmed),
            "fuzzy": len(self.fuzzy),
            "unrelated": len(self.unrelated),
            "timetable_only": len(self.timetable_only),
        }

    def summary(self) -> str:
        c = self.counts()
        parts = [
            f"基准学期 {self.semester or '未指定'}",
            f"学习通 {c['chaoxing_total']} 门",
            f"已确认 {c['confirmed']}",
            f"模糊 {c['fuzzy']}",
            f"不在课表 {c['unrelated']}",
        ]
        if self.timetable_only:
            parts.append(f"课表独有 {c['timetable_only']}（未匹配到学习通）")
        return " | ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "semester": self.semester,
            "counts": self.counts(),
            "summary": self.summary(),
            "confirmed": [c.to_dict() for c in self.confirmed],
            "fuzzy": [c.to_dict() for c in self.fuzzy],
            "unrelated": [c.to_dict() for c in self.unrelated],
            "timetable_only": self.timetable_only,
        }


# ═══════════════════════════════════════
# 对齐主流程
# ═══════════════════════════════════════

def _teacher_score_bonus(a: str, b: str) -> float:
    """教师名一致的小幅加分（仅用于排序，不足以把模糊项推成已确认）"""
    a, b = (a or "").strip(), (b or "").strip()
    if a and b and a == b:
        return 0.05
    return 0.0


def _match_one(
    item: dict[str, Any],
    timetable: list[dict[str, Any]],
    taken: frozenset[str] = frozenset(),
) -> AlignedCourse:
    """把一条学习通课程归入三段之一。

    Args:
        taken: 已被**精确匹配**占用的课表课程名（归一化）。相似度轮次会跳过它们 ——
            否则一条历史课程会因为"名字里恰好有同一个词"而被当成候选，
            把不属于课表的课混进「模糊」段。
    """
    raw_name = str(item.get("name") or "").strip()
    teacher = str(item.get("teacher") or "").strip()
    norm = normalize_course_name(raw_name)
    hint = extract_semester_hint(raw_name)

    result = AlignedCourse(
        chaoxing_name=raw_name,
        bucket=BUCKET_UNRELATED,
        teacher=teacher,
        course_id=str(item.get("id") or item.get("course_id") or ""),
        clazz_id=str(item.get("clazz_id") or ""),
        semester_hint=hint,
    )

    if not norm:
        result.reason = "课程名为空，无法参与匹配"
        return result

    # ── 第一轮：归一化名称完全一致的课表课程 ──
    exact = [
        t for t in timetable
        if normalize_course_name(str(t.get("course_name") or "")) == norm
    ]

    if exact:
        picked, note, why = _disambiguate(exact, hint, teacher)
        if picked is None:
            result.bucket = BUCKET_FUZZY
            result.score = SCORE_EXACT
            result.reason = why or "课表中有多个同名课程且无法区分，需人工确认"
            cands: list[MatchCandidate] = []
            for t in exact:
                sem = normalize_semester(str(t.get("semester") or "")) or str(t.get("semester") or "")
                if any(c.semester == sem for c in cands):
                    continue
                cands.append(MatchCandidate(
                    name=str(t.get("course_name") or ""),
                    teacher=str(t.get("teacher") or ""),
                    semester=sem,
                    score=SCORE_EXACT,
                    reason="名称完全一致，学期不同",
                ))
            result.candidates = cands
            return result

        result.bucket = BUCKET_CONFIRMED
        result.score = SCORE_EXACT
        result.matched_name = str(picked.get("course_name") or "")
        result.matched_semester = str(picked.get("semester") or "")
        result.reason = "名称完全一致" + (f"，{note}" if note else "")
        return result

    # ── 第二轮：相似度最高的课表课程（跳过已被精确匹配占用的） ──
    scored: list[MatchCandidate] = []
    blocked: list[MatchCandidate] = []
    for t in timetable:
        t_name = str(t.get("course_name") or "")
        t_norm = normalize_course_name(t_name)
        if not t_norm:
            continue
        score = name_similarity(norm, t_norm)
        if score <= 0:
            continue
        bonus = _teacher_score_bonus(teacher, str(t.get("teacher") or ""))
        reason = "名称包含" if score == SCORE_SUBSTRING else f"名称相似度 {score:.2f}"
        if bonus:
            reason += "，教师一致"
        cand = MatchCandidate(
            name=t_name,
            teacher=str(t.get("teacher") or ""),
            semester=str(t.get("semester") or ""),
            score=round(min(1.0, score + bonus), 4),
            reason=reason,
        )
        (blocked if t_norm in taken else scored).append(cand)

    scored.sort(key=lambda c: -c.score)
    result.candidates = scored[:3]

    best = scored[0] if scored else None
    if best is not None and best.score >= FUZZY_FLOOR:
        result.bucket = BUCKET_FUZZY
        result.score = best.score
        result.matched_name = best.name
        result.matched_semester = best.semester
        result.reason = best.reason
    else:
        result.bucket = BUCKET_UNRELATED
        result.score = best.score if best else 0.0
        if best is not None:
            result.reason = (
                f"与课表最相近的是「{best.name}」（{best.score:.2f}），低于阈值 {FUZZY_FLOOR}"
            )
        elif blocked:
            # 有相似度、但那些课表课程已被精确匹配占用 —— 这说明本条并非本学期课程，
            # 属于「不在课表」，而不是「课表里没有可比的课」。
            top = max(blocked, key=lambda c: c.score)
            result.score = top.score
            result.candidates = sorted(blocked, key=lambda c: -c.score)[:3]
            result.reason = (
                f"与课表最相似的「{top.name}」（{top.score:.2f}）"
                "已被同名课程确认为本学期课程，故判定不在课表中"
            )
        elif timetable:
            # 有课表、但没有任何一门与它共享字符 —— 理由要说准，不能含糊说"没有可比较的课程"
            result.reason = f"与课表中 {len(timetable)} 门课程均无字符重叠，判定为不在课表中"
        else:
            result.reason = "课表为空，无法比对"

    return result


def _disambiguate(
    exact: list[dict[str, Any]],
    hint: Optional[str],
    teacher: str,
) -> tuple[Optional[dict[str, Any]], str, str]:
    """同名多条时的二次确认。

    **先按学期分组**，这一步很关键（2026-09-18 真实课表暴露）：
    同一门课在一周内有多个上课时段时，课表里就是**多条同名记录**
    （实测「机器学习数学基础」周四 1-2 节 + 周五 1-2 节）。这些记录同属一个学期，
    是**同一门课**，不该被当成"同名歧义"。真正的歧义是**跨学期的同名课**
    （实测「高等数学A1」存在 24-25 与 25-26 两次开课）。

    Returns:
        ``(命中的课表课程 或 None, 命中依据, 未命中原因)``。
        第三个值保证"判不了"时给出的解释是准确的（而不是笼统的"无法区分"）。
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for t in exact:
        sem = normalize_semester(str(t.get("semester") or "")) or ""
        groups.setdefault(sem, []).append(t)
    sem_list = "、".join(g or "学期缺失" for g in groups)

    # ── 情形一：全部落在同一学期 → 同一门课的多个时段，不是歧义 ──
    if len(groups) == 1:
        sem, rows = next(iter(groups.items()))
        if hint and sem and hint != sem:
            return None, "", (
                f"名称一致，但课程名里的学期后缀（{hint}）与课表学期（{sem}）不吻合，"
                "需人工确认"
            )
        if hint and sem:
            reason = "学期二次确认一致"
        elif len(rows) == 1:
            reason = "课表中唯一同名课程"
        elif sem:
            reason = f"同一学期（{sem}）内 {len(rows)} 个上课时段，按同一门课处理"
        else:
            reason = f"课表中 {len(rows)} 条同名记录且学期字段缺失，按同一门课处理"
        return rows[0], reason, ""

    # ── 情形二：跨学期同名 → 用学期后缀锁定 ──
    if hint:
        rows = groups.get(hint)
        if rows:
            return rows[0], f"同名跨 {len(groups)} 个学期，按学期后缀 {hint} 二次确认锁定", ""

    # 学期仍定不了，再看教师名
    if teacher:
        by_teacher = [t for t in exact if str(t.get("teacher") or "").strip() == teacher]
        if len(by_teacher) == 1:
            return by_teacher[0], "同名跨学期，按授课教师二次确认锁定", ""

    tail = "且课程名无学期后缀" if not hint else f"且学期后缀（{hint}）不在其中"
    return None, "", (
        f"课表中有跨 {len(groups)} 个学期的同名课程（{sem_list}），{tail}，需人工确认"
    )


def align(
    chaoxing_courses: Iterable[dict[str, Any]],
    timetable_courses: Iterable[dict[str, Any]],
    semester: str = "",
) -> AlignmentResult:
    """把学习通课程与课表课程对齐，返回三段分类 + 一类提示。

    Args:
        chaoxing_courses: 学习通课程（``name`` / ``teacher`` / ``id`` / ``clazz_id``）
        timetable_courses: 课表课程（``course_name`` / ``teacher`` / ``semester``）
        semester: 基准学期；非空时只用于**标注**（不用于筛选 —— 学习通课程多数没有学期信息，
            靠学期筛选会静默丢掉大部分课程）
    """
    timetable = [t for t in timetable_courses if str(t.get("course_name") or "").strip()]
    result = AlignmentResult(semester=semester)
    items = [dict(i) for i in chaoxing_courses]

    # 第一轮：先确定「精确匹配」的占用关系。
    # 依据（2026-09-18 用真实数据发现）：学习通 28 门里既有「机器学习数学基础」，
    # 又有历史课程「数据可视化设计——机器学习」；若不带占用约束，后者会因为
    # 共享"机器学习"四个字而与前者产生 0.42 的虚假相似度，被误判成"模糊/可能在课表里"。
    # 实际上它不在本学期课表中，应归入「不在课表」。
    prelim = [_match_one(item, timetable) for item in items]
    taken = frozenset(
        normalize_course_name(a.matched_name)
        for a in prelim
        if a.bucket == BUCKET_CONFIRMED and a.matched_name
    )

    # 第二轮：未确认的条目带上占用约束重算
    matched_names: set[str] = set()
    for item, pre in zip(items, prelim):
        aligned = pre if pre.bucket == BUCKET_CONFIRMED else _match_one(item, timetable, taken)
        if aligned.matched_name:
            matched_names.add(normalize_course_name(aligned.matched_name))
        if aligned.bucket == BUCKET_CONFIRMED:
            result.confirmed.append(aligned)
        elif aligned.bucket == BUCKET_FUZZY:
            result.fuzzy.append(aligned)
        else:
            result.unrelated.append(aligned)

    # 课表有、学习通无 —— 只作提示（学习通里没有对应记录，无法导入）
    # 按课程名去重：一门课在一周内有多个上课时段时，课表里是多条记录，
    # 但提示条应只出现一次（否则「计算机网络」会重复三遍）。
    seen_only: dict[str, dict[str, Any]] = {}
    for t in timetable:
        norm = normalize_course_name(str(t.get("course_name") or ""))
        if not norm or norm in matched_names:
            continue
        if norm in seen_only:
            seen_only[norm]["slots"] += 1
            continue
        seen_only[norm] = {
            "name": str(t.get("course_name") or ""),
            "teacher": str(t.get("teacher") or ""),
            "semester": str(t.get("semester") or ""),
            "slots": 1,
            "reason": "课表中有此课程，但学习通里没有名称可对应的记录",
        }
    result.timetable_only = list(seen_only.values())

    return result
