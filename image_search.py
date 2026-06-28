"""阿里云图像搜索API模块 - 使用 aliyun-python-sdk-imagesearch"""

import base64
import json
import os
import time
import logging
import struct
import zlib

logger = logging.getLogger(__name__)

# 尝试导入阿里云SDK（旧版，更稳定）
try:
    from aliyunsdkcore.client import AcsClient
    from aliyunsdkimagesearch.request.v20190325 import SearchImageRequest
    SDK_AVAILABLE = True
except ImportError as e:
    SDK_AVAILABLE = False
    logger.warning(f"阿里云图像搜索SDK导入失败: {e}")
    logger.warning("请执行: pip install aliyun-python-sdk-imagesearch")


class AlibabaImageSearch:
    """阿里云图像搜索API封装（基于 aliyun-python-sdk-imagesearch）"""

    def __init__(self, config):
        self.config = config
        self.client = None
        if SDK_AVAILABLE:
            self.client = self._create_client()
        else:
            logger.error("SDK未安装，无法创建客户端")

    def _create_client(self):
        """创建旧版 AcsClient"""
        aliyun_cfg = self.config.get('aliyun', {})
        ak_id = aliyun_cfg.get('access_key_id', '')
        ak_secret = aliyun_cfg.get('access_key_secret', '')
        region = aliyun_cfg.get('region', 'cn-shanghai')

        if not ak_id or not ak_secret:
            logger.error("阿里云AccessKey未配置")
            return None

        client = AcsClient(
            ak_id, ak_secret, region,
            timeout=20,           # 20秒总超时，防止卡死
            connect_timeout=10,   # 10秒连接超时
        )
        return client

    def _do_search(self, pic_b64, num):
        """执行搜索请求的通用方法"""
        instance_name = self.config.get('aliyun', {}).get('instance_name', '')
        if not instance_name:
            logger.error("阿里云图像搜索实例名称未配置")
            return []

        request = SearchImageRequest.SearchImageRequest()
        request.set_InstanceName(instance_name)
        request.set_PicContent(pic_b64)
        request.set_Num(num)

        response_bytes = self.client.do_action_with_exception(request)
        response = json.loads(response_bytes)

        results = []
        if response.get('Auctions'):
            for auction in response['Auctions']:
                results.append({
                    'product_id': auction.get('ProductId', ''),
                    'pic_name': auction.get('PicName', ''),
                    'score': auction.get('Score', 0.0),
                })
            results.sort(key=lambda x: x['score'], reverse=True)
        return results

    def search_by_image(self, image_path, num=10):
        """
        以图搜图：读取本地图片文件并搜索。

        Args:
            image_path: 本地图片路径
            num: 返回结果数量

        Returns:
            list[dict]: [{product_id, pic_name, score}, ...]
        """
        if not self.client:
            logger.error("阿里云客户端未初始化")
            return []

        if not os.path.exists(image_path):
            logger.error(f"图片文件不存在: {image_path}")
            return []

        try:
            with open(image_path, 'rb') as f:
                image_bytes = f.read()
            pic_b64 = base64.b64encode(image_bytes).decode('utf-8')

            results = self._do_search(pic_b64, num)
            logger.info(f"[以图搜图] {os.path.basename(image_path)} → 找到 {len(results)} 个匹配")
            return results

        except Exception as e:
            error_msg = str(e)
            logger.error(f"图片搜索失败 [{os.path.basename(image_path)}]: {error_msg}")
            return []

    def search_by_image_bytes(self, image_path, image_bytes, num=10):
        """
        以图搜图：使用已读入内存的图片字节进行搜索。
        供 ComparerEngine 在预处理（缩放）后直接调用，避免重复读盘。

        Args:
            image_path: 仅用于日志显示的路径
            image_bytes: 图片的原始字节（可能已被压缩）
            num: 返回结果数量

        Returns:
            list[dict]: [{product_id, pic_name, score}, ...]
        """
        if not self.client:
            logger.error("阿里云客户端未初始化")
            return []

        try:
            pic_b64 = base64.b64encode(image_bytes).decode('utf-8')
            results = self._do_search(pic_b64, num)
            logger.info(f"[以图搜图] {os.path.basename(image_path)} → 找到 {len(results)} 个匹配")
            return results

        except Exception as e:
            error_msg = str(e)
            logger.error(f"图片搜索失败 [{os.path.basename(image_path)}]: {error_msg}")
            return []

    def test_connection(self):
        """
        测试阿里云连接是否正常。

        Returns:
            (bool, str): (是否成功, 消息)
        """
        if not SDK_AVAILABLE:
            return False, "阿里云SDK未安装"

        if not self.client:
            return False, "客户端创建失败，请检查AccessKey配置"

        instance_name = self.config.get('aliyun', {}).get('instance_name', '')
        if not instance_name:
            return False, "请先填写实例名称(InstanceName)"

        try:
            def create_test_png(size=100):
                width, height = size, size
                raw_data = b''
                for y in range(height):
                    raw_data += b'\x00'
                    for x in range(width):
                        raw_data += b'\xff\x00\x00\xff'

                def chunk(chunk_type, data):
                    c = chunk_type + data
                    crc = struct.pack('>I', zlib.crc32(c) & 0xffffffff)
                    return struct.pack('>I', len(data)) + c + crc

                ihdr = struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0)
                idat_data = zlib.compress(raw_data)
                return (b'\x89PNG\r\n\x1a\n'
                        + chunk(b'IHDR', ihdr)
                        + chunk(b'IDAT', idat_data)
                        + chunk(b'IEND', b''))

            test_bytes = create_test_png(100)
            pic_b64 = base64.b64encode(test_bytes).decode('utf-8')

            request = SearchImageRequest.SearchImageRequest()
            request.set_InstanceName(instance_name)
            request.set_PicContent(pic_b64)
            request.set_Num(1)

            self.client.do_action_with_exception(request)
            return True, "连接成功"

        except Exception as e:
            err = str(e)
            if 'InvalidAccessKeyId' in err or 'SignatureDoesNotMatch' in err:
                return False, "AccessKey验证失败，请检查密钥"
            elif 'InstanceNotFound' in err or 'not exist' in err:
                return False, f"实例 '{instance_name}' 不存在，请检查实例名称"
            else:
                return False, f"连接失败: {err[:200]}"
