# 架构决策记录（ADR）

本目录保存「顺手带」校园外卖楼内代取平台的架构决策记录。

**呈现形式：以版本库中的 Markdown 文档为准；GitHub Issue 只做提案、讨论和追踪，Pull Request 做评审与合并。**

不要把 ADR 只写在 Issue 里。Issue 适合讨论，但 ADR 需要和代码、设计文档一起版本化，便于逐行评审、长期追溯和答辩时引用。如果老师需要在 Issue 中看到 ADR，可在 Issue 正文放“三行摘要 + 文件链接”，正式内容仍保存在本目录。

当前评审 Issue：[#42](https://github.com/GreyBlue0122/Software/issues/42)。

## 文档索引

| 编号 | 决策 | 状态 | 主要证据 |
| --- | --- | --- | --- |
| [ADR-001](ADR-001-wechat-mini-program.md) | 学生端采用微信小程序，管理端采用独立 Web 管理台 | Proposed | SRS §2.4；架构图 |
| [ADR-002](ADR-002-modular-monolith.md) | 后端采用 Rust + Axum 模块化单体 | Proposed | SRS §2.4；架构图 |
| [ADR-003](ADR-003-mysql-and-data-conventions.md) | MySQL 8.0、主键与金额口径、受控反范式 | Proposed | SRS §7；ER 图；接口文档 §12 |
| [ADR-004](ADR-004-payment-escrow-adapter.md) | 支付与托管通过适配器隔离，MVP 使用本地担保账本/沙箱 | Proposed | SRS §2.5、§8；接口文档第 11 章 |
| [ADR-005](ADR-005-short-polling.md) | 待接列表用短轮询 + 下拉刷新实现 3 秒可见 | Proposed | NFR-01 / US-25；架构图 |
| [ADR-006](ADR-006-local-file-storage.md) | 图片附件在 MVP 存储于本机目录 | Proposed | API-28；架构图 |
| [ADR-007](ADR-007-api-contract-first.md) | REST/JSON + OpenAPI 3.0 契约先行 | Proposed | 接口文档；OpenAPI |
| [ADR-008](ADR-008-manual-identity-verification.md) | 身份核验在 MVP 采用管理员人工审核 | Proposed | SRS §2.6、§8.1；API-41 |

## 使用规则

1. 一个决定一个 ADR，文件名为 `ADR-NNN-kebab-title.md`。
2. 状态流转：`Proposed` → `Accepted`（或 `Rejected` / `Superseded`）。只有 PR 评审通过后才改为 `Accepted`，由组长或评审人填写评审记录。
3. 新建 ADR 时创建一个 Issue，标题写 `[ADR-00X] ...`；PR 描述中写 `Closes #xx` 或 `Refs #xx`。
4. `Accepted` 后不直接改写决定。若决定改变，新增一条 ADR，并在旧 ADR 顶部标注 `Superseded by ADR-00X`。
5. 每条 ADR 至少写清：背景、决定、备选与放弃理由、后果、评审记录。课程所说的“三行”是底线，本目录采用“背景 / 决定 / 后果”的短格式。
6. ADR 与 SRS、架构图、ER 图、接口文档冲突时，以评审后的 ADR 为准，并同步修订相关文档。

## ADR 模板

```md
# ADR-NNN 标题

- 状态：Proposed（待评审）
- 记录日期：YYYY-MM-DD
- 关联需求：SRS 章节 / FR / US
- 关联文档：相对链接
- 关联 Issue/PR：#__

## 背景
为什么需要做这个决定；不决定的后果。

## 决定
选了什么；边界和约束。

## 备选方案与放弃理由
- 方案 A：为什么放弃
- 方案 B：为什么放弃

## 后果
正面影响、代价、风险、后续需要补的工作。

## 评审记录
- 评审人：____
- 评审日期：____
- 评审结论：____
- PR / 签字：____
```

## 与课程检查点的关系

- 06 课后：设计文档 PR + ADR。
- 07 课前：详细设计（构件级）+ 迭代计划草稿。
- 07 课后：详细设计规约（评审签字）、部署图、迭代计划确认（Milestone 至少 2 个）+ 测试计划。
