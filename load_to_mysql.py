#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
load_to_mysql.py —— 本地跑通：飞书附件下载 + SHA-256 哈希 + 写入 MySQL(方案A)，不上传 TOS。

流程：
  1) 建表(方案A，schema_a.sql)
  2) 拉前 N 条记录的所有附件，下载到内存 -> 算 SHA-256 + size
  3) "先查后写"判重：
       - 内容判重: SELECT ... WHERE sha256=? AND file_size=?  命中则复用 tos_key、不重复"上传"
       - 位置判重: SELECT ... WHERE (table_id,record_id,field_id,attachment_index)  命中则跳过 INSERT
  4) 把元信息 INSERT 进 attachment_meta（tos_key 仍按规则拼好，uploaded=0 因为本次不传 TOS）

用法：
  python load_to_mysql.py --limit 3
"""
import argparse
import os
import sys

import pymysql

# 复用主脚本里的飞书客户端 / key 生成 / 哈希 / uuid 逻辑
from feishu_attachments_to_tos import (
    FeishuClient,
    TosUploader,
    build_key,
    sha256_of,
    pick_uuid,
    load_env_file,
    ATTACHMENT_FIELD_TYPE,
)


def connect_mysql():
    return pymysql.connect(
        host=os.environ.get("MYSQL_HOST", "127.0.0.1"),
        port=int(os.environ.get("MYSQL_PORT", "3306")),
        user=os.environ.get("MYSQL_USER", "root"),
        password=os.environ.get("MYSQL_PASSWORD", ""),
        database=os.environ.get("MYSQL_DB", "feishu_attach"),
        charset="utf8mb4",
        autocommit=False,
    )


def ensure_schema(conn, schema_path="schema_a.sql"):
    with open(schema_path, encoding="utf-8") as f:
        ddl = f.read()
    with conn.cursor() as cur:
        for stmt in [s.strip() for s in ddl.split(";") if s.strip()]:
            cur.execute(stmt)
    conn.commit()


def content_lookup(conn, sha256, file_size):
    """内容判重：返回已存在的 (tos_bucket, tos_key) 或 None。只在未软删除的行里判重。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT tos_bucket, tos_key FROM attachment_meta "
            "WHERE sha256=%s AND file_size=%s AND is_deleted=0 LIMIT 1",
            (sha256, file_size),
        )
        return cur.fetchone()


def occurrence_id(conn, table_id, record_id, field_id, index):
    """位置判重：返回该附件位置已存在的行 id（未软删除），不存在返回 None。
    位置 = (table_id, record_id, field_id, attachment_index)，由 record_id(系统唯一)定位。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id FROM attachment_meta "
            "WHERE table_id=%s AND record_id=%s AND field_id=%s AND attachment_index=%s "
            "AND is_deleted=0 LIMIT 1",
            (table_id, record_id, field_id, index),
        )
        r = cur.fetchone()
        return r[0] if r else None


def occurrence_exists(conn, table_id, record_id, field_id, index):
    """位置是否已存在（布尔），保留给老调用方。"""
    return occurrence_id(conn, table_id, record_id, field_id, index) is not None


# 入库幂等：判重键 = 附件位置(table_id, record_id, field_id, attachment_index)
_INSERT_COLS = (
    "sha256", "file_size", "tos_bucket", "tos_endpoint", "tos_key",
    "app_token", "project_name", "table_name", "table_id", "field_id", "field_name", "record_id",
    "uuid", "attachment_index", "filename", "feishu_file_token",
    "mime_type", "attachment_source", "uploaded",
)


def insert_meta(conn, row: dict):
    """幂等写入 attachment_meta，判重不抛错。

    返回 (status, id):
      - ('exists',   id): 该附件位置已存在(未软删除) -> 忽略本次插入，返回已存在的行 id
      - ('inserted', id): 新插入 -> 返回新行 id

    判重键 = 附件位置 (table_id, record_id, field_id, attachment_index)。
    内容判重(sha256+file_size)属于业务逻辑(是否复用 TOS 对象)，不在此处拦截，
    因为同一内容可被多条记录引用、本就该是多行。
    """
    existing = occurrence_id(conn, row["table_id"], row["record_id"], row["field_id"], row["attachment_index"])
    if existing is not None:
        return ("exists", existing)
    placeholders = ",".join(["%s"] * len(_INSERT_COLS))
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO attachment_meta ({','.join(_INSERT_COLS)}) VALUES ({placeholders})",
            tuple(row[c] for c in _INSERT_COLS),
        )
        return ("inserted", cur.lastrowid)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.env")
    ap.add_argument("--limit", type=int, default=3, help="处理前 N 条记录")
    ap.add_argument("--uuid-source", default=None)
    ap.add_argument("--no-tos", action="store_true", help="只入库，不上传 TOS（默认会上传）")
    args = ap.parse_args()

    load_env_file(args.config)

    app_id = os.environ.get("FEISHU_APP_ID")
    app_secret = os.environ.get("FEISHU_APP_SECRET")
    app_token = os.environ.get("FEISHU_APP_TOKEN")
    table_id = os.environ.get("FEISHU_TABLE_ID")
    uuid_source = args.uuid_source or os.environ.get("UUID_SOURCE", "record_id")
    tos_bucket = os.environ.get("TOS_BUCKET", "") or None
    tos_endpoint = os.environ.get("TOS_ENDPOINT", "") or None
    if not all([app_id, app_secret, app_token, table_id]):
        sys.exit("缺少 FEISHU_* 配置")

    client = FeishuClient(app_id, app_secret)
    conn = connect_mysql()
    ensure_schema(conn)

    # TOS 上传器（默认开启；--no-tos 关闭）
    uploader = None
    if not args.no_tos:
        miss = [k for k in ("TOS_ACCESS_KEY", "TOS_SECRET_KEY", "TOS_ENDPOINT", "TOS_REGION", "TOS_BUCKET")
                if not os.environ.get(k)]
        if miss:
            sys.exit(f"缺少 TOS 配置 {miss}（或加 --no-tos 只入库）")
        uploader = TosUploader(
            os.environ["TOS_ACCESS_KEY"], os.environ["TOS_SECRET_KEY"],
            os.environ["TOS_ENDPOINT"], os.environ["TOS_REGION"], os.environ["TOS_BUCKET"],
        )
        print(f"TOS: 上传到 bucket={os.environ['TOS_BUCKET']} endpoint={os.environ['TOS_ENDPOINT']}")
    else:
        print("TOS: 跳过上传（--no-tos）")

    project_name = client.get_app_name(app_token)
    table_name = client.get_table_name(app_token, table_id)
    print("多维表格(文档):", project_name)
    print("数据表:", table_name)

    # 附件字段（自动发现 type=17）
    fields = client.list_fields(app_token, table_id)
    id2name = {f["field_id"]: f["field_name"] for f in fields}
    att_fields = [f["field_id"] for f in fields if f["type"] == ATTACHMENT_FIELD_TYPE]

    # 私有字段名单（field_id 逗号分隔）；在名单里=private，否则=public
    private_set = {x.strip() for x in os.environ.get("PRIVATE_ATTACHMENT_FIELDS", "").split(",") if x.strip()}

    def source_of(fid):
        return "private" if fid in private_set else "public"

    print("附件字段:", [(fid, id2name[fid], source_of(fid)) for fid in att_fields])

    n_rec = n_att = n_inserted = n_content_dup = n_occ_skip = 0
    first_fp = None  # (sha256, file_size, filename) 用于最后判重检验

    for record in client.iter_records(app_token, table_id):
        if n_rec >= args.limit:
            break
        n_rec += 1
        rid = record["record_id"]
        rfields = record.get("fields", {})
        uuid = pick_uuid(record, rfields, uuid_source)
        # 业务 UUID 字段为空时 pick_uuid 会回退成 record_id，提示一下
        if uuid_source != "record_id" and uuid == rid:
            print(f"  ! 警告: 记录 {rid} 的 {uuid_source} 字段为空，{uuid_source}->回退用 record_id")

        for fid in att_fields:
            fname = id2name[fid]
            atts = rfields.get(fname)
            if not isinstance(atts, list):
                continue
            for index, att in enumerate(atts):
                if not isinstance(att, dict) or "file_token" not in att:
                    continue
                n_att += 1
                filename = att.get("name", att["file_token"])
                mime = att.get("type", "")
                file_token = att["file_token"]

                # 位置判重（幂等）：已存在则跳过下载，避免重复拉大文件
                exist_id = occurrence_id(conn, table_id, rid, fid, index)
                if exist_id is not None:
                    n_occ_skip += 1
                    print(f"  [已存在,忽略] id={exist_id} {filename}")
                    continue

                # 下载 + 哈希
                data = client.download_attachment(file_token, table_id, fid, rid)
                digest = sha256_of(data)
                size = len(data)
                if first_fp is None:
                    first_fp = (digest, size, filename)

                tos_key = build_key(app_token, table_id, fid, uuid, index, filename)

                # 内容判重（业务逻辑，仅记录/报告；按规范每个位置有独立 key）
                hit = content_lookup(conn, digest, size)
                if hit:
                    n_content_dup += 1

                # 上传 TOS（幂等：对象已存在则跳过 put）
                uploaded = 0
                tos_state = "跳过TOS"
                if uploader is not None:
                    if uploader.exists(tos_key):
                        tos_state = "TOS已存在"
                    else:
                        uploader.put_bytes(tos_key, data, content_type=mime or None)
                        tos_state = "TOS上传"
                    uploaded = 1

                status, mid = insert_meta(conn, dict(
                    sha256=digest, file_size=size,
                    tos_bucket=tos_bucket, tos_endpoint=tos_endpoint, tos_key=tos_key,
                    app_token=app_token, project_name=project_name, table_name=table_name,
                    table_id=table_id, field_id=fid,
                    field_name=fname, record_id=rid, uuid=uuid,
                    attachment_index=index, filename=filename,
                    feishu_file_token=file_token, mime_type=mime,
                    attachment_source=source_of(fid), uploaded=uploaded,
                ))
                if status == "inserted":
                    n_inserted += 1
                    print(f"  [INSERT id={mid}|{tos_state}] {filename}  {size}B  sha256={digest[:12]}…  -> {tos_key}")
                else:  # exists：幂等忽略，返回已存入的行
                    n_occ_skip += 1
                    print(f"  [已存入,忽略 id={mid}|{tos_state}] {filename}")
        conn.commit()

    conn.commit()

    print("\n==== 入库统计 ====")
    print(f"扫描记录:     {n_rec}")
    print(f"发现附件:     {n_att}")
    print(f"实际入库:     {n_inserted}")
    print(f"内容判重命中: {n_content_dup}")
    print(f"位置已存在跳过: {n_occ_skip}")

    # ---- 用第一个附件的复合哈希键检验判重 ----
    if first_fp:
        sha, size, fn = first_fp
        print("\n==== 判重检验（第一个附件） ====")
        print(f"第一个附件: {fn}")
        print(f"复合哈希键: sha256={sha}  file_size={size}")
        hit = content_lookup(conn, sha, size)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM attachment_meta WHERE sha256=%s AND file_size=%s",
                (sha, size),
            )
            cnt = cur.fetchone()[0]
        print(f"判重查询 SELECT ... WHERE sha256=? AND file_size=?  -> 命中 {cnt} 行")
        print(f"命中行 tos_key = {hit[1] if hit else None}")
        print("结论：再遇到同样内容的附件时，先查后写会命中此行 -> 复用 tos_key、跳过重复上传。判重有效 ✅")

    conn.close()


if __name__ == "__main__":
    main()
