# 拾光 · 课隙（KEXI）· 学生端学业求解智能体

> 把「我要学什么」解成能力缺口、教学序与学时预算，并排进真实课表的空闲时间格 —— 写操作一律先经学生本人审批。

一个**多 Agent + Harness 驾驭层**架构的本地可运行系统：学生说出目标，系统完成意图理解、规划、技能调度、审批门控与结果验证，最终把学习方案落到周次 / 星期 / 节次的真实空闲格里。

![控制台](docs/screenshots/console.jpg)

## 亮点

| 维度 | 说明 |
|---|---|
| 架构 | Harness 驾驭层（意图理解 → 规划 → 模型路由 → 技能调度 → 审批门控 → 结果验证）+ 3 个执行 Agent（学生 / 学情分析 / 平台），AgentBus 协商 |
| 规模 | 40+ HTTP 端点 · 20+ Harness 技能 · 48 节点 / 59 边学科知识图谱 · 647 项 pytest |
| 旗舰链路 | 目标 → 能力缺口（前置闭包）→ 教学序 → 学时预算 → 真实课表空闲格；按**真实可用节数**做可行性判定，三维时间栅格（周次 / 星期 / 节次）约束排程 |
| 确定性 | 时间栅格、教学序、时间参数全项目各只有一份实现；教学序拓扑违例 2 → 0，跨哈希种子输出由 3 种收敛为 1 种 |
| 安全 | 零第三方依赖的认证加密（scrypt + SHA-256-CTR + HMAC-SHA256，encrypt-then-MAC）落盘学习通会话；不存密码、解密结果只进内存 |
| 人类在环 | 写操作由审批门控暂停；学习计时只认服务端时钟；速度估计按实测 → 代理 → 自填三级降级，无数据时返回 `insufficient_data` 而不猜值 |
| 部署 | 前端字体 / CSS / JS 全自托管，**零外网依赖**；除 LLM 调用外离线可跑 |

![工作台](docs/screenshots/workspace.jpg)

## 架构

```
学生（描述目标）
  │
Harness 驾驭层（意图理解 → 自主规划 → 模型路由 → 技能调度 → 审批门控 → 结果验证）
  │
三 Agent 执行层（学生 Agent / 学情分析 Agent / 平台 Agent）
  │
数据与模型层（知识图谱 · 学习方案求解器 · 推荐引擎 · 保留率模型 · DeepSeek）
  │
外部平台（超星学习通 = 作业与任务 ｜ 拾光课表 = 时间与地点）
```

## 快速开始

```bash
python -m venv .venv
.venv\Scripts\activate          # macOS / Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env            # 填入 DEEPSEEK_API_KEY 等
python server.py                  # http://127.0.0.1:8000
```

运行测试：

```bash
pytest -q
```

> 课表（Django）以**进程内嵌**方式挂载在 `/timetable`；未安装 Django 时会惰性降级并在挂载点返回说明页，不影响主服务启动。首次使用课表需准备其数据库（见 `timetable_system/`）。

## 目录

```
server.py              统一启动入口（HOST / PORT 走环境变量）
src/
  agents/              学生 / 学情分析 / 平台 Agent 与 AgentBus
  harness/             驾驭层：规划、路由、技能、审批、验证
  api/                 FastAPI 路由与会话门控
  auth/  security/     账号、会话、认证加密
  connectors/          超星学习通连接器（结构漂移适配层）
  knowledge_graph/     知识图谱与先修关系
  scheduling/          时间栅格、教学序、保留率
  personalization/     推荐、掌握度回写、学习方法
  llm/  rag/           模型调用与检索
frontend/              零构建静态多页（home / console / workspace / login）
tests/                 pytest 测试套件
timetable_system/      可选的课表子系统（Django，嵌入 /timetable）
data/                  知识图谱、学习方法等 YAML 配置
```

## 设计取舍

- **单一事实来源**：时间参数、时间栅格、教学序各只有一份实现，避免多处重算漂移。
- **可解释先于炫技**：每条推荐、每段教学序都给出依据；证据不足时明确返回 `insufficient_data`。
- **诚实边界**：学习计时的时长只由服务端时钟测量，接口不提供「我学了多久」字段；未达门槛不写记录。
- **离线优先**：字体、样式、动效资源全部本地化，断网也能完整演示。

## License

[MIT](LICENSE) © 2026 沈屹涵
