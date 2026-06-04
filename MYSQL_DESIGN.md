# MySQL 设计方案：附件元信息 + SHA-256 判重

需求拆解：

1. **能一次找到 TOS 上的文件** —— 存全 bucket / endpoint / key，单行即可定位对象。
2. **哈希判重** —— 以 `(sha256, file_size)` 作为**复合判重键**（第二键用 file size）。
3. **不使用 UNIQUE 约束** —— 判重由应用层"先查后写"完成，DB 只用**普通索引**加速查询，不靠唯一键拦截。
4. 一个物理文件可能被**多条飞书记录 / 多个字段**引用（相同内容只该在 TOS 存一份）。

> 关键约定：**`(sha256, file_size)` 是普通 `KEY`，不是 `UNIQUE KEY`**。
> 判重流程 = 入库/上传前先 `SELECT` 查这条指纹是否已存在，存在就复用、不存在才上传 + 写库。
> 这样既能判重，又不会因唯一约束在并发/重跑时抛错或丢数据。

下面给两套方案：**单表方案**（简单、贴合你的描述）和 **两表方案**（推荐，干净地表达"内容 vs 引用"）。

---

## 方案 A：单表（最贴近原始描述，落地最快）

一行 = 一个"飞书附件出现位置"，同时冗余存内容指纹与 TOS 位置。

```sql
CREATE TABLE attachment_meta (
  id              BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,

  -- ===== 内容指纹（复合判重键，普通索引，非 UNIQUE）=====
  sha256          CHAR(64)        NOT NULL COMMENT 'SHA-256 十六进制',
  file_size       BIGINT UNSIGNED NOT NULL COMMENT '字节数，判重第二键',

  -- ===== TOS 定位（一次找到）=====
  tos_bucket      VARCHAR(128)    NOT NULL,
  tos_endpoint    VARCHAR(255)    NOT NULL,
  tos_key         VARCHAR(1024)   NOT NULL COMMENT 'attachments/{app}/{table}/{field}/{uuid}/{index}/{filename}',

  -- ===== 飞书来源坐标 =====
  app_token       VARCHAR(64)     NOT NULL,
  table_id        VARCHAR(64)     NOT NULL,
  field_id        VARCHAR(64)     NOT NULL,
  field_name      VARCHAR(255)        NULL,
  record_id       VARCHAR(64)     NOT NULL COMMENT '飞书系统记录 ID(rec...)，飞书侧溯源/位置判重',
  uuid            VARCHAR(128)    NOT NULL COMMENT 'key 里的 {uuid}，来源=业务 UUID 字段(列名 UUID)；为空回退 record_id',
  attachment_index INT UNSIGNED   NOT NULL,
  filename        VARCHAR(512)    NOT NULL,
  feishu_file_token VARCHAR(128)  NOT NULL,
  mime_type       VARCHAR(255)        NULL,

  -- 附件来源：公开字段(public) / 私有字段(private)
  attachment_source ENUM('public','private') NOT NULL DEFAULT 'public'
                  COMMENT '附件来源字段类型：public=公开字段, private=私有字段',

  uploaded        TINYINT(1)      NOT NULL DEFAULT 0,

  -- 软删除
  is_deleted      TINYINT(1)      NOT NULL DEFAULT 0 COMMENT '0=正常,1=已删除',
  deleted_at      DATETIME            NULL COMMENT '软删除时间，未删除为 NULL',

  created_at      DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at      DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,

  PRIMARY KEY (id),

  -- 复合判重键：普通索引（非 UNIQUE），带 is_deleted 便于"只在未删除行里判重"
  KEY idx_hash (sha256, file_size, is_deleted),

  -- 出现位置：普通索引，重跑时先查这条位置是否已处理（非 UNIQUE）。位置由 record_id(系统唯一)定位
  KEY idx_occurrence (table_id, uuid, field_id, attachment_index, is_deleted),

  -- 反查 / 运维
  KEY idx_tos_key (tos_key(255)),
  KEY idx_token (feishu_file_token),
  KEY idx_source (attachment_source),
  KEY idx_deleted (is_deleted)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
  COMMENT='飞书附件元信息 + SHA256 判重';
```

> **新增两列**：
> - `attachment_source` —— 附件来自**公开字段**还是**私有字段**（脚本里用 `PRIVATE_ATTACHMENT_FIELDS` 配置哪些 field_id 算 private，默认全 public）。
> - `is_deleted` + `deleted_at` —— **软删除**。所有判重 `SELECT` 都带 `AND is_deleted=0`，被软删除的行不参与判重、不被复用。
>
> **`record_id` vs `uuid`（务必不要搞混）**：
> - `record_id` = 飞书**系统**记录 ID（如 `recvhAP8yFGQib`），API 顶层返回，**下载附件的 extra 鉴权参数、位置判重**都用它。
> - `uuid` = 表里**业务 UUID 字段**值（如 `76f40609-…`），**只用于拼 TOS key 的 `{uuid}` 段**。
> - 二者来源不同、用途不同；脚本里 `rid=record["record_id"]`、`uuid=pick_uuid(...)` 全程分开传，绝不互换。

### 判重 / 写入流程（应用层"先查后写"）

```sql
-- 1) 内容判重：这份内容是否已经上传过？（只在未软删除的行里判重）
SELECT tos_bucket, tos_key
FROM attachment_meta
WHERE sha256 = ? AND file_size = ? AND is_deleted = 0
LIMIT 1;
--  查到 -> 复用该 tos_key，跳过 TOS 物理上传
--  没查到 -> 上传 TOS，tos_key 用新拼的 key

-- 2) 出现位置判重：这条记录的这个附件是否已经写过？（断点续跑/重跑）。位置由 record_id(系统唯一)定位
SELECT id FROM attachment_meta
WHERE table_id = ? AND uuid = ? AND field_id = ? AND attachment_index = ?
  AND is_deleted = 0
LIMIT 1;
--  查到 -> 跳过
--  没查到 -> INSERT 这一行

-- 软删除（不是物理 DELETE，只打标记）
UPDATE attachment_meta SET is_deleted = 1, deleted_at = NOW() WHERE id = ?;
```

要点：

- `(sha256, file_size)` 是**普通索引**，所以"一份内容被多条记录引用"会自然产生多行——这是预期，不会被唯一约束拦下。
- 判重完全在应用层：查得到就复用、查不到才写，DB 不抛唯一冲突。
- 缺点：内容相同的文件，TOS 位置 / 大小在多行里重复存储；"这个文件被几条记录引用"要 `GROUP BY sha256, file_size` 统计。

---

## 方案 B：两表（推荐）—— 内容表 + 引用表

把"物理内容"和"引用关系"拆开。**两张表的指纹/位置键都用普通索引，不加 UNIQUE**，判重一律走"先查后写"。

### B1. 内容表 `attachment_blob`（一份内容理想上一行，TOS 一份）

```sql
CREATE TABLE attachment_blob (
  id           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,

  sha256       CHAR(64)        NOT NULL,
  file_size    BIGINT UNSIGNED NOT NULL,

  tos_bucket   VARCHAR(128)    NOT NULL,
  tos_endpoint VARCHAR(255)    NOT NULL,
  tos_key      VARCHAR(1024)   NOT NULL COMMENT '该内容首次落盘的对象 key',
  mime_type    VARCHAR(255)        NULL,

  ref_count    INT UNSIGNED    NOT NULL DEFAULT 0 COMMENT '被引用次数(可选维护)',
  created_at   DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,

  PRIMARY KEY (id),
  -- 复合判重键：普通索引（非 UNIQUE），靠应用层"先查后写"保证一份内容一行
  KEY idx_content (sha256, file_size)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
```

### B2. 引用表 `attachment_ref`（每个飞书附件出现位置一行）

```sql
CREATE TABLE attachment_ref (
  id               BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  blob_id          BIGINT UNSIGNED NOT NULL COMMENT '-> attachment_blob.id',

  app_token        VARCHAR(64)     NOT NULL,
  table_id         VARCHAR(64)     NOT NULL,
  field_id         VARCHAR(64)     NOT NULL,
  field_name       VARCHAR(255)        NULL,
  record_id        VARCHAR(64)     NOT NULL,
  uuid             VARCHAR(128)    NOT NULL,
  attachment_index INT UNSIGNED    NOT NULL,
  filename         VARCHAR(512)    NOT NULL,
  feishu_file_token VARCHAR(128)   NOT NULL,
  created_at       DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,

  PRIMARY KEY (id),
  -- 出现位置：普通索引（非 UNIQUE），重跑时先查
  KEY idx_occurrence (table_id, record_id, field_id, attachment_index),
  KEY idx_blob (blob_id),
  KEY idx_record (table_id, record_id),
  KEY idx_token (feishu_file_token)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
```

> 这里也**不建外键约束**，避免高并发写入时的额外锁与维护成本；`blob_id` 的一致性由应用层保证。

### 写入流程（每个附件，全程"先查后写"）

```sql
-- 1) 内容判重
SELECT id, tos_bucket, tos_key FROM attachment_blob
WHERE sha256 = ? AND file_size = ? LIMIT 1;
--  查到     -> 拿到 blob_id，复用 tos_key，跳过 TOS 上传
--  没查到   -> 上传 TOS，然后：
INSERT INTO attachment_blob (sha256, file_size, tos_bucket, tos_endpoint, tos_key, mime_type)
VALUES (?, ?, ?, ?, ?, ?);   -- 得到新 blob_id

-- 2) 出现位置判重
SELECT id FROM attachment_ref
WHERE table_id=? AND record_id=? AND field_id=? AND attachment_index=? LIMIT 1;
--  没查到 -> 写引用：
INSERT INTO attachment_ref
  (blob_id, app_token, table_id, field_id, field_name, record_id, uuid,
   attachment_index, filename, feishu_file_token)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
```

常用查询：

```sql
-- 一份内容被哪些记录引用
SELECT r.* FROM attachment_ref r JOIN attachment_blob b ON r.blob_id = b.id
WHERE b.sha256 = ? AND b.file_size = ?;

-- 某条飞书记录的所有附件 + TOS 位置
SELECT r.filename, b.tos_bucket, b.tos_key, b.file_size
FROM attachment_ref r JOIN attachment_blob b ON r.blob_id = b.id
WHERE r.table_id = ? AND r.record_id = ?;
```

---

## 关键设计点说明

| 设计点 | 说明 |
|---|---|
| **判重用普通索引 + 先查后写，不用 UNIQUE** | 按需求约定：DB 不加唯一约束，判重逻辑在应用层。`(sha256, file_size)` 建普通 `KEY` 仅为把 `SELECT ... WHERE sha256=? AND file_size=?` 走索引、O(log n) 命中。好处：并发/重跑不会抛唯一冲突，灌库脚本更简单；代价：理论上若漏查可能写出重复行（见下条）。 |
| **没有 UNIQUE 怎么防重复行** | 靠"先 SELECT 判重，再 INSERT"。单线程灌库天然安全；若多并发，给"同一指纹"的处理加应用层去重（如按 `sha256` 做分片串行、或 Redis SETNX 占位），而不是依赖 DB 唯一键。 |
| **为什么 `(sha256, file_size)` 复合而不是只用 sha256** | ① size 几乎零成本，作为附加判据可在极小概率哈希碰撞时再加一道闸；② 可先用 size 快速排除再比对 hash；③ 符合"第二键用 file size"的要求。 |
| **`CHAR(64)` 存 sha256** | 十六进制定长 64。想更省空间可用 `BINARY(32)` 存原始字节（省一半），但查询要 `UNHEX()`，可读性差。 |
| **`COLLATE utf8mb4_bin`** | sha256 区分大小写、文件名含中文/emoji，用 `utf8mb4` + 二进制排序避免大小写折叠与比较歧义。 |
| **`tos_key` 前缀索引 `(255)`** | InnoDB 单列索引 key 长度有限，`tos_key` 较长，建前缀索引即可满足反查。 |
| **ref_count / 删除（两表）** | 可维护 `ref_count`，某记录附件被删时减计数，减到 0 再删 TOS 对象，避免误删被别处引用的文件。 |
| **数据量** | 约 8533 条记录、每条最多十几个附件，万级~十万级，单库 InnoDB 足够，无需分库分表/分区。 |

---

## 从 JSONL 灌库

脚本产出的 `attachments_meta.jsonl` 字段与上述列一一对应，灌库时统一"先查后写"：

- **方案 A**：每行先按 `(sha256, file_size)` 查内容是否已上传（决定是否复用 tos_key），再按 `(table_id, record_id, field_id, attachment_index)` 查出现位置是否已写，未写则 `INSERT`。
- **方案 B**：每行先查/插 `attachment_blob`（按 `sha256 + file_size`）拿 `blob_id`，再查/插 `attachment_ref`。

> 后续若把"上传 TOS"和"写 MySQL"合进脚本：把 `feishu_attachments_to_tos.py` 里内存版 `dedup_index` 换成对内容表的
> `SELECT ... WHERE sha256=? AND file_size=?`，把断点续跑的 `processed_state.json` 换成对出现位置的 `SELECT` 判重即可，整体流程不变。
