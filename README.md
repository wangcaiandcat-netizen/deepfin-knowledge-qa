# DeepFin 商业汇票知识库问答

查询票据监管制度、票交所业务规则、历史市场报告和研究实务。答复及引用来自 DeepFin，支持同一主题的连续追问。

## 安装

打开 [v0.4.0 发布页](https://github.com/wangcaiandcat-netizen/deepfin-knowledge-qa/releases/tag/v0.4.0)，下载对应平台的 ZIP。

- **WorkBuddy** 在「专家·技能·连接器 → 技能 → 添加技能 → 上传技能」选择 WorkBuddy ZIP。
- **SkillHub.cn** 在技能发布页上传 SkillHub ZIP，或导入本仓库。ZIP 根目录包含 `SKILL.md`。

客户端使用 Python 3.10 及以上版本，仅依赖标准库。默认连接 `https://deepfin.vip`。生产问答需要具备 `qa:ask` 权限的 API Key。将 Key 配置到宿主的私密环境变量 `DEEPFIN_KNOWLEDGE_API_KEY`。申请入口和检查命令见 [连接配置](references/connection.md)。

安装后可在宿主中调用 `deepfin-knowledge-qa`，例如询问「商业汇票的付款期限最长多久？」。交付模式与追问方式见 [SKILL.md](SKILL.md)。
