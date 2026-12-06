# 配置 DeepFin 连接

默认连接生产服务 `https://deepfin.vip`，无需配置。单次调用需要连接其他 DeepFin 实例时，可显式传 `--base-url`。

生产问答当前需要具备 `qa:ask` 权限的 API Key。把 Key 配置在宿主的私密环境变量 `DEEPFIN_KNOWLEDGE_API_KEY` 中。未提供 Key 时，客户端会显示申请提示，后台提供的申请入口见 `error.apply_url`。如果连接开启免 Key 试用的其他实例，试用额度按来源 IP 计算，追问上下文由脚本保存在本机。安装包与聊天都不应保存密钥。

本客户端接受 HTTPS 地址和用于本机测试的环回 HTTP 地址，不跟随重定向。会话和引用由实际连接的 DeepFin 实例管理。

```bash
python3 scripts/ask.py --check-config
```

此命令只显示实际使用的地址，并报告是否配置了 Key。执行一次真实问答才能验证连接、鉴权策略和资料检索。

普通问答和 NDJSON 流均使用同一问答服务。流式请求最长等待约 9 分钟，比宿主 10 分钟的 Bash 超时更早结束，因此总能输出客户端的失败信息；流断开、超时或服务中断时仅使用该信息。没有最终 `result` 就没有可展示的问答结果。
