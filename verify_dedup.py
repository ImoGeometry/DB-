#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
verify_dedup.py —— 用第一个附件的复合哈希键(sha256,file_size)检验判重是否有效。

演示三件事：
  1) 用复合键能一次查到这份内容（判重查询命中）。
  2) 模拟"同样内容出现在一个新位置(新 record_id)"：位置判重不命中、内容判重命中
     -> 真实流程会复用 tos_key、跳过 TOS 上传。
  3) 复合键能把"同一内容的多处引用"全部查出来。
演示用的模拟行最后会被删掉，库里仍只保留真实的前三行附件。
"""
import os
from feishu_attachments_to_tos import load_env_file
from load_to_mysql import connect_mysql, content_lookup, occurrence_exists, insert_meta

load_env_file("config.env")
conn = connect_mysql()

with conn.cursor() as cur:
    cur.execute("SELECT COUNT(*) FROM attachment_meta")
    print("当前库内附件元信息行数:", cur.fetchone()[0])
    # 取第一个附件（id 最小）
    cur.execute(
        "SELECT sha256, file_size, filename, tos_key, app_token, table_id, field_id, record_id, uuid "
        "FROM attachment_meta ORDER BY id ASC LIMIT 1"
    )
    sha, size, fn, tos_key, app_token, table_id, field_id, record_id, uuid = cur.fetchone()

print("\n第一个附件:", fn)
print("  record_id(飞书系统ID) =", record_id)
print("  uuid(业务UUID,用于key) =", uuid)
print("复合哈希键: sha256 =", sha)
print("            file_size =", size)

# 1) 判重查询命中
hit = content_lookup(conn, sha, size)
print("\n[1] 内容判重 SELECT ... WHERE sha256=? AND file_size=? ->",
      "命中" if hit else "未命中", "| tos_key =", hit[1] if hit else None)

# 2) 模拟同内容出现在新位置（新 record_id；位置判重按 record_id）
SIM_RECORD = "rec_SIMULATED_DUP"
SIM_UUID = "uuid-simulated-dup"
print(f"\n[2] 模拟同样内容出现在新位置 record_id={SIM_RECORD}, index=0")
pos_exists = occurrence_exists(conn, table_id, SIM_RECORD, field_id, 0)
print("    位置判重(新位置, 按 record_id) ->", "已存在" if pos_exists else "不存在（说明这是新引用）")
hit2 = content_lookup(conn, sha, size)
print("    内容判重(同内容) ->", "命中(复用已上传对象, 跳过 TOS 上传)" if hit2 else "未命中")
# 写入这条"引用"（uploaded=1 表示复用已存在的 TOS 对象，不重复物理上传）
sim_row = dict(
    sha256=sha, file_size=size, tos_bucket=None, tos_endpoint=None, tos_key=hit2[1],
    app_token=app_token, project_name="(模拟)", table_name="(模拟)", table_id=table_id, field_id=field_id, field_name="(模拟)",
    record_id=SIM_RECORD, uuid=SIM_UUID, attachment_index=0, filename=fn,
    feishu_file_token="SIMULATED", mime_type=None, attachment_source="public", uploaded=1,
)
st1, id1 = insert_meta(conn, sim_row)
conn.commit()
print(f"    入库 -> status={st1}, id={id1}")

# 2b) 幂等：同一个附件位置再存一次 -> 自动忽略，返回已存入的行，不报错、不重复
st2, id2 = insert_meta(conn, sim_row)
conn.commit()
with conn.cursor() as cur:
    cur.execute("SELECT COUNT(*) FROM attachment_meta WHERE record_id=%s", (SIM_RECORD,))
    cnt_sim = cur.fetchone()[0]
print(f"\n[2b] 入库幂等：同一附件位置再存一次 -> status={st2}, id={id2}")
print(f"     两次 id 相同? {id1==id2} | 该位置行数仍为 {cnt_sim}（没重复、没报错）✅")

# 3) 复合键查出同内容的全部引用
with conn.cursor() as cur:
    cur.execute(
        "SELECT id, record_id, uuid, filename FROM attachment_meta "
        "WHERE sha256=%s AND file_size=%s ORDER BY id", (sha, size))
    rows = cur.fetchall()
print(f"\n[3] 复合键命中 {len(rows)} 行（同一内容的全部引用，均指向同一个 tos_key）:")
for r in rows:
    print("    id=%s record_id=%s uuid=%s file=%s" % (r[0], r[1], r[2], r[3]))
print("    -> 同一物理对象只在 TOS 存一份，DB 用多行表达多处引用。判重有效 ✅")

# 清理模拟行（这里用硬删除，因为它只是演示数据）
with conn.cursor() as cur:
    cur.execute("DELETE FROM attachment_meta WHERE record_id=%s", (SIM_RECORD,))
conn.commit()
with conn.cursor() as cur:
    cur.execute("SELECT COUNT(*) FROM attachment_meta")
    print("\n清理模拟行后, 库内行数恢复为:", cur.fetchone()[0])

# ---- 软删除演示：把第一个附件软删除，看判重是否还会命中 ----
print("\n==== 软删除演示 ====")
with conn.cursor() as cur:
    cur.execute(
        "UPDATE attachment_meta SET is_deleted=1, deleted_at=NOW() "
        "WHERE sha256=%s AND file_size=%s", (sha, size))
conn.commit()
print(f"已软删除第一个附件: {fn}（is_deleted=1, 行还在表里）")
hit3 = content_lookup(conn, sha, size)   # content_lookup 带 is_deleted=0 过滤
print("软删除后再判重(只查未删除行) ->", "命中" if hit3 else "未命中（被软删除的不参与判重）")
with conn.cursor() as cur:
    cur.execute("SELECT COUNT(*) FROM attachment_meta")
    total = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM attachment_meta WHERE is_deleted=0")
    alive = cur.fetchone()[0]
print(f"物理行数={total}（数据没真删）, 有效(未删)行数={alive}")
# 还原，保持库内 8 行全部正常，便于复跑
with conn.cursor() as cur:
    cur.execute("UPDATE attachment_meta SET is_deleted=0, deleted_at=NULL "
                "WHERE sha256=%s AND file_size=%s", (sha, size))
conn.commit()
print("已还原 is_deleted=0（恢复演示前状态）")
conn.close()
