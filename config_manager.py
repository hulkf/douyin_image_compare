"""配置管理模块 - 读取/保存 config.json"""

import json
import os

# 项目根目录
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(PROJECT_DIR, 'config.json')
REPORTS_DIR = os.path.join(PROJECT_DIR, 'reports')
RESULTS_DIR = os.path.join(PROJECT_DIR, 'results')

DEFAULT_CONFIG = {
    "aliyun": {
        "access_key_id": "YOUR_ACCESS_KEY_ID",
        "access_key_secret": "YOUR_ACCESS_KEY_SECRET",
        "instance_name": "jrspuimage",
        "region": "cn-shenzhen",
        "endpoint": "imagesearch.cn-shenzhen.aliyuncs.com"
    },
    "paths": {
        "tmall_images_dir": r"D:\JR_data\Tmall_spu_image",
        "douyin_images_dir": r"D:\JR_data\test001",
        "report_output_dir": REPORTS_DIR,
        "results_output_dir": RESULTS_DIR
    },
    "excel": {
        "file_path": r"D:\C_Mirror\Downloads\2026-05-25-2026-05-31抖音商品榜周榜_服饰内衣_内衣裤袜_内裤_女士内裤_女三角内裤_视频带货.xlsx",
        "id_column": "",
        "metrics_columns": []
    },
    "search": {
        "similarity_threshold": 0.6,
        "max_results_per_image": 10,
        "delay_between_requests": 0.1,
        "max_concurrency": 8,
        "resize_images": True,
        "resize_max_dimension": 800,
        "supported_formats": [".jpg", ".jpeg", ".png", ".webp", ".bmp"]
    },
    "product_urls": {
        "tmall_template": "https://detail.tmall.com/item.htm?id={product_id}",
        "douyin_template": "https://haohuo.jinritemai.com/ecommerce/trade/detail/index.html?id={product_id}&origin_type=604"
    }
}


def load_config():
    """读取配置文件，不存在则返回默认配置"""
    config = json.loads(json.dumps(DEFAULT_CONFIG))  # 深拷贝
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                saved = json.load(f)
            # 递归合并
            _deep_merge(config, saved)
        except (json.JSONDecodeError, IOError) as e:
            print(f"[警告] 配置文件读取失败 ({e})，使用默认配置")
    return config


def save_config(config):
    """保存配置文件"""
    os.makedirs(PROJECT_DIR, exist_ok=True)
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
    return True


def get_default_config():
    """获取默认配置"""
    return json.loads(json.dumps(DEFAULT_CONFIG))


def _deep_merge(base, override):
    """递归合并字典"""
    for key, value in override.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
