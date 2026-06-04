# 飞书附件 → TOS 同步 + SHA-256 去重元信息

把飞书多维表格（Bitable）里所有附件字段中的附件拉取下来，计算 **SHA-256 + 文件大小** 作为去重指纹，
按 `anno-workbench` 的命名规则上传到火山引擎对象存储（TOS），并把每个附件的元信息落到一个 JSONL 文件，
作为后续写入 MySQL 的中间产物。

> 当前版本**不写 MySQL**，只产出可直接灌库的 `attachments_meta.jsonl`。MySQL 设计方案见文末。

---

## 1. 目标表信息（已探明）

| 项 | 值 |
|---|---|
| 文档链接 | https://meetchances.feishu.cn/base/MauKbJSPLaFb9ysvzY1cjAcJn5d?table=tblcYnrT3K0kBKHS |
| app_token | `MauKbJSPLaFb9ysvzY1cjAcJn5d` |
| table_id | `tblcYnrT3K0kBKHS` |
| 记录总数 | 约 **8533** 条 |
| 附件字段（type=17） | `fld8aA4A5C` = 清洗结果<br>`fldE0Gnjsn` = 选择字段<br>`fld86An0Of` = Golden Solution |

脚本会**自动发现**所有 `type=17` 的附件字段，无需手动指定（也可用 `--fields` / `FEISHU_ATTACHMENT_FIELDS` 限定）。

---

## 2. TOS Key 命名规则

完全对齐 `anno-workbench/server/core/tos.py:54-55` 的 `_prefix()` 设计：

```
attachments/{app_token}/{table_id}/{field_id}/{uuid}/{index}/{filename}
```

| 段 | 含义 | 本脚本取值 |
|---|---|---|
| `attachments/` | 固定命名空间 | 常量 |
| `{app_token}` | Bitable 应用 token | `MauKbJSPLaFb9ysvzY1cjAcJn5d` |
| `{table_id}` | 表 ID | `tblcYnrT3K0kBKHS` |
| `{field_id}` | 附件字段 ID | 如 `fld8aA4A5C` |
| `{uuid}` | 记录的 uuid | **用表里业务 UUID 字段**（列名 UUID，如 `76f40609-c782-4f17-a9fc-385e918b3767`）；该列为空时回退 `record_id` |
| `{index}` | 同一字段内附件序号 | 0,1,2… |
| `{filename}` | 原始文件名 | 如 `经营管理签证Q&A.docx` |

真实例子（dry-run 实测）：

```
attachments/MauKbJSPLaFb9ysvzY1cjAcJn5d/tblcYnrT3K0kBKHS/fld8aA4A5C/recvhAP8yFGQib/0/经营管理签证Q&A.docx
```

> **关于 {uuid}**：原始命名规则里 `{uuid}` 指"记录的 uuid"。本表既有 `record_id`（飞书记录唯一 id），也有一个名为 `UUID` 的业务字段。
> 脚本默认用 `record_id`（一定唯一、一定存在）。若你们的 anno-workbench 约定用业务 UUID 字段，把 `UUID_SOURCE` 改成 `UUID` 即可。

---

## 3. 脚本是怎么做的（流程）

```
┌─────────────┐  app_id/secret   ┌──────────────────────┐
│ FeishuClient│ ───────────────▶ │ tenant_access_token  │ 自动刷新(提前5分钟)
└─────────────┘                  └──────────────────────┘
       │ list_fields() 发现 type=17 附件字段
       │ iter_records() 翻页拉全部记录(page_size=500)
       ▼
  对每条记录的每个附件字段的每个附件(带 index)：
       │
       │ 1) download_attachment()  ← 关键：Bitable 附件必须带 extra 鉴权参数
       │       GET /drive/v1/medias/{file_token}/download?extra={"bitablePerm":{...}}
       ▼
   下载到内存 bytes
       │ 2) sha256 = SHA-256(bytes)；size = len(bytes)
       │ 3) dedup_key = f"{sha256}:{size}"  → 复合去重指纹
       ▼
   去重判断（dedup_index，模拟未来的 MySQL 唯一键查询）
       │  命中 → 跳过物理上传，仅记录映射(dedup_hit=true)
       │  未命中 → build_key() 拼 TOS key → 若对象不存在则 put_object 上传
       ▼
   4) 把这一行元信息 append 到 attachments_meta.jsonl
   5) 更新断点续跑状态 processed_state.json
```

要点：

- **鉴权刷新**：`tenant_access_token` 约 2 小时过期，`FeishuClient` 在到期前 5 分钟自动续期，并对 token 失效错误码自动重试。
- **健壮重试**：对"数据未就绪 `1254607`/偶发 `1254002`"、频控、token 失效做指数退避重试。
- **Bitable 附件下载**：普通 `medias/download` 对 Bitable 附件会 400，必须带 `extra={"bitablePerm":{"tableId":..,"attachments":{field_id:{record_id:[file_token]}}}}`，脚本已封装。
- **去重**：以 `(sha256, size)` 为复合指纹。相同内容只上传一份 TOS 对象，但每条飞书附件记录都会留一行映射（便于"一个文件被多条记录引用"的场景）。
- **断点续跑**：`processed_state.json` 记录已处理的 `(record_id, field_id, index)`，中断后重跑会自动跳过。
- **幂等上传**：上传前 `head_object` 判断 TOS 上是否已存在同 key，存在则跳过。

---

## 4. 安装与运行

```bash
pip install -r requirements.txt        # requests + tos(火山引擎 SDK)

# 配置
cp config.example.env config.env       # 填好 FEISHU_* 与 TOS_*

# 试跑：只下载+算哈希，不上传（不需要 TOS 凭证），先跑 20 条验证
python feishu_attachments_to_tos.py --dry-run --limit 20

# 正式跑：下载 + 上传 TOS（config.env 里填好 TOS_*）
python feishu_attachments_to_tos.py
```

常用参数：

| 参数 | 说明 |
|---|---|
| `--dry-run` | 只下载+算哈希，不上传 TOS |
| `--limit N` | 最多处理 N 条记录（调试用） |
| `--fields fldXXX,fldYYY` | 只处理指定附件字段 |
| `--uuid-source record_id\|UUID` | key 里 `{uuid}` 段来源 |
| `--out attachments_meta.jsonl` | 元信息输出文件 |
| `--state processed_state.json` | 断点续跑状态文件 |

> ⚠️ 飞书凭证已写入 `config.env`，请勿提交到公开仓库；建议 `.gitignore` 掉 `config.env`。

---

## 5. 产出：`attachments_meta.jsonl`

每行一个附件，字段即未来 MySQL 一行：

```json
{
  "app_token": "MauKbJSPLaFb9ysvzY1cjAcJn5d",
  "table_id": "tblcYnrT3K0kBKHS",
  "field_id": "fld8aA4A5C",
  "field_name": "清洗结果",
  "record_id": "recvhAP8yFGQib",
  "uuid": "recvhAP8yFGQib",
  "attachment_index": 0,
  "filename": "经营管理签证Q&A.docx",
  "feishu_file_token": "FQ0WbGRTQopZCrx0pKIcA3h1nLe",
  "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "size_bytes": 25279,
  "sha256": "a8c2df47dd3eff707457a59596a564c852ca77a2b7cdfcb15123eb5bac8dc5b9",
  "tos_bucket": "your-bucket",
  "tos_endpoint": "tos-cn-beijing.volces.com",
  "tos_key": "attachments/MauKbJSPLaFb9ysvzY1cjAcJn5d/tblcYnrT3K0kBKHS/fld8aA4A5C/recvhAP8yFGQib/0/经营管理签证Q&A.docx",
  "uploaded": false,
  "dedup_hit": false,
  "processed_at": "2026-06-04T06:33:49+00:00"
}
```

---

## 6. MySQL 设计方案

详见 [`MYSQL_DESIGN.md`](./MYSQL_DESIGN.md)。
