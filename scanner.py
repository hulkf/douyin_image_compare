"""图片扫描模块 - 扫描本地抖音/天猫图片目录"""

import os
import re
from pathlib import Path

# 支持的图片格式
SUPPORTED_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif'}

# 文件名模式：纯数字ID 或 ID_序号
FILENAME_PATTERN = re.compile(r'^(\d+)(?:_\d+)?$')


def scan_douyin_images(directory):
    """
    递归扫描抖音图片目录，按抖店ID分组。

    文件名命名逻辑：
      - 纯数字：12345.jpg       → douyin_id = "12345"
      - 数字_序号：12345_1.jpg  → douyin_id = "12345"

    Args:
        directory: 抖音图片目录路径

    Returns:
        dict: {douyin_id: [完整图片路径, ...]}
    """
    result = {}
    directory = Path(directory)

    if not directory.exists():
        print(f"[错误] 抖音图片目录不存在: {directory}")
        return result

    for file_path in sorted(directory.rglob('*')):
        if not file_path.is_file():
            continue
        if file_path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue

        stem = file_path.stem  # 不含扩展名的文件名
        match = FILENAME_PATTERN.match(stem)
        if match:
            douyin_id = match.group(1)
        else:
            # 文件名不匹配（如"主图_2.png"），尝试从目录结构提取商品ID
            # 目录结构: test001/<商品ID>/主图/主图_2.png
            # 需要往上找两级目录
            douyin_id = None
            # 先检查直接父目录
            parent_name = file_path.parent.name
            if parent_name.isdigit():
                douyin_id = parent_name
            else:
                # 再检查祖父目录
                grandparent_name = file_path.parent.parent.name
                if grandparent_name.isdigit():
                    douyin_id = grandparent_name
            if douyin_id is None:
                print(f"[跳过] 文件名不符合命名规范: {file_path.name}")
                continue

        if douyin_id not in result:
            result[douyin_id] = []
        result[douyin_id].append(str(file_path.resolve()))

    print(f"[扫描完成] 找到 {len(result)} 个抖音款式，共 {sum(len(v) for v in result.values())} 张图片")
    return result


def scan_tmall_images(directory):
    """
    扫描天猫图片目录，按商品ID（文件夹名）分组。

    目录结构：
      D:/JR_data/Tmall_spu_image/
        ├── 商品ID_1/
        │   ├── 主图1.jpg
        │   └── 主图2.jpg
        └── 商品ID_2/
            └── ...

    Args:
        directory: 天猫图片目录路径

    Returns:
        dict: {product_id: [完整图片路径, ...]}
    """
    result = {}
    directory = Path(directory)

    if not directory.exists():
        print(f"[错误] 天猫图片目录不存在: {directory}")
        return result

    for folder in sorted(directory.iterdir()):
        if not folder.is_dir():
            continue

        product_id = folder.name
        images = []

        # 递归搜索商品文件夹内的所有图片（可能包含 主图/ 等子目录）
        for file_path in sorted(folder.rglob('*')):
            if not file_path.is_file():
                continue
            if file_path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            images.append(str(file_path.resolve()))

        if images:
            result[product_id] = images

    print(f"[扫描完成] 找到 {len(result)} 个天猫商品款式")
    return result


def extract_douyin_id_from_filename(filename):
    """从文件名中提取抖音ID"""
    stem = Path(filename).stem
    match = FILENAME_PATTERN.match(stem)
    if match:
        return match.group(1)
    return None
