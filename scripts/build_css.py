# -*- coding: utf-8 -*-
"""把 SCSS 编成 CSS（前端四页 + 课表子系统）。

为什么值得上这一层：SCSS 里做了两件纯 CSS 做不到的事 ——
  1. 色阶从 **3 个基准色**派生（改一个值，全站 20 处跟随）
  2. **构建期对比度断言**（`_checks.scss`），不达标时 sass 直接 @error，
     产物不会生成 —— 不存在"改了色但没验"的状态

2026-11-04 第九版：原来是「前端手写 CSS + 课表手写 CSS」两套，
同一个颜色在两边各写一遍（课表 #F4F2ED / 前端 #F2EFE9，差 2 个色阶）。
现在两侧共用 `frontend/scss/_palette.scss`，靠 `--load-path` 打通目录。

⚠️ 产物全是 generated，不要手改：
  frontend/css/lumiclay.css · frontend/css/console.css
  timetable_system/static/css/base.css · timetable_system/static/css/timetable.css

用法::

    .venv/Scripts/python.exe scripts/build_css.py           # 编译一次
    .venv/Scripts/python.exe scripts/build_css.py --watch    # 监听（只监听前端两个入口）
    .venv/Scripts/python.exe scripts/build_css.py --check    # 只校验产物是否最新
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHARED = ROOT / "frontend" / "scss"  # 共享层（palette / texture / contrast / checks）

# (入口 scss, 产物 css) —— 均为相对 ROOT 的路径
TARGETS = [
    ("frontend/scss/lumiclay.scss", "frontend/css/lumiclay.css"),
    ("frontend/scss/console.scss", "frontend/css/console.css"),
    ("timetable_system/scss/base.scss", "timetable_system/static/css/base.css"),
    ("timetable_system/scss/timetable.scss", "timetable_system/static/css/timetable.css"),
]

STAMP = ROOT / "frontend" / "css" / ".build-stamp.json"


def _npx() -> list[str]:
    """Windows 上 npx 是 .cmd，必须走 shell 才能找到。"""
    return ["npx", "--no-install", "sass"]


def _digest() -> str:
    """源码指纹：覆盖两个 scss 目录，任何一处改动都会让 --check 判红。"""
    h = hashlib.sha256()
    for d in (SHARED, ROOT / "timetable_system" / "scss"):
        if not d.exists():
            continue
        for f in sorted(d.glob("*.scss")):
            h.update(str(f.relative_to(ROOT)).encode())
            h.update(f.read_bytes())
    return h.hexdigest()[:16]


def _base_cmd(src: Path, out: Path) -> list[str]:
    return _npx() + [
        str(src),
        str(out),
        "--style=expanded",
        "--no-source-map",
        "--no-charset",
        "--no-error-css",
        f"--load-path={SHARED}",
        f"--load-path={ROOT / 'timetable_system' / 'scss'}",
        "--quiet",
    ]


def build() -> int:
    """先编译到临时文件，**成功后才原子替换**产物。

    ⚠️ 为什么不能直接 --output 到目标文件：dart-sass 编译失败时会往输出路径
    写一个「错误样式表」（--error-css 默认开启），把上一次的好产物覆盖掉。
    2026-11-04 实测：注入一个不达标的颜色后，lumiclay.css 从 13KB 被截成 1.2KB，
    而站点还在用它 —— 编译失败本身成了线上事故。
    所以：`--no-error-css` + 临时文件 + os.replace（原子）。
    """
    for src_rel, dst_rel in TARGETS:
        src = ROOT / src_rel
        out = ROOT / dst_rel
        if not src.exists():
            print(f"✗ 入口不存在：{src_rel}")
            return 1
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".css.tmp")
        p = subprocess.run(_base_cmd(src, tmp), cwd=str(ROOT),
                           capture_output=True, text=True, shell=True)
        if p.returncode != 0:
            tmp.unlink(missing_ok=True)
            print(f"✗ {src_rel} 编译失败（产物保持上一次成功的版本未被改动）\n"
                  f"{p.stdout.strip()}\n{p.stderr.strip()}")
            return 1
        if not tmp.exists() or tmp.stat().st_size < 1024:
            tmp.unlink(missing_ok=True)
            print(f"✗ {src_rel} 产物异常（过小），已放弃替换")
            return 1
        os.replace(tmp, out)  # 原子替换，不存在"半截文件"的窗口
        print(f"✓ {dst_rel}  {out.stat().st_size / 1024:.1f} KB")
    STAMP.write_text(json.dumps({"src": _digest()}), encoding="utf-8")
    return 0


def check() -> int:
    """给门禁用：产物是否与源码同步。CI 里跑这个能拦住「改了 scss 忘了编译」。"""
    if not STAMP.exists():
        print("✗ 没有构建戳，先跑一次 build_css.py")
        return 1
    want = json.loads(STAMP.read_text(encoding="utf-8"))["src"]
    got = _digest()
    if want != got:
        print(f"✗ scss 已改但未重新编译（源 {got} ≠ 产物 {want}）")
        return 1
    for _, dst_rel in TARGETS:
        if not (ROOT / dst_rel).exists():
            print(f"✗ 产物缺失：{dst_rel}")
            return 1
    print(f"✓ 产物与源码同步（{got}，{len(TARGETS)} 个入口）")
    return 0


def watch() -> int:
    """只监听前端两个入口。课表侧改动少，手工跑一次即可。"""
    args = _npx() + ["--watch", "--style=expanded", "--no-source-map",
                     "--no-charset", "--no-error-css", f"--load-path={SHARED}"]
    for src_rel, dst_rel in TARGETS[:2]:
        args.append(f"{ROOT / src_rel}:{ROOT / dst_rel}")
    print("监听中（Ctrl+C 结束）：", " ".join(args[3:]))
    return subprocess.run(args, cwd=str(ROOT), shell=True).returncode


def main() -> int:
    if not shutil.which("npx"):
        print("✗ 找不到 npx。先 `npm install --no-save sass`（只需一次）。")
        return 1
    if "--check" in sys.argv:
        return check()
    if "--watch" in sys.argv:
        return watch()
    return build()


if __name__ == "__main__":
    raise SystemExit(main())
