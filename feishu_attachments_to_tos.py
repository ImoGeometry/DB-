#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
feishu_attachments_to_tos.py

把飞书多维表格(Bitable)里某些附件字段中的所有附件拉取下来，计算 SHA-256 + 文件大小，
然后按照 anno-workbench 的命名规则上传到火山引擎对象存储(TOS)：

    attachments/{app_token}/{table_id}/{field_id}/{uuid}/{index}/{filename}

每个附件的元信息（TOS 位置 + 哈希）会被追加写入一个本地 JSONL 文件，
作为后续写入 MySQL 的中间产物（本脚本暂不做 MySQL 写入逻辑）。

依赖：
    pip install requests tos

用法示例：
    # 1) 试跑：只下载 + 算哈希，不真正上传 TOS（不需要 TOS 凭证）
    python feishu_attachments_to_tos.py --dry-run --limit 20

    # 2) 正式跑：下载 + 上传 TOS
    python feishu_attachments_to_tos.py

配置：见同目录 config.example.env，复制成 config.env 后填好。
"""

import argparse
import hashlib
import io
import json
import os
import sys
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional

import requests

# ----------------------------------------------------------------------------
# 常量 / 默认值
# ----------------------------------------------------------------------------
FEISHU_BASE = "https://open.feishu.cn/open-apis"

# 这个多维表格的坐标（来自需求里的链接）
DEFAULT_APP_TOKEN = "MauKbJSPLaFb9ysvzY1cjAcJn5d"
DEFAULT_TABLE_ID = "tblcYnrT3K0kBKHS"

# 飞书 Bitable 附件字段的 type 值为 17
ATTACHMENT_FIELD_TYPE = 17

# TOS key 前缀，与 anno-workbench/server/core/tos.py 保持一致
KEY_NAMESPACE = "attachments"


# ----------------------------------------------------------------------------
# 轻量级 .env 加载（避免引入 python-dotenv 依赖）
# ----------------------------------------------------------------------------
def load_env_file(path: str) -> None:
    if not path or not os.path.isfile(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            # 不覆盖已经存在的真实环境变量
            os.environ.setdefault(k, v)


# ----------------------------------------------------------------------------
# 飞书 tenant_access_token 管理（自动刷新）
# ----------------------------------------------------------------------------
class FeishuClient:
    def __init__(self, app_id: str, app_secret: str, session: Optional[requests.Session] = None):
        self.app_id = app_id
        self.app_secret = app_secret
        self.session = session or requests.Session()
        self._token = ""
        self._token_exp = 0.0  # epoch 秒

    # -- token ---------------------------------------------------------------
    def _refresh_token(self) -> None:
        url = f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal"
        resp = self.session.post(
            url,
            json={"app_id": self.app_id, "app_secret": self.app_secret},
            timeout=30,
        )
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"获取 tenant_access_token 失败: {data}")
        self._token = data["tenant_access_token"]
        # 提前 5 分钟过期，留刷新余量
        self._token_exp = time.time() + max(60, int(data.get("expire", 7200)) - 300)

    def token(self) -> str:
        if not self._token or time.time() >= self._token_exp:
            self._refresh_token()
        return self._token

    def _auth_headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.token()}"}

    # -- 带重试的通用请求 ----------------------------------------------------
    def _request(self, method: str, url: str, *, params=None, stream=False, max_retry=5):
        """对飞书接口做带退避的重试，处理限流 / 数据未就绪 / token 过期。"""
        backoff = 1.0
        last = None
        for attempt in range(max_retry):
            headers = self._auth_headers()
            resp = self.session.request(
                method, url, headers=headers, params=params, stream=stream, timeout=120
            )
            # 二进制下载：直接看 HTTP 状态码
            ctype = resp.headers.get("Content-Type", "")
            if stream and "application/json" not in ctype:
                if resp.status_code == 200:
                    return resp
                # 401/403 可能是 token 过期
                if resp.status_code in (401, 403):
                    self._refresh_token()
                last = f"HTTP {resp.status_code}"
                time.sleep(backoff)
                backoff *= 2
                continue

            # JSON 接口
            try:
                data = resp.json()
            except Exception:
                last = f"非 JSON 响应 HTTP {resp.status_code}: {resp.text[:200]}"
                time.sleep(backoff)
                backoff *= 2
                continue

            code = data.get("code")
            if code == 0:
                return data
            # 常见可重试错误：数据未就绪 / 偶发 Fail / 频控 / token 失效
            if code in (1254607, 1254002):  # data not ready / 偶发 Fail
                last = data
                time.sleep(backoff)
                backoff *= 2
                continue
            if code in (99991400, 99991401, 99991661, 1061045):  # 频控类
                last = data
                time.sleep(backoff)
                backoff *= 2
                continue
            if code in (99991663, 99991664, 99991668):  # token 失效
                self._refresh_token()
                last = data
                time.sleep(backoff)
                continue
            # 其它错误：直接抛
            raise RuntimeError(f"飞书接口错误 {method} {url}: {data}")
        raise RuntimeError(f"飞书接口重试 {max_retry} 次仍失败 {url}: {last}")

    # -- 业务接口 ------------------------------------------------------------
    def list_fields(self, app_token: str, table_id: str) -> List[dict]:
        url = f"{FEISHU_BASE}/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
        out, page = [], None
        while True:
            params = {"page_size": 100}
            if page:
                params["page_token"] = page
            data = self._request("GET", url, params=params)
            out.extend(data["data"]["items"])
            if data["data"].get("has_more"):
                page = data["data"]["page_token"]
            else:
                break
        return out

    def get_app_name(self, app_token: str) -> str:
        """取整个多维表格(Bitable 文档/app)的名称。"""
        url = f"{FEISHU_BASE}/bitable/v1/apps/{app_token}"
        data = self._request("GET", url)
        return data["data"]["app"].get("name", "")

    def get_table_name(self, app_token: str, table_id: str) -> str:
        """取多维表格的名称（在 app 的 tables 列表里按 table_id 匹配）。"""
        url = f"{FEISHU_BASE}/bitable/v1/apps/{app_token}/tables"
        page = None
        while True:
            params = {"page_size": 100}
            if page:
                params["page_token"] = page
            data = self._request("GET", url, params=params)
            for t in data["data"].get("items", []):
                if t.get("table_id") == table_id:
                    return t.get("name", "")
            if data["data"].get("has_more"):
                page = data["data"]["page_token"]
            else:
                break
        return ""

    def iter_records(self, app_token: str, table_id: str, view_id: str = "", page_size: int = 500):
        """逐条产出记录 dict（含 record_id 和 fields）。"""
        url = f"{FEISHU_BASE}/bitable/v1/apps/{app_token}/tables/{table_id}/records"
        page = None
        while True:
            params = {"page_size": page_size}
            if view_id:
                params["view_id"] = view_id
            if page:
                params["page_token"] = page
            data = self._request("GET", url, params=params)
            for item in data["data"].get("items", []):
                yield item
            if data["data"].get("has_more"):
                page = data["data"]["page_token"]
            else:
                break

    def download_attachment(
        self, file_token: str, table_id: str, field_id: str, record_id: str
    ) -> bytes:
        """下载 Bitable 附件。Bitable 附件必须带 extra 鉴权参数。"""
        url = f"{FEISHU_BASE}/drive/v1/medias/{file_token}/download"
        extra = {
            "bitablePerm": {
                "tableId": table_id,
                "attachments": {field_id: {record_id: [file_token]}},
            }
        }
        params = {"extra": json.dumps(extra, separators=(",", ":"))}
        resp = self._request("GET", url, params=params, stream=True)
        return resp.content


# ----------------------------------------------------------------------------
# TOS 上传封装
# ----------------------------------------------------------------------------
class TosUploader:
    def __init__(self, ak: str, sk: str, endpoint: str, region: str, bucket: str):
        import tos  # 延迟导入，dry-run 时不需要

        self.bucket = bucket
        self.client = tos.TosClientV2(ak, sk, endpoint, region)
        self._tos = tos

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(self.bucket, key)
            return True
        except self._tos.exceptions.TosServerError as e:
            if e.status_code == 404:
                return False
            raise

    def put_bytes(self, key: str, data: bytes, content_type: Optional[str] = None) -> None:
        kwargs = {}
        if content_type:
            kwargs["content_type"] = content_type
        self.client.put_object(self.bucket, key, content=io.BytesIO(data), **kwargs)


# ----------------------------------------------------------------------------
# key 生成（对齐 anno-workbench/server/core/tos.py:54-55）
# ----------------------------------------------------------------------------
def build_prefix(app_token: str, table_id: str, field_id: str, uuid: str) -> str:
    return f"{KEY_NAMESPACE}/{app_token}/{table_id}/{field_id}/{uuid}/"


def build_key(app_token: str, table_id: str, field_id: str, uuid: str, index: int, filename: str) -> str:
    # 文件名里理论上不应含 '/'，做一次保护性替换，避免破坏 key 层级
    safe_name = filename.replace("/", "_").replace("\\", "_")
    return build_prefix(app_token, table_id, field_id, uuid) + f"{index}/{safe_name}"


# ----------------------------------------------------------------------------
# 元信息记录（未来写 MySQL 的一行）
# ----------------------------------------------------------------------------
@dataclass
class AttachmentMeta:
    app_token: str
    table_id: str
    field_id: str
    field_name: str
    record_id: str
    uuid: str
    attachment_index: int
    filename: str
    feishu_file_token: str
    mime_type: str
    size_bytes: int
    sha256: str
    tos_bucket: str
    tos_endpoint: str
    tos_key: str
    uploaded: bool
    dedup_hit: bool
    processed_at: str


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
def pick_uuid(record: dict, fields: dict, uuid_source: str) -> str:
    """决定 key 里的 {uuid} 段。

    - uuid_source == 'record_id': 用飞书系统 record_id。
    - 否则把 uuid_source 当作字段名，取表里那个业务字段(如 UUID 列)的值。
      该列为空时回退到 record_id，并由调用方打印告警（业务 UUID 不该为空）。
    """
    if uuid_source == "record_id":
        return record["record_id"]
    # 文本字段在新版 API 里是富文本数组：[{"text":..,"type":"text"}, ...]
    val = fields.get(uuid_source)
    if isinstance(val, list):
        val = "".join(seg.get("text", "") for seg in val if isinstance(seg, dict))
    val = (str(val).strip() if val is not None else "")
    if not val:
        return record["record_id"]  # 回退，保证 key 不缺段
    return val


def sha256_of(data: bytes) -> str:
    h = hashlib.sha256()
    h.update(data)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser(description="拉取飞书多维表格附件 -> TOS（带 SHA-256 去重元信息）")
    ap.add_argument("--config", default="config.env", help="env 配置文件路径（默认 config.env）")
    ap.add_argument("--app-token", default=os.environ.get("FEISHU_APP_TOKEN", DEFAULT_APP_TOKEN))
    ap.add_argument("--table-id", default=os.environ.get("FEISHU_TABLE_ID", DEFAULT_TABLE_ID))
    ap.add_argument("--view-id", default=os.environ.get("FEISHU_VIEW_ID", ""))
    ap.add_argument(
        "--fields",
        default=os.environ.get("FEISHU_ATTACHMENT_FIELDS", ""),
        help="逗号分隔的附件字段 field_id；留空则自动发现所有 type=17 的附件字段",
    )
    ap.add_argument(
        "--uuid-source",
        default=os.environ.get("UUID_SOURCE", "record_id"),
        help="key 里 {uuid} 段的来源：record_id（默认）或某个字段名",
    )
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少条记录（0=不限）")
    ap.add_argument("--dry-run", action="store_true", help="只下载+算哈希，不上传 TOS")
    ap.add_argument("--out", default="attachments_meta.jsonl", help="元信息输出 JSONL")
    ap.add_argument("--state", default="processed_state.json", help="断点续跑状态文件")
    args = ap.parse_args()

    load_env_file(args.config)

    app_id = os.environ.get("FEISHU_APP_ID")
    app_secret = os.environ.get("FEISHU_APP_SECRET")
    if not app_id or not app_secret:
        sys.exit("缺少 FEISHU_APP_ID / FEISHU_APP_SECRET（放进 config.env 或环境变量）")

    client = FeishuClient(app_id, app_secret)

    # 解析附件字段
    all_fields = client.list_fields(args.app_token, args.table_id)
    id2name = {f["field_id"]: f["field_name"] for f in all_fields}
    name2id = {f["field_name"]: f["field_id"] for f in all_fields}
    if args.fields.strip():
        target_field_ids = [x.strip() for x in args.fields.split(",") if x.strip()]
    else:
        target_field_ids = [f["field_id"] for f in all_fields if f["type"] == ATTACHMENT_FIELD_TYPE]
    if not target_field_ids:
        sys.exit("没有找到任何附件字段（type=17）")
    print("将处理的附件字段：")
    for fid in target_field_ids:
        print(f"  - {fid}  {id2name.get(fid, '?')}")

    # TOS uploader（dry-run 时跳过）
    uploader = None
    tos_bucket = os.environ.get("TOS_BUCKET", "")
    tos_endpoint = os.environ.get("TOS_ENDPOINT", "")
    if not args.dry_run:
        missing = [k for k in ("TOS_ACCESS_KEY", "TOS_SECRET_KEY", "TOS_ENDPOINT", "TOS_REGION", "TOS_BUCKET")
                   if not os.environ.get(k)]
        if missing:
            sys.exit(f"缺少 TOS 配置: {missing}（或加 --dry-run 试跑）")
        uploader = TosUploader(
            os.environ["TOS_ACCESS_KEY"],
            os.environ["TOS_SECRET_KEY"],
            os.environ["TOS_ENDPOINT"],
            os.environ["TOS_REGION"],
            os.environ["TOS_BUCKET"],
        )

    # 断点续跑状态：已处理的 (record_id, field_id, index)
    processed = set()
    if os.path.isfile(args.state):
        try:
            processed = set(tuple(x) for x in json.load(open(args.state, encoding="utf-8")))
        except Exception:
            processed = set()

    # 本地去重索引：(sha256, size) -> 已上传的 tos_key（模拟未来 MySQL 的去重查询）
    dedup_index: Dict[str, str] = {}
    if os.path.isfile(args.out):
        with open(args.out, encoding="utf-8") as f:
            for line in f:
                try:
                    m = json.loads(line)
                    dedup_index[f"{m['sha256']}:{m['size_bytes']}"] = m["tos_key"]
                except Exception:
                    pass

    out_f = open(args.out, "a", encoding="utf-8")
    n_records = n_files = n_uploaded = n_dedup = n_skipped = 0
    t0 = time.time()

    try:
        for record in client.iter_records(args.app_token, args.table_id, args.view_id):
            if args.limit and n_records >= args.limit:
                break
            n_records += 1
            rid = record["record_id"]
            fields = record.get("fields", {})
            uuid = pick_uuid(record, fields, args.uuid_source)

            for fid in target_field_ids:
                fname = id2name.get(fid, fid)
                atts = fields.get(fname)
                if not isinstance(atts, list):
                    continue
                for index, att in enumerate(atts):
                    if not isinstance(att, dict) or "file_token" not in att:
                        continue
                    key_state = (rid, fid, index)
                    if key_state in processed:
                        n_skipped += 1
                        continue

                    n_files += 1
                    filename = att.get("name", att["file_token"])
                    size_hint = att.get("size", 0)
                    mime = att.get("type", "")
                    file_token = att["file_token"]

                    tos_key = build_key(args.app_token, args.table_id, fid, uuid, index, filename)

                    # 下载 + 算哈希
                    try:
                        data = client.download_attachment(file_token, args.table_id, fid, rid)
                    except Exception as e:
                        print(f"  ! 下载失败 rec={rid} field={fid} idx={index} {filename}: {e}")
                        continue
                    digest = sha256_of(data)
                    size = len(data)
                    dkey = f"{digest}:{size}"

                    dedup_hit = dkey in dedup_index
                    uploaded = False
                    if not args.dry_run:
                        if dedup_hit:
                            # 已经有相同内容上传过：跳过物理上传，仅记录映射
                            pass
                        else:
                            if not uploader.exists(tos_key):
                                uploader.put_bytes(tos_key, data, content_type=mime or None)
                            uploaded = True
                    if dedup_hit:
                        n_dedup += 1
                    elif uploaded:
                        n_uploaded += 1

                    meta = AttachmentMeta(
                        app_token=args.app_token,
                        table_id=args.table_id,
                        field_id=fid,
                        field_name=fname,
                        record_id=rid,
                        uuid=uuid,
                        attachment_index=index,
                        filename=filename,
                        feishu_file_token=file_token,
                        mime_type=mime,
                        size_bytes=size,
                        sha256=digest,
                        tos_bucket=tos_bucket,
                        tos_endpoint=tos_endpoint,
                        tos_key=tos_key,
                        uploaded=uploaded,
                        dedup_hit=dedup_hit,
                        processed_at=datetime.now(timezone.utc).isoformat(),
                    )
                    out_f.write(json.dumps(asdict(meta), ensure_ascii=False) + "\n")
                    out_f.flush()

                    dedup_index.setdefault(dkey, tos_key)
                    processed.add(key_state)

                    flag = "DEDUP" if dedup_hit else ("DRY" if args.dry_run else "UP")
                    print(f"  [{flag}] {filename}  {size}B  sha256={digest[:12]}…  -> {tos_key}")

            if n_records % 50 == 0:
                json.dump([list(x) for x in processed], open(args.state, "w", encoding="utf-8"))
                print(f"... 已扫描 {n_records} 条记录, 处理附件 {n_files}, 用时 {time.time()-t0:.0f}s")
    finally:
        out_f.close()
        json.dump([list(x) for x in processed], open(args.state, "w", encoding="utf-8"))

    print("\n==== 完成 ====")
    print(f"扫描记录:   {n_records}")
    print(f"处理附件:   {n_files}")
    print(f"实际上传:   {n_uploaded}")
    print(f"命中去重:   {n_dedup}")
    print(f"断点跳过:   {n_skipped}")
    print(f"元信息输出: {args.out}")
    print(f"用时:       {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
