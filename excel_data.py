"""Excel数据加载模块 - 读取抖音商品指标数据"""

import os
import logging

logger = logging.getLogger(__name__)

try:
    import pandas as pd
    PANDAS_AVAILABLE = True
except ImportError:
    PANDAS_AVAILABLE = False
    logger.warning("pandas 未安装，无法读取Excel文件")


def load_excel_data(file_path, id_column_hint=""):
    """
    读取抖音商品Excel文件，返回按商品ID索引的数据字典。

    Args:
        file_path: Excel文件路径
        id_column_hint: 可选，指定ID列的列名

    Returns:
        dict: {product_id: {column_name: value, ...}}
    """
    if not os.path.exists(file_path):
        logger.warning(f"Excel文件不存在: {file_path}")
        return {}

    if not PANDAS_AVAILABLE:
        logger.error("需要安装pandas才能读取Excel文件")
        return {}

    try:
        df = pd.read_excel(file_path, dtype=str)
        if df.empty:
            logger.warning("Excel文件为空")
            return {}

        # 清理列名
        df.columns = [str(c).strip() for c in df.columns]

        # 自动识别ID列
        id_column = _find_id_column(df, id_column_hint)

        # 检查：如果ID列不是数字ID（如"序号"列），尝试从"商品链接"提取
        import re as _re
        need_extract = True
        if id_column:
            sample = df[id_column].dropna().head(10).astype(str)
            digit_ratio = sum(1 for v in sample if v.strip().isdigit()) / max(len(sample), 1)
            if digit_ratio >= 0.5:
                need_extract = False  # 数字ID列，直接用

        # 尝试从"商品链接"列提取 id=数字
        url_col = None
        if need_extract:
            for col in df.columns:
                if '商品链接' in col or '商品详情' in col:
                    url_col = col
                    break

        if url_col:
            logger.info(f"从 '{url_col}' 列提取抖音商品ID")
            result = {}
            for _, row in df.iterrows():
                url = str(row.get(url_col, ''))
                m = _re.search(r'[?&]id=(\d+)', url)
                pid = m.group(1) if m else ''
                if not pid:
                    continue

                row_data = {}
                for col in df.columns:
                    val = row[col]
                    if pd.isna(val) or val is None:
                        row_data[col] = ''
                    elif isinstance(val, (int, float)):
                        row_data[col] = str(int(val)) if val == int(val) else str(val)
                    else:
                        row_data[col] = str(val).strip()
                result[pid] = row_data

            logger.info(f"链接提取ID: {len(result)} 条")
            return result

        # 常规ID列
        if not id_column:
            logger.warning("无法识别商品ID列，使用第一列")
            id_column = df.columns[0]

        logger.info(f"使用列 '{id_column}' 作为商品ID")
        result = {}
        for _, row in df.iterrows():
            pid = str(row[id_column]).strip()
            if not pid or pid == 'nan':
                continue
            row_data = {}
            for col in df.columns:
                val = row[col]
                if pd.isna(val) or val is None:
                    row_data[col] = ''
                elif isinstance(val, (int, float)):
                    row_data[col] = str(int(val)) if val == int(val) else str(val)
                else:
                    row_data[col] = str(val).strip()
            result[pid] = row_data

        logger.info(f"成功加载 {len(result)} 条")
        return result

    except Exception as e:
        logger.error(f"读取Excel文件失败: {e}")
        return {}


def _find_id_column(df, hint=""):
    """自动识别商品ID列"""
    # 如果提供了提示列名，优先使用
    if hint and hint in df.columns:
        return hint

    # 常见ID列名
    id_keywords = [
        '商品ID', '商品id', 'product_id', 'ProductID',
        'ID', 'id', '产品ID', '产品编号', '商品编号',
        '抖店ID', '抖音ID', 'douyin_id',
    ]

    for col in df.columns:
        if col in id_keywords:
            return col

    # 启发式：找全为数字且长度>=6的列
    for col in df.columns:
        try:
            sample = df[col].dropna().head(20)
            if len(sample) < 3:
                continue
            str_vals = [str(v).strip() for v in sample]
            # 检查大部分值是否为数字
            digit_count = sum(1 for v in str_vals if v.isdigit() and len(v) >= 6)
            if digit_count >= len(str_vals) * 0.7:
                return col
        except Exception:
            continue

    return None


def get_available_columns(file_path):
    """获取Excel文件的所有列名"""
    if not os.path.exists(file_path) or not PANDAS_AVAILABLE:
        return []

    try:
        df = pd.read_excel(file_path, nrows=0)
        return list(df.columns)
    except Exception:
        return []


def peek_excel_data(file_path, n=5):
    """
    预览Excel前n行数据，用于调试ID列匹配问题。
    Returns: {columns: [...], samples: [{col: val, ...}, ...]}
    """
    if not os.path.exists(file_path) or not PANDAS_AVAILABLE:
        return {'columns': [], 'samples': []}

    try:
        df = pd.read_excel(file_path, dtype=str, nrows=n)
        columns = list(df.columns)
        samples = []
        for _, row in df.iterrows():
            row_data = {}
            for col in columns:
                val = row[col]
                if pd.isna(val):
                    row_data[col] = ''
                else:
                    row_data[col] = str(val).strip()
            samples.append(row_data)
        return {'columns': columns, 'samples': samples}
    except Exception as e:
        return {'columns': [], 'samples': [], 'error': str(e)}
