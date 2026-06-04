-- 方案 A：单表。判重靠普通索引 + 应用层"先查后写"，不使用 UNIQUE 约束。
CREATE TABLE IF NOT EXISTS attachment_meta (
  id               BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,

  -- 内容指纹（复合判重键，普通索引，非 UNIQUE）
  sha256           CHAR(64)        NOT NULL COMMENT 'SHA-256 十六进制',
  file_size        BIGINT UNSIGNED NOT NULL COMMENT '字节数，判重第二键',

  -- TOS 定位（一次找到）
  tos_bucket       VARCHAR(128)        NULL,
  tos_endpoint     VARCHAR(255)        NULL,
  tos_key          VARCHAR(1024)   NOT NULL COMMENT 'attachments/{app}/{table}/{field}/{uuid}/{index}/{filename}',

  -- 飞书来源坐标
  app_token        VARCHAR(64)     NOT NULL,
  project_name     VARCHAR(255)        NULL COMMENT '整个多维表格(Bitable 文档)名称，如「【正式】Agent 研判项目 0422 期」',
  table_name       VARCHAR(255)        NULL COMMENT '数据表名称，如「超能研判项目 0422期」',
  table_id         VARCHAR(64)     NOT NULL,
  field_id         VARCHAR(64)     NOT NULL,
  field_name       VARCHAR(255)        NULL,
  record_id        VARCHAR(64)     NOT NULL COMMENT '飞书系统记录 ID(rec...)，作飞书侧溯源/位置判重',
  uuid             VARCHAR(128)    NOT NULL COMMENT 'TOS key 里的 {uuid} 段 = 记录的 uuid，来源=表里业务 UUID 字段(列名 UUID)；为空回退 record_id',
  attachment_index INT UNSIGNED    NOT NULL,
  filename         VARCHAR(512)    NOT NULL,
  feishu_file_token VARCHAR(128)   NOT NULL,
  mime_type        VARCHAR(255)        NULL,

  -- 附件来源：公开字段(public) / 私有字段(private)
  attachment_source ENUM('public','private') NOT NULL DEFAULT 'public'
                    COMMENT '附件来源字段类型：public=公开字段, private=私有字段',

  uploaded         TINYINT(1)      NOT NULL DEFAULT 0 COMMENT '是否已上传 TOS',

  -- 软删除
  is_deleted       TINYINT(1)      NOT NULL DEFAULT 0 COMMENT '软删除标记：0=正常,1=已删除',
  deleted_at       DATETIME            NULL COMMENT '软删除时间，未删除为 NULL',

  created_at       DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at       DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,

  PRIMARY KEY (id),
  -- 判重索引带上 is_deleted，便于"只在未删除行里判重"
  KEY idx_hash (sha256, file_size, is_deleted),
  -- 位置判重用 record_id(系统唯一)，比业务 uuid 更可靠
  KEY idx_occurrence (table_id, record_id, field_id, attachment_index, is_deleted),
  KEY idx_tos_key (tos_key(255)),
  KEY idx_token (feishu_file_token),
  KEY idx_deleted (is_deleted)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
  COMMENT='飞书附件元信息 + SHA256 判重(方案A)';
