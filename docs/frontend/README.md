# 前端 WebUI

[Wiki 首页](../README.md) · [系统架构](../architecture.md) · [后端专题](../backend/README.md)

[统一工作台](../architecture.md#本机与云端怎样协作)为每个已登录来源维护独立的请求客户端、会话状态和工作区。网页通过 Harness 登录、提交操作和订阅会话变化。刷新后，聊天页从服务端快照重建历史、队列和当前回复，当前标签页另存输入草稿和待确认的提交。[页面路由](../../frontend/src/main.tsx) · [聊天页](../../frontend/src/chat/ChatPage.tsx) · [标签页状态](../../frontend/src/chat/tab-state.ts)

| 页面 | 可以做什么 |
| --- | --- |
| [Windows 桌面窗口](../operations/desktop.md) | 启动工作台、隐藏到托盘、连接 IDE 后端、查看日志和退出。 |
| [聊天](chat.md) | 登录、[切换模型](chat.md#发送与切换模型)、[调整推理等级](chat.md#选择思考强度)、发送或撤销提问、中止回复、查看上下文用量。 |
| [设置](chat.md#个人资料) | 查看用户名、[更换头像](chat.md#更换头像)、[选择要显示的模型](chat.md#设置模型显示)或[选择新建时的默认位置](chat.md#选择执行环境)，再返回原来的聊天。 |
| [工作区与文件面板](projects.md) | [预览、下载和整理文件](projects.md#在文件面板整理素材)，浏览[普通聊天的独立目录](projects.md#普通聊天的文件)，[创建和筛选项目](projects.md#创建与筛选项目)。 |
| [上传与附件](uploads.md) | 随消息发送素材，在聊天里预览或下载，或在项目中共享。 |
| [后台任务面板](tasks.md) | 区分正在执行和排队的任务，查看日志、取消任务或从列表移除已结束的条目。 |
| [对话轨迹面板](trajectory.md) | 从一条回答回查模型请求、工具结果、重试及压缩记录。 |

各专题附有对应的浏览器用例。前端构建、Playwright 和测试库配置见[开发验证](../operations/deployment.md#开发验证)。
