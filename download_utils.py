"""
报告下载工具 - 处理图片嵌入(base64)、ZIP打包、PDF生成

提供三种下载格式：
- HTML (自包含): 图片缩放到显示尺寸后嵌入为 base64 data URI，写入临时文件后返回
- PDF: 使用 Playwright 将自包含 HTML 渲染为 PDF
- ZIP: HTML + 原图文件打包（图片按原名存放）

对于大量图片的报告，建议使用 ZIP 格式。
"""

import os
import re
import io
import json
import base64
import tempfile
import zipfile
import logging
import urllib.parse
import threading
from pathlib import Path

from PIL import Image

logger = logging.getLogger(__name__)

MIME_MAP = {
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    '.png': 'image/png', '.webp': 'image/webp',
    '.bmp': 'image/bmp', '.gif': 'image/gif',
    '.jfif': 'image/jpeg',
}

EMBED_MAX_DIMENSION = 340   # 嵌入时最大边长
EMBED_JPEG_QUALITY = 85     # JPEG 压缩质量
MAX_EMBED_IMAGES = 100      # 最多嵌入多少张图片（超过则截断 + 占位图）
MAX_EMBED_MB = 30           # 嵌入总量上限，超过此值截断图片
MAX_EMBED_OUTPUT_FILE_MB = 20  # 生成的自包含HTML最大体积，超过此值浏览器可能崩溃
MAX_ZIP_IMAGES = 50000      # ZIP 最多打包图片数（实际受磁盘空间限制）
MAX_ZIP_SIZE_MB = 3500        # ZIP 最大体积（MB），约等于剩余磁盘空间减 1GB 缓冲
MIN_DISK_FREE_MB = 500        # 磁盘至少保留的剩余空间（MB）

# 占位图：用于替换未嵌入的图片（极小 SVG）
PLACEHOLDER_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="340" height="340">'
    '<rect width="340" height="340" fill="#f7fafc"/>'
    '<text x="170" y="165" text-anchor="middle" fill="#a0aec0" font-size="28">🖼</text>'
    '<text x="170" y="195" text-anchor="middle" fill="#a0aec0" font-size="13">图片未嵌入</text>'
    '</svg>'
).encode('utf-8')
PLACEHOLDER_DATA_URI = 'data:image/svg+xml;base64,' + base64.b64encode(PLACEHOLDER_SVG).decode('ascii')


def _resize_image(file_path):
    """读取图片并缩放到指定尺寸，返回 (优化后的bytes, mime)"""
    ext = os.path.splitext(file_path)[1].lower()
    try:
        with Image.open(file_path) as img:
            # RGBA/P → RGB
            if img.mode in ('RGBA', 'P'):
                bg = Image.new('RGB', img.size, (255, 255, 255))
                mask = img.split()[-1] if img.mode == 'RGBA' else None
                bg.paste(img, mask=mask)
                img = bg
            elif img.mode != 'RGB':
                img = img.convert('RGB')

            w, h = img.size
            if w > EMBED_MAX_DIMENSION or h > EMBED_MAX_DIMENSION:
                ratio = EMBED_MAX_DIMENSION / max(w, h)
                img = img.resize((int(w * ratio), int(h * ratio)), Image.LANCZOS)

            buf = io.BytesIO()
            img.save(buf, format='JPEG', quality=EMBED_JPEG_QUALITY, optimize=True)
            return buf.getvalue(), 'image/jpeg'
    except Exception as e:
        logger.warning('处理图片失败 %s: %s', file_path, e)
        with open(file_path, 'rb') as f:
            raw = f.read()
        mime = MIME_MAP.get(ext, 'image/jpeg')
        return raw, mime


# ---------------------------------------------------------------------------
#  构造 data URI 并写入临时文件
# ---------------------------------------------------------------------------
def _build_data_uri_cache(html_content, resize=True):
    """
    扫描 HTML，构建 {path: data_uri} 缓存。
    受 MAX_EMBED_IMAGES 限制，超过的图片将被跳过。
    返回 (cache_dict, matches_list, total_mb, truncated)
    """
    pattern = re.compile(r'/serve_img/\?path=([^"\'&\s)]+)')
    matches = list(pattern.finditer(html_content))

    unique_paths = set()
    for m in matches:
        unique_paths.add(urllib.parse.unquote(m.group(1)))

    cache = {}
    total_bytes = 0
    processed = 0
    truncated = False

    for file_path in sorted(unique_paths):
        if processed >= MAX_EMBED_IMAGES:
            truncated = True
            cache[file_path] = None  # 不嵌入，保留原始URL
            continue

        if os.path.exists(file_path):
            try:
                if resize:
                    raw, mime = _resize_image(file_path)
                else:
                    with open(file_path, 'rb') as fp:
                        raw = fp.read()
                    mime = MIME_MAP.get(os.path.splitext(file_path)[1].lower(), 'image/jpeg')
                b64 = base64.b64encode(raw).decode('ascii')
                data_uri = f'data:{mime};base64,{b64}'
                cache[file_path] = data_uri
                total_bytes += len(data_uri)
                processed += 1
            except Exception as e:
                logger.warning('嵌入失败 %s: %s', file_path, e)
                cache[file_path] = None
        else:
            cache[file_path] = None

    total_mb = total_bytes / 1024 / 1024
    logger.info('嵌入缓存: %d/%d 张图片 (独特), 共 %.1f MB%s',
                processed, len(unique_paths), total_mb,
                ' (已截断)' if truncated else '')
    return cache, matches, total_mb, truncated


def _write_embedded_html(source_html, output_path, cache, matches):
    """将替换后的 HTML 写入文件。未嵌入的图片替换为占位图。"""
    with open(output_path, 'w', encoding='utf-8') as out:
        last_end = 0
        for m in matches:
            out.write(source_html[last_end:m.start()])
            file_path = urllib.parse.unquote(m.group(1))
            data_uri = cache.get(file_path)
            if data_uri:
                out.write(data_uri)
            else:
                # 未嵌入的图片 → 占位图（而非保留失效的 /serve_img/ URL）
                out.write(PLACEHOLDER_DATA_URI)
            last_end = m.end()
        # 写入剩余文本
        out.write(source_html[last_end:])


# ---------------------------------------------------------------------------
#  自包含 HTML 下载（写临时文件，返回路径）
# ---------------------------------------------------------------------------
def create_self_contained_html(report_path):
    """
    生成自包含 HTML 文件（图片缩放到 340px 后嵌入 base64）。
    返回 (临时文件路径, 图片数, 总MB, 是否截断)
    """
    _clean_stale_temp_files('report_embed_')

    with open(report_path, 'r', encoding='utf-8') as f:
        html = f.read()

    cache, matches, total_mb, truncated = _build_data_uri_cache(html, resize=True)
    img_count = sum(1 for v in cache.values() if v is not None)

    # 如果截断了，在报告顶部加一条提示
    if truncated:
        total_unique = len(set(urllib.parse.unquote(m.group(1)) for m in matches))
        notice = '''
        <div style="background:#fff3cd;border:1px solid #ffeeba;color:#856404;
                    padding:12px 20px;border-radius:8px;margin-bottom:16px;
                    font-size:14px;display:flex;align-items:center;gap:8px;">
            <span style="font-size:20px;">⚡</span>
            <span>
                <strong>提示：</strong>报告图片较多（共{}张），
                下载版仅嵌入了前 {} 张最重要的图片，
                其余图片以占位图显示。
                如需完整图片，请使用页面顶部的 <strong>ZIP下载</strong> 功能。
            </span>
        </div>
        '''.format(total_unique, MAX_EMBED_IMAGES)
        # 在 header 后插入
        html = html.replace('</div>\n\n    <!-- 筛选 -->', notice + '\n\n    <!-- 筛选 -->', 1)

    # 如果输出文件可能偏大，再加一条大小提示
    # 估算：每个嵌入图片 ~25KB, 共 MAX_EMBED_IMAGES 张
    est_size_mb = round(MAX_EMBED_IMAGES * 0.025 + 3)  # 图片 + HTML结构
    if est_size_mb > 10:
        size_notice = f'''
        <div style="background:#e2e8f0;border:1px solid #cbd5e0;color:#4a5568;
                    padding:8px 16px;border-radius:8px;margin-bottom:16px;
                    font-size:13px;display:flex;align-items:center;gap:8px;">
            <span>📦</span>
            <span>下载文件约 <strong>{est_size_mb} MB</strong>，打开时请耐心等待。
            如果浏览器崩溃，请改用 <strong>ZIP下载</strong>。</span>
        </div>
        '''
        html = html.replace('</div>\n\n    <!-- 筛选 -->', size_notice + '\n\n    <!-- 筛选 -->', 1)

    # 写入临时文件
    fd, tmp_path = tempfile.mkstemp(suffix='.html', prefix='report_embed_')
    os.close(fd)
    _write_embedded_html(html, tmp_path, cache, matches)

    # 检查输出文件大小，超过限制则发出警告
    out_size_mb = os.path.getsize(tmp_path) / 1024 / 1024
    if out_size_mb > MAX_EMBED_OUTPUT_FILE_MB:
        logger.warning('自包含HTML体积 %.0f MB 超过安全限制 %d MB，建议改用ZIP下载',
                       out_size_mb, MAX_EMBED_OUTPUT_FILE_MB)

    # 延时清理
    threading.Timer(60, lambda: os.unlink(tmp_path)).start()

    logger.info('自包含HTML: %d 张图片, %.0f MB%s, 输出文件 %.0f MB → %s',
                img_count, total_mb, ' (截断)' if truncated else '', out_size_mb, tmp_path)
    return tmp_path, img_count, total_mb, truncated


# ---------------------------------------------------------------------------
#  ZIP 打包（写临时文件，返回路径）
# ---------------------------------------------------------------------------
def _clean_stale_temp_files(prefix='report_'):
    """清理上次残留的临时文件，防止磁盘被占满"""
    temp_dir = tempfile.gettempdir()
    for fname in os.listdir(temp_dir):
        if fname.startswith(prefix):
            fpath = os.path.join(temp_dir, fname)
            try:
                os.unlink(fpath)
            except Exception:
                pass


def create_report_zip(report_path):
    """
    将报告 + detail 子页面 + 所有引用图片打包为 ZIP（原图）。
    返回 (临时ZIP路径, 建议文件名, 图片数, 总MB)
    """
    _clean_stale_temp_files('report_zip_')

    report_dir = os.path.dirname(report_path)
    report_filename = os.path.basename(report_path)
    report_name_noext = os.path.splitext(report_filename)[0]

    with open(report_path, 'r', encoding='utf-8') as f:
        html = f.read()

    # 收集所有引用图片
    pattern = re.compile(r'/serve_img/\?path=([^"\'&\s)]+)')
    image_paths = set()
    for m in pattern.finditer(html):
        p = urllib.parse.unquote(m.group(1))
        if os.path.exists(p):
            image_paths.add(os.path.normpath(p))

    # 收集 detail 页面
    detail_dir = os.path.join(report_dir, 'detail')
    detail_pages = {}
    if os.path.isdir(detail_dir):
        prefix = f'detail_{report_name_noext}_'
        for fname in os.listdir(detail_dir):
            if fname.startswith(prefix) and fname.endswith('.html'):
                fpath = os.path.join(detail_dir, fname)
                with open(fpath, 'r', encoding='utf-8') as f:
                    detail_html = f.read()
                for m in pattern.finditer(detail_html):
                    p = urllib.parse.unquote(m.group(1))
                    if os.path.exists(p):
                        image_paths.add(os.path.normpath(p))
                detail_pages[f'detail/{fname}'] = detail_html

    # 按文件大小排序，优先打包较小的图片（总量受限时能装更多）
    img_list = sorted(image_paths, key=lambda p: os.path.getsize(p))
    total_unique = len(img_list)

    # 检查磁盘空间
    def _get_free_mb():
        try:
            import shutil
            total, used, free = shutil.disk_usage(tempfile.gettempdir())
            return free / 1024 / 1024
        except Exception:
            return float('inf')

    free_mb = _get_free_mb()
    if free_mb < MIN_DISK_FREE_MB:
        logger.error('磁盘空间不足：仅剩 %.0f MB，需要至少 %d MB', free_mb, MIN_DISK_FREE_MB)
        raise OSError(f'磁盘空间不足（仅剩 {free_mb:.0f} MB），无法打包ZIP')

    # 动态计算 ZIP 大小上限：不超过可用空间的 80%
    dynamic_max_mb = min(MAX_ZIP_SIZE_MB, int(free_mb * 0.8))
    logger.info('ZIP打包: %d 张图片, 可用磁盘 %.0f MB, 动态上限 %.0f MB',
                total_unique, free_mb, dynamic_max_mb)

    # 打包
    fd, zip_path = tempfile.mkstemp(suffix='.zip', prefix='report_zip_')
    os.close(fd)

    images_arc_dir = 'images'
    total_size = 0
    img_count = 0

    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for img_path in img_list:
            img_name = os.path.basename(img_path)
            img_size = os.path.getsize(img_path)
            # 检查大小限制
            if total_size + img_size > dynamic_max_mb * 1024 * 1024:
                logger.warning('ZIP体积已达动态上限 %.0f MB（磁盘空间不足），停止添加图片（已打包 %d/%d 张）',
                               dynamic_max_mb, img_count, total_unique)
                break
            zf.write(img_path, f'{images_arc_dir}/{img_name}')
            total_size += img_size
            img_count += 1

        # 替换 HTML 中的 URL 为相对路径
        added_images = img_list[:img_count]
        for img_path in added_images:
            url = f'/serve_img/?path={urllib.parse.quote(img_path)}'
            rel = f'./{images_arc_dir}/{os.path.basename(img_path)}'
            html = html.replace(url, rel)

        # 如果截断了，加提示
        if img_count < total_unique:
            html = html.replace(
                '</head>',
                f'<style>.zip-warn{{background:#fff3cd;border:1px solid #ffeeba;color:#856404;padding:12px 20px;border-radius:8px;margin-bottom:16px;font-size:14px;}}</style>\n</head>', 1
            )
            notice = f'<div class="zip-warn">⚠️ 报告图片较多（共{total_unique}张），ZIP 仅打包了前 {img_count} 张。如需完整图片请查看原始报告。</div>'
            html = html.replace('<div class="stats-row">', notice + '\n<div class="stats-row">', 1)

        zf.writestr(report_filename, html)

        # 写入 detail 页面
        for arc_name, detail_html in detail_pages.items():
            for img_path in added_images:
                url = f'/serve_img/?path={urllib.parse.quote(img_path)}'
                rel = f'./{images_arc_dir}/{os.path.basename(img_path)}'
                detail_html = detail_html.replace(url, rel)
            zf.writestr(arc_name, detail_html)

    total_mb = total_size / 1024 / 1024
    logger.info('ZIP打包: %d/%d 张图片, %.0f MB, %d 个详情页%s',
                img_count, total_unique, total_mb, len(detail_pages),
                ' (已截断)' if img_count < total_unique else '')

    # 延时清理
    threading.Timer(120, lambda: os.unlink(zip_path)).start()

    return zip_path, f'{report_name_noext}.zip', img_count, total_mb


# ---------------------------------------------------------------------------
#  PDF 转换
# ---------------------------------------------------------------------------
def convert_report_to_pdf(report_path, server_base_url, timeout_ms=180000):
    """
    通过访问 Flask 服务器上的报告页面来生成 PDF。
    图片由 Flask 的 /serve_img/ 服务提供，无需嵌入 HTML。

    Args:
        report_path: 报告文件本地路径
        server_base_url: Flask 服务的基础 URL（如 http://127.0.0.1:5000）
        timeout_ms: 超时毫秒数

    Returns:
        PDF bytes
    """
    import urllib.parse

    report_filename = os.path.basename(report_path)
    report_url = f'{server_base_url}/report/{urllib.parse.quote(report_filename)}'

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise ImportError('Playwright 未安装')

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={'width': 1280, 'height': 900},
            device_scale_factor=2,
            # 允许访问本地地址
            bypass_csp=True,
        )
        page = context.new_page()
        page.set_default_timeout(timeout_ms)

        # 导航到报告页面（图片由 Flask 提供）
        page.goto(report_url, wait_until='networkidle', timeout=timeout_ms)

        # 等待所有图片加载完成
        page.wait_for_load_state('networkidle', timeout=timeout_ms)

        # 注入打印样式
        page.add_style_tag(content="""
            @media print {
                body { padding-top: 0 !important; }
                #downloadToolbar { display: none !important; }
                .product-card { page-break-inside: avoid; }
                .product-card .card-header { page-break-after: avoid; }
                .compare-section { page-break-inside: avoid; }
            }
            @page { margin: 15mm 12mm; }
        """)

        page.wait_for_timeout(2000)

        pdf_bytes = page.pdf(
            format='A4', landscape=False, print_background=True,
            margin={'top': '12mm', 'bottom': '12mm', 'left': '10mm', 'right': '10mm'},
        )
        browser.close()

    logger.info('PDF生成: %d bytes (from %s)', len(pdf_bytes), report_filename)
    return pdf_bytes
