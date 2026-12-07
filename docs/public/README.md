# 公共文档

[返回首页](../../README.md) · [路线图](../../ROADMAP.md) · [变更记录](../../CHANGELOG.md)

这组文档面向第一次接触 Tridea 的使用者、代码审阅者和潜在贡献者。建议按下面的顺序阅读：

> **项目仍在开发中，功能尚未完善，正在持续优化，后续可能重构。** 当前内容用于审核与演示，不保证运行时没有报错、功能不可用或兼容性问题。请在隔离环境中用合成数据评估；详见[验证与限制](verification.md)。

1. [快速开始](getting-started.md)：在隔离、本地、空白数据环境启动实例。
2. [评估导览](evaluation.md)：从真实代码入口和合成数据流程开始审阅。
3. [配置说明](configuration.md)：了解路径、令牌、模型服务和后台开关。
4. [架构与能力边界](architecture.md)：理解页面、API、SQLite、作业和文件执行器的关系。
5. [开发指南](development.md)：安装依赖、运行检查、隔离测试和构建前端。
6. [验证与限制](verification.md)：查看当前候选做过什么、没有证明什么。

## 按问题查找

| 你想知道 | 从这里开始 |
| --- | --- |
| 能不能先本地试用 | [快速开始](getting-started.md) |
| 默认会不会访问真实数据 | [安全策略](../../SECURITY.md) 与 [配置说明](configuration.md) |
| 页面是不是接了真实 API | [评估导览](evaluation.md) 与 [架构](architecture.md) |
| 如何接入 CLI 或外部 agent | [CLI 使用入口](../../README.md#cli-与开发)、[CLI 源码](../../backend/tridea.py)与[架构](architecture.md) |
| 如何运行测试和构建 | [开发指南](development.md) |
| 当前是否适合生产使用 | [验证与限制](verification.md) 与 [路线图](../../ROADMAP.md) |
| 如何报告安全问题 | [安全策略](../../SECURITY.md#报告安全问题) |

截图和示例只使用合成项目名、任务、操作者和动态。它们用于帮助理解界面与信息组织，不代表已连接任何真实项目或数据库。
