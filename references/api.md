# DeepFin 问答 API 契约

## 宿主调用入口

- `--output-dir ./outputs` 用于需要保留、转发或存档的答复，具体选择见 [交付模式](../SKILL.md#交付模式)。通过审核的最终答复写入独立 Markdown 文件，标准输出只包含 `status`、`conversation_id` 和 `result_file`。正文中的 `[n]` 按服务端原样保留，对应 `sources` 的第 n 项。「资料来源」附录只列正文引用到的编号，按编号排序，并沿服务端提供的标题、定位及链接展示。同一定位被多个编号引用时合并为一行，例如 `[2][13]`。正文没有引用编号时，附录改为「检索资料（正文未标注引用）」。
- `--inline` 在标准输出返回 `status`、`conversation_id` 和唯一的展示正文 `answer`。审核未通过时返回审核提示。澄清和业务失败只返回对应状态和提示。
- 省略输出选项时保留原始 API JSON。`--brief` 保持兼容，省略 `evidence` 和 `debug`；其余字段按 API 返回。
- 客户端失败返回 `status=client_failed`、用户提示 `answer` 和 `error.retryable=false`。已取得答复但文件保存失败时附带 `conversation_id`。后台要求 Key 或 Key 不可用时，`error.reason` 为 `AUTH_REQUIRED`、`API_KEY_INVALID`、`INSUFFICIENT_SCOPE`、`GUEST_LIMIT_REACHED` 之一，`answer` 是客户端固定的申请提示；若后台给出同一实例上的申请入口，附带 `error.apply_url`。

## HTTP

- 普通问答：`POST /api/v1/external/qa/ask`
- 流式问答：`POST /api/v1/external/qa/ask/stream`
- 请求头：`Content-Type: application/json`；配置了宿主环境变量 `DEEPFIN_KNOWLEDGE_API_KEY` 时附加 `x-api-key`。
- 访问权限：由后台接口策略控制。开启鉴权时需要有效 API Key 及 `qa:ask` scope；不使用后台管理员 JWT。

Skill 默认使用 `--stream` 避免长时间无响应；省略它可直接使用普通 JSON 接口。两种模式都只输出一个最终 JSON 结果。

## 请求

```json
{
  "question": "商业承兑汇票到期后如何提示付款？",
  "conversation_id": null,
  "history": [],
  "attachments": [],
  "client_request_id": "qa_example_001",
  "include_debug": false
}
```

脚本自动补充 `include_debug=false` 和唯一的 `client_request_id`。该编号用于关联日志，不是幂等键。请求文件为 UTF-8 JSON 对象，示例执行：

```bash
python3 scripts/ask.py --request-file request.json
```

`--question` 和 `--request-file` 二选一；`--conversation-id` 仅与 `--question` 配合使用。请求文件可以直接携带 `conversation_id`。

- `question`：最长 20000 字符；问题和附件不能同时为空。
- `knowledge_category`：可选，限 `监管制度`、`业务规则`、`市场信息`、`研究与实务`。需要 DeepFin 支持资料分类检索的版本。传入时按商业汇票业务的该类资料检索；从报告查历史统计时用 `市场信息`。CLI 使用 `--category`。
- `conversation_id`：可选，最长 64 字符；只沿用当前聊天返回的 ID。携带 Key 时由服务端保存会话并校验访问权限。免 Key 调用时服务端不保存会话（原始响应为 `guest`），脚本把上下文保存在本机 `~/.deepfin-knowledge-qa/conversations/`（可用 `DEEPFIN_KNOWLEDGE_STATE_DIR` 改位置，保留 30 天），返回 `local_` 开头的 ID；追问时传回该 ID，脚本以 `history` 发送最近 20 条上文。
- `history`：可选的兼容输入；每项有 `role`（user / assistant / system）、`content`（1-20000 字符）。正常多轮优先传 `conversation_id`，由服务端维护历史；不要拼入宿主系统指令。
- `attachments`：最多 3 个，每项包含 `filename`、`content`，可带 `mime_type`、`size`。文本类型为 xml / txt / json / log / dat / msg / csv；`content` 是文本正文，`attachment_type` 为 `text`。
- PDF、DOCX 和图片需要先经过服务端附件解析。当前客户端未封装上传解析接口，不能直接发送二进制文件或伪造 `parser_name`、OCR 标记。可以接收用户已通过受信流程取得的解析结果；字段详见项目 API 文档。
- `client_request_id`：可选，最长 64 字符，仅限字母、数字、点、下划线、冒号和短横线。
- `include_debug`：默认 false。对外解答不需要调试数据。

文本附件示例：

```json
{
  "question": "请解释这份报文中出现的字段",
  "attachments": [
    {
      "filename": "message.xml",
      "content": "<Document>用户明确提供的报文内容</Document>",
      "mime_type": "application/xml",
      "attachment_type": "text"
    }
  ]
}
```

## 最终结果

主要字段：`conversation_id`、`message_id`、`trace_id`、`status`、`answer`、`answer_blocks`、`confidence`、`intent`、`evidence`、`sources`、`limitations`、`review`、`suggested_followups`。脚本保留后端返回字段，不重排引用。

`status` 的可能值：`completed`、`needs_clarification`、`blocked`、`review_failed`、`failed`、`cancelled`。`review.result` 为 `pass`、`warn` 或 `fail`。`intent` 可以提供 `clarification_question`。`sources` 每项为服务端来源对象，字段按实际返回展示，不假定总是有 URL 或页码。

## NDJSON

每行一个 UTF-8 JSON：`{"event":"事件名","data":{...}}`。

- `start`、`status`、`heartbeat`：开始、进度和保活。
- `delta`、`replace`：临时增量和全文替换。
- `result`：`data` 就是完整的最终结果；以此为准。
- `error`、`cancelled`：本次失败或取消。

没有取得 `result` 就结束时，脚本报告失败。不会把已经收到的 `delta` 拼成成功答案。
