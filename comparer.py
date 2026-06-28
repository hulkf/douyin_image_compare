"""对比引擎 - 协调整个对比流程（支持并发、图片压缩）"""

import os
import json
import time
import logging
import io
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

from scanner import scan_douyin_images, scan_tmall_images
from image_search import AlibabaImageSearch
from excel_data import load_excel_data
from report_builder import generate_report
from db import Database

logger = logging.getLogger(__name__)

try:
    from PIL import Image
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False
    logger.warning("Pillow 未安装，图片压缩功能不可用")


class ComparisonEngine:
    """对比引擎：扫描 → 搜索 → 匹配 → 报表"""

    def __init__(self, config):
        self.config = config
        self.searcher = AlibabaImageSearch(config)
        self._stop_requested = False
        self._progress = self._init_progress()

    def stop(self):
        """请求停止对比（会在当前图片处理完后停下）"""
        self._stop_requested = True
        self._progress['stop_requested'] = True
        logger.info("用户请求停止对比，将在当前图片处理完后暂停")

    def _init_progress(self):
        return {
            'status': 'idle',
            'total': 0,
            'current': 0,
            'message': '',
            'results': [],
            'report_path': '',
            'error_message': '',
            'stop_requested': False,
        }

    @property
    def progress(self):
        return self._progress

    # ------------------------------------------------------------------
    # 图片预处理：对大图进行缩放，减少上传耗时
    # ------------------------------------------------------------------
    def _maybe_resize_image(self, image_path):
        """如果图片尺寸超过限制，缩放后返回 bytes；否则返回原文件 bytes"""
        resize_cfg = self.config['search']
        if not resize_cfg.get('resize_images', False) or not PIL_AVAILABLE:
            with open(image_path, 'rb') as f:
                return f.read()

        max_dim = resize_cfg.get('resize_max_dimension', 800)
        try:
            with Image.open(image_path) as img:
                w, h = img.size
                if w <= max_dim and h <= max_dim:
                    # 不需要缩放
                    with open(image_path, 'rb') as f:
                        return f.read()

                # 按比例缩放到 max_dim
                ratio = max_dim / max(w, h)
                new_w, new_h = int(w * ratio), int(h * ratio)
                img = img.resize((new_w, new_h), Image.LANCZOS)

                buf = io.BytesIO()
                # 根据原格式保存
                fmt = img.format or 'JPEG'
                if fmt.upper() == 'PNG':
                    img.save(buf, format='PNG', optimize=True)
                else:
                    img.save(buf, format='JPEG', quality=85, optimize=True)
                resized_bytes = buf.getvalue()

                old_size = os.path.getsize(image_path)
                logger.info(
                    f"[压缩] {os.path.basename(image_path)} "
                    f"{w}x{h} → {new_w}x{new_h} "
                    f"{old_size//1024}KB → {len(resized_bytes)//1024}KB"
                )
                return resized_bytes
        except Exception as e:
            logger.warning(f"图片压缩失败 {image_path}: {e}")
            with open(image_path, 'rb') as f:
                return f.read()

    # ------------------------------------------------------------------
    # 搜索单张图片（带预处理）
    # ------------------------------------------------------------------
    def _search_single_image(self, img_path, num):
        """搜索单张图片，自动应用压缩预处理"""
        if self._stop_requested:
            return None

        image_bytes = self._maybe_resize_image(img_path)
        if image_bytes is None:
            return None

        return self.searcher.search_by_image_bytes(
            img_path, image_bytes, num=num
        )

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    def run(self):
        """执行完整的对比流程"""
        self._progress = self._init_progress()
        self._progress['status'] = 'running'

        try:
            # ----- 1. 扫描抖音图片 -----
            self._update("扫描抖音图片目录...")
            douyin_images = scan_douyin_images(self.config['paths']['douyin_images_dir'])
            if not douyin_images:
                self._finish_error("抖音图片目录为空或不存在，请检查路径配置")
                return []

            # ----- 2. 扫描天猫图片目录 -----
            self._update("扫描天猫图片目录...")
            tmall_images = scan_tmall_images(self.config['paths']['tmall_images_dir'])
            logger.info(f"天猫侧共 {len(tmall_images)} 个商品")

            # ----- 3. 加载Excel指标数据 -----
            self._update("加载抖音Excel商品指标...")
            excel_path = self.config['excel'].get('file_path', '')
            excel_data = {}
            if excel_path and os.path.exists(excel_path):
                excel_data = load_excel_data(excel_path, self.config['excel'].get('id_column', ''))
                logger.info(f"Excel数据加载完成，共 {len(excel_data)} 条")
            else:
                logger.warning(f"Excel文件不存在或未配置: {excel_path}")

            # ----- 4. 对每个抖音款式进行以图搜图 -----
            all_image_count = sum(len(imgs) for imgs in douyin_images.values())
            self._progress['total'] = all_image_count
            processed = 0
            all_results = []

            search_cfg = self.config['search']
            threshold = search_cfg.get('similarity_threshold', 0.6)
            max_concurrency = search_cfg.get('max_concurrency', 5)
            delay = search_cfg.get('delay_between_requests', 0.1)
            num_results = search_cfg.get('max_results_per_image', 10)

            douyin_items = list(douyin_images.items())

            for idx, (douyin_id, image_list) in enumerate(douyin_items):
                if self._stop_requested:
                    self._progress['message'] = (
                        f"⏸ 用户暂停 — 已处理 {processed}/{all_image_count} 张图片, "
                        f"{idx}/{len(douyin_items)} 个款式"
                    )
                    self._progress['stop_requested'] = True
                    break

                product_matches = {}

                # -- 策略：分批并发搜索（所有图片都参与对比）--
                for batch_start in range(0, len(image_list), max_concurrency):
                    if self._stop_requested:
                        break

                    batch = image_list[batch_start:batch_start + max_concurrency]

                    # 并发搜索本批图片（可中断，每0.5秒检查一次暂停标记）
                    executor = ThreadPoolExecutor(max_workers=len(batch))
                    try:
                        future_map = {}
                        for img_path in batch:
                            fut = executor.submit(
                                self._search_single_image,
                                img_path,
                                num_results
                            )
                            future_map[fut] = img_path

                        pending = set(future_map.keys())
                        while pending and not self._stop_requested:
                            done, pending = wait(
                                pending, timeout=0.5,
                                return_when=FIRST_COMPLETED
                            )
                            for future in done:
                                img_path = future_map[future]
                                processed += 1

                                self._update(
                                    f"[{processed}/{all_image_count}] "
                                    f"搜索 {douyin_id} - {os.path.basename(img_path)}",
                                    current=processed
                                )

                                try:
                                    matches = future.result()
                                except Exception as e:
                                    logger.error(f"搜索出错 {img_path}: {e}")
                                    continue

                                if matches is None:
                                    continue

                                for match in matches:
                                    pid = match['product_id']
                                    s = match['score']
                                    if pid not in product_matches:
                                        product_matches[pid] = {
                                            'product_id': pid,
                                            'max_score': 0.0,
                                            'matched_images': [],
                                            'tmall_local_images': tmall_images.get(pid, []),
                                        }
                                    product_matches[pid]['max_score'] = max(
                                        product_matches[pid]['max_score'], s
                                    )
                                    product_matches[pid]['matched_images'].append({
                                        'douyin_image': img_path,
                                        'score': s,
                                        'pic_name': match.get('pic_name', ''),
                                    })

                        # 如果已暂停，取消剩余任务，不等待它们完成
                        if self._stop_requested:
                            for fut in pending:
                                fut.cancel()
                    finally:
                        executor.shutdown(wait=False)

                    # 请求间隔（压缩后的短延迟）
                    if delay > 0:
                        time.sleep(delay)

                # 整理本款结果
                sorted_matches = sorted(
                    product_matches.values(),
                    key=lambda x: x['max_score'],
                    reverse=True
                )

                result = {
                    'douyin_id': douyin_id,
                    'douyin_images': image_list,
                    'douyin_metrics': excel_data.get(douyin_id, {}),
                    'matches': sorted_matches,
                    'best_match': sorted_matches[0] if sorted_matches else None,
                    'has_high_similarity': (
                        sorted_matches[0]['max_score'] >= threshold
                        if sorted_matches else False
                    ),
                }
                all_results.append(result)

            # ----- 5. 保存结果 -----
            is_stopped = self._stop_requested
            self._update("保存对比结果...")
            self._save_results(all_results)
            self._progress['results'] = all_results

            # ----- 6. 生成HTML报告（可中断）-----
            # 重置停止标记，让 generate_report 期间仍可响应新的停止请求
            self._stop_requested = False
            self._update("生成HTML对比报告...")
            report_path = generate_report(
                all_results, self.config,
                stop_check=lambda: self._stop_requested
            )
            self._progress['report_path'] = report_path

            matched_count = sum(1 for r in all_results if r['has_high_similarity'])

            if is_stopped:
                msg = (
                    f"⏸ 已暂停！基于 {len(all_results)} 个款式生成报告，"
                    f"高相似度 {matched_count} 个"
                )
                self._update(msg)
                self._progress['status'] = 'stopped'
                logger.info(f"对比暂停：{len(all_results)} 个款式, 高相似度 {matched_count} 个")
            else:
                msg = (
                    f"✅ 完成！{len(all_results)} 个款式, "
                    f"高相似度 {matched_count} 个"
                )
                self._update(msg)
                self._progress['status'] = 'completed'
                logger.info(f"对比完成：{len(all_results)} 个款式, 高相似度 {matched_count} 个")
            return all_results

        except Exception as e:
            logger.exception("对比流程异常")
            self._finish_error(str(e))
            return []

    def _check_external_stop(self):
        """从磁盘读取外部停止标记"""
        if self._stop_requested:
            return
        stop_flag = os.path.join(
            self.config['paths'].get('results_output_dir', RESULTS_DIR),
            'stop_flag.txt'
        )
        if os.path.exists(stop_flag):
            self._stop_requested = True
            os.remove(stop_flag)
            logger.info("检测到磁盘停止标记")

    def _update(self, message, current=None):
        """更新进度"""
        self._progress['message'] = message
        if current is not None:
            self._progress['current'] = current
        self._sync_progress()

    def _finish_error(self, msg):
        """标记为错误状态"""
        self._progress['status'] = 'error'
        self._progress['message'] = f"❌ {msg}"
        self._progress['error_message'] = msg
        self._sync_progress()

    def _sync_progress(self):
        """将进度写到磁盘"""
        results_dir = self.config['paths'].get('results_output_dir', RESULTS_DIR)
        os.makedirs(results_dir, exist_ok=True)
        try:
            with open(os.path.join(results_dir, 'current_progress.json'), 'w', encoding='utf-8') as f:
                json.dump(self._progress, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _save_results(self, results):
        """保存详细结果到JSON文件"""
        results_dir = self.config['paths'].get('results_output_dir', RESULTS_DIR)
        os.makedirs(results_dir, exist_ok=True)
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        filepath = os.path.join(results_dir, f'results_{timestamp}.json')
        with open(filepath, 'w', encoding='utf-8') as f:
            json.dump({
                'timestamp': timestamp,
                'config_snapshot': {
                    'aliyun': {k: v for k, v in self.config.get('aliyun', {}).items()
                               if k != 'access_key_secret'},
                    'paths': self.config.get('paths', {}),
                    'excel': {k: v for k, v in self.config.get('excel', {}).items()},
                    'search': {k: v for k, v in self.config.get('search', {}).items()
                               if k in ('similarity_threshold', 'max_results_per_image',
                                        'max_concurrency', 'enable_early_skip',
                                        'resize_images', 'resize_max_dimension')},
                },
                'summary': {
                    'total': len(results),
                    'matched': sum(1 for r in results if r['has_high_similarity']),
                    'partial': sum(1 for r in results if r['matches'] and not r['has_high_similarity']),
                    'no_match': sum(1 for r in results if not r['matches']),
                },
                'results': results,
            }, f, ensure_ascii=False, indent=2, default=str)
        return filepath


# 全局进度文件路径
RESULTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'results')
