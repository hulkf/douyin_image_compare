"""
SQLite 数据库层 - 对比结果存储与高性能查询。

为 douyin_image_compare 项目提供：
  - 关系型表结构存储对比结果
  - 带索引的筛选/排序/分页查询
  - 从现有 JSON 文件批量导入

用法（命令行导入）：
  python db.py                          # 导入 results/ 下所有 JSON
  python db.py --run 20260603_012022    # 只导入指定 run

Web 层调用：
  from db import Database
  db = Database()
  products = db.query_products(run_id="20260603_012022", page=1, page_size=50, min_score=0.8)
  stats = db.get_stats(run_id="20260603_012022")
"""

import os
import re
import json
import sqlite3
import logging
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# ── 数据库路径 ──────────────────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'comparison.db')


# ── 建表 DDL ────────────────────────────────────────────────────────
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS comparison_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT    UNIQUE NOT NULL,          -- 如 20260603_012022
    imported_at TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
    started_at  TEXT,
    total       INTEGER NOT NULL DEFAULT 0,
    matched     INTEGER NOT NULL DEFAULT 0,
    partial     INTEGER NOT NULL DEFAULT 0,
    no_match    INTEGER NOT NULL DEFAULT 0,
    config_json TEXT                              -- 配置快照
);

CREATE TABLE IF NOT EXISTS products (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id              TEXT    NOT NULL REFERENCES comparison_runs(run_id),
    douyin_id           TEXT    NOT NULL,          -- 抖音商品ID
    image_count         INTEGER NOT NULL DEFAULT 0,
    image_paths_json    TEXT,                      -- JSON: [完整路径, ...]
    -- 指标字段（从 Excel 提取，用于筛选）
    product_name        TEXT,                      -- 商品名
    shop_name           TEXT,                      -- 关联店铺
    brand_name          TEXT,                      -- 品牌名称
    sales_amount        REAL,                      -- 销售额
    sales_count         INTEGER,                   -- 销量
    video_count         INTEGER,                   -- 带货视频数
    daren_count         INTEGER,                   -- 带货达人数
    rank                INTEGER,                   -- 排名
    rating              REAL,                      -- 评分 / 好评率
    commission_rate     REAL,                      -- 佣金率
    -- 匹配摘要
    has_high_similarity INTEGER NOT NULL DEFAULT 0,  -- 布尔
    best_match_score    REAL    NOT NULL DEFAULT 0,  -- 最高相似度
    best_tmall_id       TEXT,                        -- 最佳匹配天猫ID
    -- 原始指标 JSON（保留所有 Excel 列）
    raw_metrics_json    TEXT,
    -- 原始 matches 数组保留为 JSON，用于生成完整报告
    matches_json        TEXT,
    -- 约束
    UNIQUE(run_id, douyin_id)
);

CREATE INDEX IF NOT EXISTS idx_prod_run     ON products(run_id);
CREATE INDEX IF NOT EXISTS idx_prod_score   ON products(run_id, best_match_score DESC);
CREATE INDEX IF NOT EXISTS idx_prod_shop    ON products(run_id, shop_name);
CREATE INDEX IF NOT EXISTS idx_prod_video   ON products(run_id, video_count);
CREATE INDEX IF NOT EXISTS idx_prod_daren   ON products(run_id, daren_count);
CREATE INDEX IF NOT EXISTS idx_prod_rank    ON products(run_id, rank);
CREATE INDEX IF NOT EXISTS idx_prod_rating  ON products(run_id, rating);

-- 全文搜索虚表（商品名 / 店铺 / 品牌 / 天猫ID）
CREATE VIRTUAL TABLE IF NOT EXISTS products_fts USING fts5(
    product_name,
    shop_name,
    brand_name,
    douyin_id,
    best_tmall_id,
    content='products',
    content_rowid='id'
);

-- 触发器：保持 FTS 索引与 products 表同步
CREATE TRIGGER IF NOT EXISTS products_ai AFTER INSERT ON products BEGIN
    INSERT INTO products_fts(rowid, product_name, shop_name, brand_name, douyin_id, best_tmall_id)
    VALUES (new.id, new.product_name, new.shop_name, new.brand_name, new.douyin_id, new.best_tmall_id);
END;

CREATE TRIGGER IF NOT EXISTS products_ad AFTER DELETE ON products BEGIN
    INSERT INTO products_fts(products_fts, rowid, product_name, shop_name, brand_name, douyin_id, best_tmall_id)
    VALUES ('delete', old.id, old.product_name, old.shop_name, old.brand_name, old.douyin_id, old.best_tmall_id);
END;

CREATE TRIGGER IF NOT EXISTS products_au AFTER UPDATE ON products BEGIN
    INSERT INTO products_fts(products_fts, rowid, product_name, shop_name, brand_name, douyin_id, best_tmall_id)
    VALUES ('delete', old.id, old.product_name, old.shop_name, old.brand_name, old.douyin_id, old.best_tmall_id);
    INSERT INTO products_fts(rowid, product_name, shop_name, brand_name, douyin_id, best_tmall_id)
    VALUES (new.id, new.product_name, new.shop_name, new.brand_name, new.douyin_id, new.best_tmall_id);
END;
"""


# ── 工具函数 ────────────────────────────────────────────────────────
def _parse_metrics(metrics_dict):
    """从 douyin_metrics dict 中提取常用字段 + 原样保留 JSON。"""
    if not metrics_dict:
        return {}, {}

    extracted = {}
    # 字段名映射：中文列名 → DB 字段
    FIELD_MAP = [
        ('商品',        'product_name'),
        ('关联店铺',    'shop_name'),
        ('品牌名称',    'brand_name'),
        ('销售额',      'sales_amount'),
        ('销量',        'sales_count'),
        ('带货视频',    'video_count'),
        ('带货达人',    'daren_count'),
        ('排名',        'rank'),
        ('评分',        'rating'),
        ('好评率',      'rating'),
        ('佣金率',      'commission_rate'),
    ]
    for ch_key, db_key in FIELD_MAP:
        val = metrics_dict.get(ch_key)
        if val is None or val == '' or str(val).lower() == 'nan':
            continue
        try:
            if db_key in ('sales_amount', 'rating', 'commission_rate'):
                extracted[db_key] = float(str(val).replace(',', ''))
            elif db_key in ('sales_count', 'video_count', 'daren_count', 'rank'):
                extracted[db_key] = int(float(str(val).replace(',', '')))
            else:
                extracted[db_key] = str(val).strip()
        except (ValueError, TypeError):
            extracted[db_key] = str(val).strip()

    return extracted, metrics_dict


def _detect_chinese_field(metrics_dict, english_key, chinese_candidates):
    """在 metrics dict 中查找中文字段的值（兼容编码问题）。"""
    # 先精确匹配中文名
    for candidate in chinese_candidates:
        if candidate in metrics_dict:
            val = metrics_dict[candidate]
            if val is not None and str(val).strip() not in ('', 'nan'):
                return val
    return None


def _parse_metrics_v2(metrics_dict):
    """
    改进版 metrics 解析：兼容中文列名 + 编码乱码情况。
    通过已知的英文逻辑列名，匹配 metrics 中的实际 key。
    """
    if not metrics_dict:
        return {}, {}

    extracted = {}

    # 中文关键词 → DB 字段
    KEYWORD_MAP = {
        'product_name':     ['商品', '产品', '产品名称', '商品名称', '标题'],
        'shop_name':        ['店铺', '关联店铺', '店铺名称', '商家', '店铺名'],
        'brand_name':       ['品牌', '品牌名称', '商标'],
        'sales_amount':     ['销售额', '销售金额', 'GMV', '交易额', '成交额'],
        'sales_count':      ['销量', '销售量', '销售数量', '成交数量'],
        'video_count':      ['视频', '带货视频', '关联视频', '视频数'],
        'daren_count':      ['达人', '带货达人', '关联达人', '达人数', '主播'],
        'rank':             ['排名', '排行', '名次', '序号', '顺序'],
        'rating':           ['评分', '好评率', '评价', '分数', '评级', '好评'],
        'commission_rate':  ['佣金', '佣金率', '佣金比例', '提成'],
    }

    for db_key, chinese_keywords in KEYWORD_MAP.items():
        val = _detect_chinese_field(metrics_dict, db_key, chinese_keywords)
        if val is None:
            continue
        try:
            if db_key in ('sales_amount', 'rating', 'commission_rate'):
                extracted[db_key] = float(str(val).replace(',', '').replace('¥', '').replace('￥', ''))
            elif db_key in ('sales_count', 'video_count', 'daren_count', 'rank'):
                extracted[db_key] = int(float(str(val).replace(',', '')))
            else:
                extracted[db_key] = str(val).strip()
        except (ValueError, TypeError):
            extracted[db_key] = str(val).strip()

    return extracted, metrics_dict


class Database:
    """SQLite 数据库操作封装。"""

    def __init__(self, db_path=None):
        self.db_path = db_path or DB_PATH
        self._ensure_schema()

    # ── 连接管理 ──────────────────────────────────────────────────
    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")       # 写并发性能
        conn.execute("PRAGMA synchronous=NORMAL")       # 安全的异步
        conn.execute("PRAGMA cache_size=-8000")         # 8 MB 缓存
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    def _ensure_schema(self):
        """创建表结构（幂等）。"""
        conn = self._connect()
        try:
            conn.executescript(SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()

    def rebuild_fts_index(self):
        """重建 FTS 全文搜索索引（schema 变更后需要调用）。"""
        conn = self._connect()
        try:
            # 清空并重建 FTS 索引
            conn.execute("INSERT INTO products_fts(products_fts) VALUES('rebuild')")
            conn.commit()
            logger.info('FTS 索引已重建')
        finally:
            conn.close()

    # ── 导入 ──────────────────────────────────────────────────────
    def import_json_file(self, json_path, run_id=None):
        """
        将单个 JSON 结果文件导入 SQLite。

        Args:
            json_path: JSON 文件路径
            run_id: 可指定 run_id，默认从文件名提取
        Returns:
            (run_id, product_count) 或 (None, 0) 失败
        """
        if not os.path.exists(json_path):
            logger.error(f'文件不存在: {json_path}')
            return None, 0

        # 自动提取 run_id
        if not run_id:
            basename = os.path.basename(json_path)
            m = re.search(r'results_(\d{8}_\d{6})', basename)
            run_id = m.group(1) if m else basename.replace('.json', '')

        # 读取 JSON
        try:
            with open(json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            logger.error(f'解析 JSON 失败 {json_path}: {e}')
            return None, 0

        results = data.get('results', [])
        if not results:
            logger.warning(f'无 results 数据: {json_path}')
            return None, 0

        summary = data.get('summary', {})
        config_json = json.dumps(data.get('config_snapshot', {}), ensure_ascii=False)
        timestamp = data.get('timestamp', run_id)

        conn = self._connect()
        try:
            # 1) 插入 runs
            conn.execute("""
                INSERT OR REPLACE INTO comparison_runs
                    (run_id, started_at, total, matched, partial, no_match, config_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                run_id, timestamp,
                summary.get('total', len(results)),
                summary.get('matched', 0),
                summary.get('partial', 0),
                summary.get('no_match', 0),
                config_json,
            ))

            # 2) 插入 products（批量）
            batch = []
            for r in results:
                douyin_id = r.get('douyin_id', '')
                douyin_images = r.get('douyin_images', [])
                has_high = 1 if r.get('has_high_similarity') else 0
                matches = r.get('matches', [])
                best = matches[0] if matches else None
                best_score = round(best.get('max_score', 0), 4) if best else 0
                best_tmall = best.get('product_id', '') if best else ''

                # 解析指标
                metrics = r.get('douyin_metrics', {})
                ext, raw_metrics = _parse_metrics_v2(metrics)

                batch.append((
                    run_id, douyin_id,
                    len(douyin_images),
                    json.dumps(douyin_images, ensure_ascii=False),
                    ext.get('product_name', ''),
                    ext.get('shop_name', ''),
                    ext.get('brand_name', ''),
                    ext.get('sales_amount'),
                    ext.get('sales_count'),
                    ext.get('video_count'),
                    ext.get('daren_count'),
                    ext.get('rank'),
                    ext.get('rating'),
                    ext.get('commission_rate'),
                    has_high, best_score, best_tmall,
                    json.dumps(raw_metrics, ensure_ascii=False) if raw_metrics else '{}',
                    json.dumps(matches, ensure_ascii=False),
                ))

            conn.executemany("""
                INSERT OR REPLACE INTO products
                    (run_id, douyin_id, image_count, image_paths_json,
                     product_name, shop_name, brand_name,
                     sales_amount, sales_count, video_count, daren_count,
                     rank, rating, commission_rate,
                     has_high_similarity, best_match_score, best_tmall_id,
                     raw_metrics_json, matches_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, batch)

            conn.commit()
            logger.info(f'导入成功 [{run_id}]: {len(batch)} 个商品')
            return run_id, len(batch)

        except Exception as e:
            conn.rollback()
            logger.exception(f'导入失败 [{run_id}]: {e}')
            return None, 0
        finally:
            conn.close()

    def import_all_json(self, results_dir=None):
        """导入 results/ 目录下所有 results_*.json。"""
        if results_dir is None:
            results_dir = os.path.join(BASE_DIR, 'results')

        if not os.path.isdir(results_dir):
            logger.error(f'目录不存在: {results_dir}')
            return []

        imported = []
        for fname in sorted(os.listdir(results_dir)):
            if fname.startswith('results_') and fname.endswith('.json'):
                fpath = os.path.join(results_dir, fname)
                # 跳过 current_progress.json
                if 'current_progress' in fname:
                    continue
                run_id, count = self.import_json_file(fpath)
                if run_id:
                    imported.append((run_id, count, fpath))
        return imported

    # ── 查询：运行列表 ────────────────────────────────────────────
    def list_runs(self):
        """列出所有已导入的对比运行。"""
        conn = self._connect()
        try:
            rows = conn.execute("""
                SELECT run_id, imported_at, started_at,
                       total, matched, partial, no_match
                FROM comparison_runs
                ORDER BY id DESC
            """).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ── 查询：统计 ────────────────────────────────────────────────
    def get_stats(self, run_id):
        """获取指定 run 的统计摘要。"""
        conn = self._connect()
        try:
            run = conn.execute("""
                SELECT total, matched, partial, no_match, config_json
                FROM comparison_runs WHERE run_id = ?
            """, (run_id,)).fetchone()

            if not run:
                return None

            run = dict(run)

            # 额外统计：有指标数据的商品数
            with_metrics = conn.execute("""
                SELECT COUNT(*) FROM products
                WHERE run_id = ? AND raw_metrics_json IS NOT NULL
                  AND raw_metrics_json != '{}'
            """, (run_id,)).fetchone()[0]

            # 相似度分布
            dist = conn.execute("""
                SELECT
                    SUM(CASE WHEN best_match_score >= 0.9 THEN 1 ELSE 0 END) AS s90,
                    SUM(CASE WHEN best_match_score >= 0.8 AND best_match_score < 0.9 THEN 1 ELSE 0 END) AS s80,
                    SUM(CASE WHEN best_match_score >= 0.7 AND best_match_score < 0.8 THEN 1 ELSE 0 END) AS s70,
                    SUM(CASE WHEN best_match_score > 0 AND best_match_score < 0.7 THEN 1 ELSE 0 END) AS s_below70,
                    SUM(CASE WHEN best_match_score = 0 THEN 1 ELSE 0 END) AS s0
                FROM products WHERE run_id = ?
            """, (run_id,)).fetchone()

            run['with_metrics'] = with_metrics
            run['score_dist'] = dict(dist) if dist else {}
            return run

        finally:
            conn.close()

    # ── 核心：分页查询 ────────────────────────────────────────────
    def query_products(self, run_id, page=1, page_size=50,
                       min_score=None, max_score=None,
                       match_type=None,         # 'matched' | 'partial' | 'none' | None
                       shop_name=None,
                       search=None,             # 全文搜索
                       min_video=None, max_video=None,
                       min_daren=None, max_daren=None,
                       min_rank=None, max_rank=None,
                       sort_by='best_match_score',
                       sort_order='desc'):
        """
        分页查询商品列表。

        Args:
            run_id: 运行 ID
            page: 页码（从 1 开始）
            page_size: 每页条数
            min_score / max_score: 相似度范围 0~1
            match_type: matched(>=阈值) / partial(有匹配但低于阈值) / none(无匹配)
            shop_name: 店铺名称模糊匹配
            search: 全文搜索（商品名/店铺/品牌/ID）
            min_video/max_video: 带货视频数范围
            min_daren/max_daren: 带货达人数范围
            min_rank/max_rank: 排名范围
            sort_by: 排序字段
            sort_order: asc / desc

        Returns:
            dict: {total, page, page_size, total_pages, products: [...]}
        """
        # 安全排序字段
        ALLOWED_SORT = {
            'best_match_score', 'sales_amount', 'sales_count',
            'video_count', 'daren_count', 'rank', 'rating',
            'product_name', 'shop_name',
        }
        if sort_by not in ALLOWED_SORT:
            sort_by = 'best_match_score'
        if sort_order not in ('asc', 'desc'):
            sort_order = 'desc'
        safe_order = f'{sort_by} {sort_order}'

        # 安全偏移
        page = max(1, page)
        page_size = min(200, max(1, page_size))
        offset = (page - 1) * page_size

        # 构建 WHERE
        conditions = ['run_id = ?']
        params = [run_id]

        if min_score is not None:
            conditions.append('best_match_score >= ?')
            params.append(float(min_score))
        if max_score is not None:
            conditions.append('best_match_score <= ?')
            params.append(float(max_score))

        if match_type == 'matched':
            conditions.append('has_high_similarity = 1')
        elif match_type == 'partial':
            conditions.append('has_high_similarity = 0 AND best_match_score > 0')
        elif match_type == 'none':
            conditions.append('best_match_score = 0')

        if shop_name:
            conditions.append('shop_name LIKE ?')
            params.append(f'%{shop_name}%')

        if min_video is not None:
            conditions.append('video_count >= ?')
            params.append(int(min_video))
        if max_video is not None:
            conditions.append('video_count <= ?')
            params.append(int(max_video))

        if min_daren is not None:
            conditions.append('daren_count >= ?')
            params.append(int(min_daren))
        if max_daren is not None:
            conditions.append('daren_count <= ?')
            params.append(int(max_daren))

        if min_rank is not None and min_rank > 0:
            conditions.append('rank > 0 AND rank <= ?')
            params.append(int(min_rank))
        if max_rank is not None:
            conditions.append('rank <= ?')
            params.append(int(max_rank))

        # 全文搜索
        use_fts = False
        if search and search.strip():
            # 同时搜索 FTS 索引 + 直接匹配 best_tmall_id
            search_clean = re.sub(r'[^\w一-鿿]', ' ', search.strip())
            conditions.append(
                '(products.id IN (SELECT rowid FROM products_fts WHERE products_fts MATCH ?) '
                'OR best_tmall_id LIKE ?)'
            )
            params.append(f'"{search_clean}"')
            params.append(f'%{search.strip()}%')
            use_fts = True

        where_clause = ' AND '.join(conditions)

        conn = self._connect()
        try:
            # 总数
            count_sql = f'SELECT COUNT(*) FROM products WHERE {where_clause}'
            total = conn.execute(count_sql, params).fetchone()[0]

            # 分页数据
            data_sql = f"""
                SELECT id, douyin_id, image_count, image_paths_json,
                       product_name, shop_name, brand_name,
                       sales_amount, sales_count, video_count, daren_count,
                       rank, rating, commission_rate,
                       has_high_similarity, best_match_score, best_tmall_id,
                       raw_metrics_json, matches_json
                FROM products
                WHERE {where_clause}
                ORDER BY {safe_order}
                LIMIT ? OFFSET ?
            """
            rows = conn.execute(data_sql, params + [page_size, offset]).fetchall()

            products = []
            for r in rows:
                p = dict(r)
                # 反序列化 JSON
                for jf in ('image_paths_json', 'raw_metrics_json', 'matches_json'):
                    if p.get(jf):
                        try:
                            p[jf.replace('_json', '')] = json.loads(p[jf])
                        except (json.JSONDecodeError, TypeError):
                            p[jf.replace('_json', '')] = {}
                    else:
                        p[jf.replace('_json', '')] = {}
                    del p[jf]

                # 取第一张图片 URL（用于展示）
                images = p.get('image_paths', [])
                p['first_image'] = images[0] if images else ''
                p['image_url'] = _local_to_url(p['first_image']) if p['first_image'] else ''

                # 最佳匹配天猫图
                matches = p.get('matches', [])
                if matches:
                    p['tmall_images'] = matches[0].get('tmall_local_images', [])
                    p['tmall_first_image'] = p['tmall_images'][0] if p['tmall_images'] else ''
                    p['tmall_image_url'] = _local_to_url(p['tmall_first_image']) if p['tmall_first_image'] else ''
                else:
                    p['tmall_images'] = []
                    p['tmall_first_image'] = ''
                    p['tmall_image_url'] = ''

                products.append(p)

            total_pages = max(1, (total + page_size - 1) // page_size)

            return {
                'total': total,
                'page': page,
                'page_size': page_size,
                'total_pages': total_pages,
                'has_next': page < total_pages,
                'has_prev': page > 1,
                'products': products,
            }

        finally:
            conn.close()

    # ── 查询：匹配了指定天猫ID的所有抖音商品 ──────────────────────────
    def query_products_by_tmall(self, run_id, tmall_id):
        """
        查找所有匹配了指定天猫商品 ID 的抖音商品（"查看所有相似抖音款"）。
        只查最佳匹配（matches_json[0]）指向该天猫ID的商品，与旧报告逻辑一致。

        Returns:
            list[dict]: 每个 dict 包含 douyin_id, image_count, best_match_score,
                       product_name, shop_name, brand_name, image_url 等
        """
        if not tmall_id:
            return []

        conn = self._connect()
        try:
            # best_tmall_id 就是最佳匹配（matches[0]）的 product_id
            rows = conn.execute("""
                SELECT p.id, p.douyin_id, p.image_count, p.image_paths_json,
                       p.product_name, p.shop_name, p.brand_name,
                       p.has_high_similarity, p.best_match_score, p.best_tmall_id,
                       p.raw_metrics_json, p.matches_json
                FROM products p
                WHERE p.run_id = ? AND p.best_tmall_id = ?
                ORDER BY p.best_match_score DESC
            """, (run_id, tmall_id))

            products = []
            for r in rows:
                r = dict(r)
                for jf in ('image_paths_json', 'raw_metrics_json', 'matches_json'):
                    if r.get(jf):
                        try:
                            r[jf.replace('_json', '')] = json.loads(r[jf])
                        except (json.JSONDecodeError, TypeError):
                            r[jf.replace('_json', '')] = {}
                    else:
                        r[jf.replace('_json', '')] = {}
                    del r[jf]

                images = r.get('image_paths', [])
                r['first_image'] = images[0] if images else ''
                r['image_url'] = _local_to_url(r['first_image']) if r['first_image'] else ''

                # 从 matches_json 中找出该 tmall_id 对应的匹配信息
                matches = r.get('matches', [])
                for m in matches:
                    if str(m.get('product_id', '')) == str(tmall_id):
                        r['matched_score'] = round(m.get('max_score', 0), 4)
                        tmall_imgs = m.get('tmall_local_images', [])
                        r['tmall_images'] = tmall_imgs
                        r['tmall_image_url'] = _local_to_url(tmall_imgs[0]) if tmall_imgs else ''
                        # 找出该匹配中得分最高的抖音图
                        matched_imgs = m.get('matched_images', [])
                        if matched_imgs:
                            sorted_imgs = sorted(matched_imgs, key=lambda x: -x.get('score', 0))
                            r['matched_douyin_image'] = sorted_imgs[0].get('douyin_image', '')
                        break

                products.append(r)

            return products
        finally:
            conn.close()

    # ── 导出为旧格式 ──────────────────────────────────────────────
    def export_run_json(self, run_id):
        """从 SQLite 重建 JSON 格式（用于兼容旧版报告生成）。"""
        conn = self._connect()
        try:
            run = conn.execute(
                "SELECT * FROM comparison_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if not run:
                return None

            rows = conn.execute(
                "SELECT * FROM products WHERE run_id = ? ORDER BY best_match_score DESC",
                (run_id,)
            ).fetchall()

            results = []
            for r in rows:
                r = dict(r)
                results.append({
                    'douyin_id': r['douyin_id'],
                    'douyin_images': json.loads(r['image_paths_json'] or '[]'),
                    'douyin_metrics': json.loads(r['raw_metrics_json'] or '{}'),
                    'has_high_similarity': bool(r['has_high_similarity']),
                    'matches': json.loads(r['matches_json'] or '[]'),
                    'best_match': json.loads(r['matches_json'] or '[]')[0]
                        if r['matches_json'] and json.loads(r['matches_json']) else None,
                })

            return {
                'timestamp': run['started_at'] or run['imported_at'],
                'config_snapshot': json.loads(run['config_json'] or '{}'),
                'summary': {
                    'total': run['total'],
                    'matched': run['matched'],
                    'partial': run['partial'],
                    'no_match': run['no_match'],
                },
                'results': results,
            }
        finally:
            conn.close()


# ── 工具：本地路径转 URL ──────────────────────────────────────────
def _local_to_url(file_path):
    import urllib.parse
    return f'/serve_img/?path={urllib.parse.quote(file_path)}'


# ── 命令行入口 ──────────────────────────────────────────────────────
def main():
    import argparse

    parser = argparse.ArgumentParser(description='导入对比结果到 SQLite')
    parser.add_argument('--run', help='只导入指定 run_id 的 JSON')
    parser.add_argument('--file', help='导入指定 JSON 文件')
    parser.add_argument('--list', action='store_true', help='列出已导入的 runs')
    parser.add_argument('--recreate', action='store_true', help='重建数据库（清空所有数据）')
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(message)s',
    )

    db = Database()

    if args.recreate:
        if os.path.exists(db.db_path):
            os.remove(db.db_path)
            print(f'已删除旧数据库: {db.db_path}')
        db = Database()
        print('数据库已重建')

    if args.list:
        runs = db.list_runs()
        if runs:
            print(f'\n已导入 {len(runs)} 个对比运行:\n')
            print(f'{"Run ID":<20} {"商品数":<8} {"高匹配":<8} {"低匹配":<8} {"无匹配":<8}')
            print('-' * 60)
            for r in runs:
                print(f'{r["run_id"]:<20} {r["total"]:<8} {r["matched"]:<8} {r["partial"]:<8} {r["no_match"]:<8}')
        else:
            print('数据库为空，还没有导入任何数据。')
        return

    if args.file:
        run_id, count = db.import_json_file(args.file, args.run)
        if run_id:
            print(f'✅ 导入成功: {run_id} ({count} 个商品)')
        else:
            print('❌ 导入失败')
        return

    if args.run:
        results_dir = os.path.join(BASE_DIR, 'results')
        fname = f'results_{args.run}.json'
        fpath = os.path.join(results_dir, fname)
        if not os.path.exists(fpath):
            print(f'❌ 文件不存在: {fpath}')
            return
        run_id, count = db.import_json_file(fpath)
        if run_id:
            print(f'✅ 导入成功: {run_id} ({count} 个商品)')
        return

    # 默认：导入全部
    print('正在扫描 results/ 目录...')
    imported = db.import_all_json()
    if imported:
        print(f'\n导入完成: {len(imported)} 个文件\n')
        print(f'{"Run ID":<20} {"商品数":<8} {"文件":<30}')
        print('-' * 60)
        for run_id, count, fpath in imported:
            fname = os.path.basename(fpath)
            print(f'{run_id:<20} {count:<8} {fname:<30}')
    else:
        print('没有找到可导入的 JSON 文件。')

    # 列表
    runs = db.list_runs()
    if runs:
        print(f'\n数据库中共 {len(runs)} 个对比运行:')
        for r in runs:
            print(f'  [{r["run_id"]}] {r["total"]} 款, {r["matched"]} 高匹配')


if __name__ == '__main__':
    main()
