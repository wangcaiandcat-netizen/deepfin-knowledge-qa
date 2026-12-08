# 配置 DeepFin 连接

默认服务地址为 `https://deepfin.vip`。单次调用其他 DeepFin 实例时，可传 `--base-url`。切换服务地址后从该实例的新会话开始。

是否需要 API Key 由目标 DeepFin 实例的实时访问策略决定。实例开放免 Key 时可直接调用。若服务端返回 `401 / AUTH_REQUIRED`，联系实例管理员获取有 `qa:ask` 权限的 Key，再写入宿主私密环境变量 `DEEPFIN_KNOWLEDGE_API_KEY`。配置了 Key 时脚本会发送它，服务端会校验其有效性。只有服务端明确提供同源的 `error.apply_url` 时，脚本才展示申请入口。安装包和聊天中不要保存密钥。

本客户端接受 HTTPS 地址和用于本机测试的环回 HTTP 地址，不跟随重定向。会话和引用由实际连接的 DeepFin 实例管理。

```bash
python3 scripts/ask.py --check-config
```

此命令只读取本地配置。`api_key_configured: false` 表示宿主未设置 Key。执行真实问答才能验证连接和实际鉴权策略。

普通问答和 NDJSON 流均使用同一问答服务。流式请求的客户端总等待预算为 9 分钟，单次网络读取最多等待 45 秒。没有最终 `result` 时转达脚本报错，避免采用流中临时正文。
