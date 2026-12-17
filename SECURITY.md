# 安全说明

## 用户与算力边界

`deploy` 支持多用户登录。超级管理员管理用户、共享 Google 算力账号池和模型与工作流目录，可设置每位用户的账号访问范围、预算、时长和并发实例上限。项目、素材、任务、作品和实例工作台按用户隔离。共享账号的 Google 授权、Drive 存储和实际账单仍由账号持有人控制。

请在受控环境中部署，启用 HTTPS，限制反向代理的信任范围。每位成员使用独立账户。不要共享管理员密码或服务令牌。

## 凭据与解绑

- 不要公开 `.env`、Google OAuth 客户端 JSON、令牌、数据库或完整回调链接。请安全备份数据库和 `ENCRYPTION_KEY`。怀疑泄露时撤销相关授权并轮换受影响的密钥。
- 任务历史与实例工作台会脱敏诊断文本中的 HTTP(S) 和 WS(S) URL。分享截图、代理日志或错误报告前仍需检查敏感信息。
- 账号目录解绑返回的 `disconnected` 表示本地结果。只有 `remote_confirmed=true` 才能确认 Google 撤销成功。单项授权解绑返回 `had_credential`、`remote_confirmed` 和 `disconnect_status`。

| 账号解绑的 `status` / 单项授权的 `disconnect_status` | 含义 |
| --- | --- |
| `confirmed` | Google 已确认撤销 |
| `remote_unconfirmed` | 未能确认 Google 已撤销授权 |
| `local_only_shared_client` | 为保护共享 OAuth 客户端的其他凭据，跳过远端撤销 |
| `no_credential` | 没有可供撤销的本地凭据，无法据此判断远端状态 |

远端未确认时，必要时到 Google 账号安全页手动撤销。先核对同一客户端的其他连接，避免影响仍在使用的授权。

## 真实算力与离线测试

常规 `scripts/init_env.py` 默认设置 `GPU_REAL_ENABLED=0`。**[2G20G 部署脚本](deploy/README.md) 首次生成配置时会开启真实 GPU 和 Drive 存储**。使用前核对费率和预算，真实冒烟与空闲保留都可能消耗 CU。

`scripts/verify_offline.py` 清理业务环境变量、关闭真实 GPU 并使用本地存储。`ENVIRONMENT=offline-test` 下应用跳过读取本地 `.env`。后端 pytest 使用临时数据目录，拦截真实 HTTP 请求和非回环套接字连接。离线测试无法证明生产凭据有效或远端资源已释放。
