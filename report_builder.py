"""HTML报告生成模块 - 展示对比结果"""

import os
import json
import base64
from datetime import datetime
from pathlib import Path


def _load_excel_data(config):
    """从配置加载Excel数据"""
    try:
        from excel_data import load_excel_data
        excel_path = config.get('excel', {}).get('file_path', '')
        if excel_path and os.path.exists(excel_path):
            return load_excel_data(excel_path, config.get('excel', {}).get('id_column', ''))
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"加载Excel数据失败: {e}")
    return {}


def _merge_excel_metrics(results, excel_data):
    """将Excel数据合并到结果中"""
    if not excel_data:
        return results
    
    for r in results:
        douyin_id = r.get('douyin_id', '')
        if douyin_id and not r.get('douyin_metrics'):
            r['douyin_metrics'] = excel_data.get(douyin_id, {})
    return results


def _reload_tmall_images(results, config):
    """重新加载天猫图片路径到匹配结果中"""
    try:
        from scanner import scan_tmall_images
        tmall_dir = config.get('paths', {}).get('tmall_images_dir', '')
        if not tmall_dir or not os.path.exists(tmall_dir):
            return results
        
        tmall_images = scan_tmall_images(tmall_dir)
        
        for r in results:
            matches = r.get('matches', [])
            for m in matches:
                if not m.get('tmall_local_images'):
                    product_id = m.get('product_id', '')
                    if product_id in tmall_images:
                        m['tmall_local_images'] = tmall_images[product_id]
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"重新加载天猫图片失败: {e}")
    return results


def generate_report(results, config, stop_check=None, progress_callback=None):
    """
    生成HTML格式的对比报告。

    Args:
        results: 对比结果列表
        config: 配置字典
        stop_check: 可选，返回True时提前停止
        progress_callback: 可选，callback(current, total, message)

    Returns:
        str: 报告文件的完整路径
    """
    from config_manager import REPORTS_DIR

    os.makedirs(REPORTS_DIR, exist_ok=True)
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    report_file = os.path.join(REPORTS_DIR, f'report_{timestamp}.html')

    # 加载Excel数据并合并到结果中
    excel_data = _load_excel_data(config)
    if excel_data:
        results = _merge_excel_metrics(results, excel_data)
    
    # 重新加载天猫图片路径（处理结果文件生成后新增的天猫图片）
    results = _reload_tmall_images(results, config)
    
    # 调试：检查3824263013897208174的天猫图片
    for r in results:
        if r.get('douyin_id') == '3824263013897208174':
            matches = r.get('matches', [])
            if matches:
                import logging
                logging.getLogger(__name__).info(f"Debug: 3824263013897208174 first match tmall_local_images: {matches[0].get('tmall_local_images', [])[:2]}")
            break

    # 统计数据
    total = len(results)
    matched = sum(1 for r in results if r.get('has_high_similarity'))
    partial = sum(1 for r in results if r.get('matches') and not r.get('has_high_similarity'))
    no_match = sum(1 for r in results if not r.get('matches'))

    # URL模板
    url_tpl = config.get('product_urls', {})
    tmall_url_tpl = url_tpl.get('tmall_template', 'https://detail.tmall.com/item.htm?id={product_id}')
    douyin_url_tpl = url_tpl.get('douyin_template', 'https://www.douyin.com/product/{product_id}')

    # 构建Tmall→Douyin反向映射（只取每个抖音款的最佳匹配）
    tmall_to_douyin = {}
    for result in results:
        matches = result.get('matches', [])
        if not matches:
            continue
        best_match = matches[0]  # 已按 max_score 降序
        tmall_id = best_match['product_id']
        if tmall_id not in tmall_to_douyin:
            tmall_to_douyin[tmall_id] = []
        existing_ids = [e['douyin_id'] for e in tmall_to_douyin[tmall_id]]
        if result['douyin_id'] not in existing_ids:
            tmall_to_douyin[tmall_id].append({
                'douyin_id': result['douyin_id'],
                'douyin_images': result.get('douyin_images', []),
                'douyin_metrics': result.get('douyin_metrics', {}),
                'match': best_match
            })

    # 构建详情页文件映射（先算好文件名，卡片按钮要用）
    report_dir = os.path.dirname(report_file)
    report_basename = os.path.splitext(os.path.basename(report_file))[0]
    detail_file_map = {}
    for tmall_id in tmall_to_douyin:
        detail_file_map[tmall_id] = f'detail/detail_{report_basename}_{tmall_id}.html'

    # 按最佳匹配分数降序预排序，保证初始顺序固定
    def _best_score(r):
        ms = r.get('matches', [])
        return round(ms[0].get('max_score', -1.0), 2) if ms else -1.0
    results_sorted = sorted(results, key=_best_score, reverse=True)

    # 构建所有商品卡片（可中断）
    total_cards = len(results_sorted)
    product_cards_html = ''
    for idx, result in enumerate(results_sorted):
        if stop_check and idx % 10 == 0 and stop_check():
            break
        if progress_callback:
            progress_callback(idx, total_cards, f'正在生成商品卡片 {idx+1}/{total_cards}...')
        product_cards_html += _build_product_card(
            result, idx, config,
            tmall_url_tpl, douyin_url_tpl,
            tmall_to_douyin, detail_file_map
        )

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>抖音 vs 天猫 款式对比报告</title>
<style>
* {{ margin: 0; padding: 0; box-sizing: border-box; }}
body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
                 "Microsoft YaHei", sans-serif;
    background: #f0f2f5; color: #333; line-height: 1.6;
}}
.container {{ max-width: 1400px; margin: 0 auto; padding: 20px; }}

/* 头部 */
.header {{
    background: linear-gradient(135deg, #1a1a2e 0%, #16213e 50%, #0f3460 100%);
    color: #fff; padding: 30px; border-radius: 12px; margin-bottom: 24px;
}}
.header h1 {{ font-size: 24px; margin-bottom: 8px; }}
.header .subtitle {{ color: #a0aec0; font-size: 14px; }}
.header .timestamp {{ color: #718096; font-size: 12px; margin-top: 4px; }}

/* 统计卡片 */
.stats-row {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-bottom: 24px; }}
.stat-card {{
    background: #fff; border-radius: 10px; padding: 20px; text-align: center;
    box-shadow: 0 1px 3px rgba(0,0,0,0.08);
}}
.stat-card .number {{ font-size: 32px; font-weight: 700; }}
.stat-card .label {{ font-size: 13px; color: #718096; margin-top: 4px; }}
.stat-card.total .number {{ color: #4299e1; }}
.stat-card.matched .number {{ color: #48bb78; }}
.stat-card.partial .number {{ color: #ecc94b; }}
.stat-card.none .number {{ color: #fc8181; }}

/* 筛选栏 */
.filter-bar {{
    background: #fff; border-radius: 10px; padding: 12px 20px; margin-bottom: 20px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.08);
    display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
}}
.filter-bar label {{ font-size: 14px; color: #4a5568; }}
.filter-bar select, .filter-bar input {{
    padding: 6px 12px; border: 1px solid #e2e8f0; border-radius: 6px; font-size: 14px;
}}

/* 商品卡片 */
.product-card {{
    background: #fff; border-radius: 12px; margin-bottom: 20px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.08); overflow: hidden;
}}
.product-card .card-header {{
    padding: 14px 20px; display: flex; align-items: center; justify-content: space-between;
    border-bottom: 1px solid #f0f0f0; flex-wrap: wrap; gap: 8px;
}}
.product-card .card-header .id {{ font-weight: 600; font-size: 16px; }}
.badge {{
    display: inline-block; padding: 3px 10px; border-radius: 12px;
    font-size: 12px; font-weight: 600;
}}
.badge.match {{ background: #c6f6d5; color: #22543d; }}
.badge.partial {{ background: #fefcbf; color: #744210; }}
.badge.none {{ background: #fed7d7; color: #742a2a; }}
.product-card .card-body {{ padding: 20px; }}

/* 图片对比行 */
.compare-section {{
    display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-bottom: 12px;
}}
.compare-section .douyin-side, .compare-section .tmall-side {{
    min-width: 0;
}}
.compare-section h4 {{ font-size: 13px; color: #718096; margin-bottom: 8px; }}
.image-grid {{
    display: grid; grid-template-columns: repeat(auto-fill, minmax(100px, 1fr));
    gap: 8px;
}}
.image-grid img {{
    width: 100%; aspect-ratio: 1; object-fit: cover; border-radius: 6px;
    border: 1px solid #e2e8f0; cursor: pointer;
    transition: transform 0.2s;
}}
.image-grid img:hover {{ transform: scale(1.05); }}

/* 匹配列表 */
.match-list {{ margin-top: 12px; }}
.match-item {{
    display: flex; align-items: center; padding: 8px 12px;
    background: #f7fafc; border-radius: 8px; margin-bottom: 6px;
    gap: 12px; flex-wrap: wrap;
}}
.match-item .score {{
    font-weight: 700; font-size: 16px; min-width: 50px;
}}
.match-item .score.high {{ color: #48bb78; }}
.match-item .score.medium {{ color: #ecc94b; }}
.match-item .score.low {{ color: #fc8181; }}
.match-item .pid {{ color: #4a5568; font-size: 14px; }}
.match-item .tmall-imgs {{ display: flex; gap: 4px; }}
.match-item .tmall-imgs img {{
    width: 64px; height: 64px; object-fit: cover; border-radius: 4px;
    border: 1px solid #e2e8f0; cursor: pointer;
}}

/* 打开链接按钮 */
.link-btn {{
    display: inline-flex; align-items: center; gap: 6px;
    padding: 10px 22px; border-radius: 8px; font-size: 15px;
    font-weight: 600; text-decoration: none; cursor: pointer;
    transition: all 0.2s; letter-spacing: 0.5px;
}}
.link-btn.douyin {{ background: #1a1a2e; color: #fff; border: none; }}
.link-btn.douyin:hover {{ background: #000; color: #fff; box-shadow: 0 2px 8px rgba(26,26,46,0.3); }}
.link-btn.tmall {{ background: #c41e3a; color: #fff; border: none; }}
.link-btn.tmall:hover {{ background: #a0162e; color: #fff; box-shadow: 0 2px 8px rgba(196,30,58,0.3); }}

/* 指标表格 */
.metrics-table {{
    width: 100%; border-collapse: collapse; margin-top: 8px;
    font-size: 13px;
}}
.metrics-table th, .metrics-table td {{
    padding: 4px 8px; border: 1px solid #e2e8f0; text-align: left;
}}
.metrics-table th {{ background: #f7fafc; color: #4a5568; font-weight: 500; white-space: nowrap; }}

/* 无匹配 */
.no-match {{ color: #a0aec0; font-style: italic; padding: 20px; text-align: center; }}

/* 查看所有图片按钮 */
.view-all-link {{
    font-size: 12px; color: #4299e1; cursor: pointer; text-decoration: none;
    padding: 2px 8px; border-radius: 4px; transition: background 0.2s;
}}
.view-all-link:hover {{ background: #ebf8ff; text-decoration: underline; }}
/* 相似度Tab栏 */
.score-tabs {{
    background: #fff; border-radius: 10px; margin-bottom: 20px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.08); padding: 6px 8px;
    display: flex; align-items: center; gap: 4px;
}}
.score-tab {{
    flex: 1; text-align: center; padding: 8px 12px; border-radius: 8px;
    font-size: 14px; font-weight: 600; cursor: pointer; border: none;
    background: transparent; color: #718096; transition: all 0.2s;
    letter-spacing: 0.3px;
}}
.score-tab:hover {{ background: #f7fafc; color: #4a5568; }}
.score-tab.active {{
    background: #1a1a2e; color: #fff; box-shadow: 0 2px 6px rgba(26,26,46,0.2);
}}
.score-tab.active:hover {{ background: #2d2d4a; }}
.score-tab .count {{
    font-size: 11px; opacity: 0.7; font-weight: 400; margin-left: 4px;
}}


/* 图片对比弹窗（所有图片） */
.all-imgs-modal {{
    display: none; position: fixed; top: 0; left: 0; width: 100%; height: 100%;
    background: rgba(0,0,0,0.85); z-index: 2000;
    justify-content: center; align-items: center;
}}
.all-imgs-modal.show {{ display: flex; }}
.all-imgs-modal .modal-content {{
    background: #fff; border-radius: 12px; width: 90vw; max-width: 1600px;
    max-height: 90vh; height: 90vh; overflow: hidden; display: flex; flex-direction: column;
}}
.all-imgs-modal .modal-header {{
    padding: 14px 20px; border-bottom: 1px solid #e2e8f0;
    display: flex; justify-content: space-between; align-items: center;
}}
.all-imgs-modal .modal-header h3 {{ font-size: 16px; margin: 0; }}
.all-imgs-modal .modal-header .close-btn {{
    font-size: 20px; cursor: pointer; color: #718096; border: none;
    background: none; padding: 4px 8px;
}}
.all-imgs-modal .modal-header .close-btn:hover {{ color: #333; }}
.all-imgs-modal .modal-body {{
    display: flex; flex-direction: column; gap: 0;
    overflow: hidden; flex: 1;
}}
.all-imgs-modal .img-column {{
    flex: 1; display: flex; flex-direction: column;
    padding: 14px 20px; min-height: 0;
}}
.all-imgs-modal .img-column:first-child {{
    border-bottom: 2px solid #e2e8f0;
}}
.all-imgs-modal .img-column h4 {{
    flex-shrink: 0; font-size: 16px; color: #4a5568;
    margin: 0 0 10px 0; text-align: center;
}}
.all-imgs-modal .img-grid {{
    flex: 1; min-height: 0;
    display: grid;
    grid-template-columns: repeat(5, 1fr);
    grid-template-rows: 1fr;
    gap: 8px;
}}
.all-imgs-modal .img-grid > * {{
    align-self: center; width: 100%;
}}
.all-imgs-modal .img-grid .no-match {{
    grid-column: 1 / -1; align-self: stretch;
    text-align: center; color: #a0aec0;
    display: flex; align-items: center; justify-content: center;
}}
.all-imgs-modal .img-grid img {{
    width: 100%; aspect-ratio: 1; object-fit: cover; border-radius: 6px;
    border: 1px solid #e2e8f0; cursor: pointer;
}}


/* 图片预览弹窗（单张） */
.modal-overlay {{
    display: none; position: fixed; top: 0; left: 0; width: 100%; height: 100%;
    background: rgba(0,0,0,0.8); z-index: 3000; justify-content: center;
    align-items: center; cursor: pointer;
}}
.modal-overlay.show {{ display: flex; }}
.modal-overlay img {{
    max-width: 90vw; max-height: 90vh; border-radius: 8px; object-fit: contain;
}}

/* 页脚 */
.footer {{
    text-align: center; padding: 20px; color: #a0aec0; font-size: 13px;
}}

/* 操作栏 */
.action-bar {{
    margin-top: 8px; display: flex; gap: 8px; align-items: center; flex-wrap: wrap;
}}

/* 附加信息 */
.meta-info {{
    font-size: 12px; color: #a0aec0; margin-top: 4px;
}}

@media (max-width: 768px) {{
    .compare-section {{ grid-template-columns: 1fr; }}
    .stats-row {{ grid-template-columns: repeat(2, 1fr); }}
}}
</style>
</head>
<body>
<div class="container">

    <div class="header">
        <h1>🔄 抖音 vs 天猫 款式对比报告</h1>
        <div class="subtitle">阿里云以图搜图 · 相似款式自动匹配</div>
        <div class="timestamp">生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</div>
    </div>

    <!-- 统计 -->
    <div class="stats-row">
        <div class="stat-card total">
            <div class="number">{total}</div>
            <div class="label">总款式数</div>
        </div>
        <div class="stat-card matched">
            <div class="number">{matched}</div>
            <div class="label">✅ 高相似度匹配</div>
        </div>
        <div class="stat-card partial">
            <div class="number">{partial}</div>
            <div class="label">🔶 低相似度匹配</div>
        </div>
        <div class="stat-card none">
            <div class="number">{no_match}</div>
            <div class="label">❌ 未匹配</div>
        </div>
    </div>

    <!-- 筛选 -->
    <div class="filter-bar">
        <label>匹配：</label>
        <select id="filterSelect" >
            <option value="all">全部款式</option>
            <option value="matched">高相似度</option>
            <option value="partial">低相似度</option>
            <option value="none">未匹配</option>
        </select>
        <label style="margin-left:8px;">分数≥</label>
        <input type="number" id="scoreFilter" min="0" max="1" step="0.05" value="0"
                style="width:70px;">
        <label style="margin-left:8px;">店铺：</label>
        <input type="text" id="shopFilter" placeholder="输入店铺名..."
                style="width:110px;">
        <label style="margin-left:8px;">带货视频≥</label>
        <input type="number" id="videoFilter" min="0" value="0"
                style="width:60px;">
        <label style="margin-left:8px;">带货达人≥</label>
        <input type="number" id="darenFilter" min="0" value="0"
                style="width:60px;">
        <label style="margin-left:8px;">排名≤</label>
        <input type="number" id="rankFilter" min="0" value="0"
                style="width:70px;" placeholder="0=全部">
        <label style="margin-left:8px;">🔍 综合搜索：</label>
        <input type="text" id="searchInput" placeholder="商品/店铺/品牌/天猫ID/抖音ID..."
                style="width:140px;">
        <button id="queryBtn" onclick="filterCards()" style="padding:6px 18px;background:#1a1a2e;color:#fff;border:none;border-radius:6px;font-size:14px;font-weight:600;cursor:pointer;letter-spacing:0.5px;">🔍 查询</button>
        <span style="margin-left:auto;font-size:12px;color:#718096;">
            阈值:{config['search'].get('similarity_threshold', 0.6)}
        </span>
    </div>
    <!-- 相似度Tab栏 -->
    <div class="score-tabs" id="scoreTabs">
        <button class="score-tab" onclick="switchTab('ge09', this)" data-tab="ge09">⭐ 0.9及以上 <span class="count" id="cnt09">0</span></button>
        <button class="score-tab" onclick="switchTab('ge08', this)" data-tab="ge08">⭐ 0.8及以上 <span class="count" id="cnt08">0</span></button>
        <button class="score-tab" onclick="switchTab('ge07', this)" data-tab="ge07">⭐ 0.7及以上 <span class="count" id="cnt07">0</span></button>
        <button class="score-tab" onclick="switchTab('lt07', this)" data-tab="lt07"><span style="opacity:0.6">✖</span> 小于0.7 <span class="count" id="cntLt">0</span></button>
    </div>

    <!-- 商品卡片列表 -->
    <div id="productList">
        {product_cards_html}
    </div>

    <div class="footer">
        <button id="downloadReportBtn" onclick="downloadSelfContainedReport()"
                style="padding:12px 28px;background:linear-gradient(135deg,#48bb78 0%,#38a169 100%);
                       color:#fff;border:none;border-radius:10px;font-size:16px;font-weight:700;
                       cursor:pointer;letter-spacing:0.5px;box-shadow:0 4px 14px rgba(72,187,120,0.4);
                       transition:all 0.2s;margin-bottom:12px;"
                onmouseover="this.style.transform='translateY(-2px)';this.style.boxShadow='0 6px 20px rgba(72,187,120,0.5)';"
                onmouseout="this.style.transform='';this.style.boxShadow='0 4px 14px rgba(72,187,120,0.4)'">
            📥 下载自包含报告（可分享给他人）
        </button>
        <br><br>
        报告由 douyin_image_compare 自动生成 · 图片引用自本地路径，通过Web服务展示
    </div>
</div>

<div class="modal-overlay" id="imageModal" onclick="closeModal()">
    <img id="modalImage" src="" alt="预览">
</div>

<!-- 所有图片对比弹窗 -->
<div class="all-imgs-modal" id="allImgsModal" onclick="if(event.target===this)closeAllImgsModal()">
    <div class="modal-content">
        <div class="modal-header">
            <h3 id="allImgsTitle">📷 所有图片对比</h3>
            <button class="close-btn" onclick="closeAllImgsModal()">&times;</button>
        </div>
        <div class="modal-body">
            <div class="img-column">
                <h4>📷 抖音图片</h4>
                <div class="img-grid" id="allDyImgsGrid"></div>
            </div>
            <div class="img-column">
                <h4>🏷️ 天猫图片</h4>
                <div class="img-grid" id="allTmImgsGrid"></div>
            </div>
        </div>
    </div>
</div>

<script>
function filterCards() {{
    const filter = document.getElementById('filterSelect').value;
    const minScore = parseFloat(document.getElementById('scoreFilter').value) || 0;
    const shopQ = document.getElementById('shopFilter').value.trim().toLowerCase();
    const minVideo = parseInt(document.getElementById('videoFilter').value || 0);
    const minDaren = parseInt(document.getElementById('darenFilter').value || 0);
    const searchQ = document.getElementById('searchInput').value.trim().toLowerCase();
    const container = document.getElementById('productList');
    const cards = Array.from(document.querySelectorAll('.product-card'));

    cards.forEach(function(card) {{
        const type = card.dataset.matchType;
        const score = parseFloat(card.dataset.score || -1);
        const shop = (card.dataset.shop || '').toLowerCase();
        const prod = (card.dataset.product || '').toLowerCase();
        const brand = (card.dataset.brand || '').toLowerCase();
        const video = parseInt(card.dataset.video || 0);
        const daren = parseInt(card.dataset.daren || 0);
        // Tab栏筛选（各区间独立，不重叠）
        let show = true;
        if (_activeTab && _activeTab !== 'all') {{
            if (_activeTab === 'lt07') {{
                if (score >= 0.7) show = false;
            }} else if (_activeTab === 'ge09') {{
                if (score < 0.9) show = false;
            }} else if (_activeTab === 'ge08') {{
                if (score < 0.8 || score >= 0.9) show = false;
            }} else if (_activeTab === 'ge07') {{
                if (score < 0.7 || score >= 0.8) show = false;
            }}
            if (!show) {{
                card.dataset._show = '0';
                card.style.display = 'none';
                return;
            }}
        }}

        if (filter === 'matched' && type !== 'matched') show = false;
        else if (filter === 'partial' && type !== 'partial') show = false;
        else if (filter === 'none' && type !== 'none') show = false;
        if (minScore > 0 && score >= 0 && score < minScore) show = false;
        if (shopQ && !shop.includes(shopQ)) show = false;
        if (minVideo > 0 && video < minVideo) show = false;
        if (minDaren > 0 && daren < minDaren) show = false;

        // 综合搜索：匹配商品名、店铺名、品牌名、抖音ID、天猫ID
        if (searchQ) {{
            const pid = card.dataset.pid.toLowerCase();
            const tmallId = (card.dataset.tmallId || '').toLowerCase();
            if (!prod.includes(searchQ) && !shop.includes(searchQ) && !brand.includes(searchQ) && !pid.includes(searchQ) && !tmallId.includes(searchQ)) {{
                show = false;
            }}
        }}

        // 排名筛选：只显示排名 ≤ maxRank 的商品（rank=0 表示不限制）
        const maxRank = parseInt(document.getElementById('rankFilter').value || 0);
        if (maxRank > 0) {{
            const rank = parseInt(card.dataset.rank || 9999);
            if (rank > maxRank) show = false;
        }}

        card.dataset._show = show ? '1' : '0';
    }});

    cards.sort(function(a, b) {{
        const sa = parseFloat(a.dataset.score || -1);
        const sb = parseFloat(b.dataset.score || -1);
        return sb - sa;
    }});

    cards.forEach(function(card) {{
        card.style.display = card.dataset._show === '1' ? '' : 'none';
        container.appendChild(card);
    }});
}}

// Tab切换 - 轻量级，只切换可见性，不重新排序
let _activeTab = 'all';
function switchTab(tab, btn) {{
    if (tab === _activeTab) return;
    document.querySelectorAll('.score-tab').forEach(function(b) {{ b.classList.remove('active'); }});
    btn.classList.add('active');
    _activeTab = tab;

    // 轻量显示/隐藏，不排序、不操作DOM顺序（各tab区间独立不重叠）
    document.querySelectorAll('.product-card').forEach(function(card) {{
        const score = parseFloat(card.dataset.score || -1);
        let tabShow = true;
        if (tab === 'ge09') {{ if (score < 0.9) tabShow = false; }}
        else if (tab === 'ge08') {{ if (score < 0.8 || score >= 0.9) tabShow = false; }}
        else if (tab === 'ge07') {{ if (score < 0.7 || score >= 0.8) tabShow = false; }}
        else if (tab === 'lt07') {{ if (score >= 0.7) tabShow = false; }}
        card.style.display = tabShow ? '' : 'none';
    }});

    // 如果有筛选条件，走完整筛选叠加tab效果
    const fc = document.getElementById('filterSelect');
    const sc = document.getElementById('scoreFilter');
    if (fc.value !== 'all' || parseInt(sc.value) > 0
        || document.getElementById('shopFilter').value.trim()
        || parseInt(document.getElementById('darenFilter').value || 0) > 0
        || parseInt(document.getElementById('rankFilter').value || 0) > 0
        || document.getElementById('searchInput').value.trim()) {{
        filterCards();
    }}
}}

// 更新Tab上各区间计数
function updateTabCounts() {{
    const cards = document.querySelectorAll('.product-card');
    let c09 = 0, c08 = 0, c07 = 0, clt = 0;
    cards.forEach(function(card) {{
        const score = parseFloat(card.dataset.score || -1);
        if (score >= 0.9) c09++;
        else if (score >= 0.8) c08++;
        else if (score >= 0.7) c07++;
        else clt++;
    }});
    // lt07 额外包含无匹配的款式
    const noMatch = Array.from(cards).filter(function(c) {{ return c.dataset.matchType === 'none'; }}).length;
    clt += noMatch;
    document.getElementById('cnt09').textContent = c09;
    document.getElementById('cnt08').textContent = c08;
    document.getElementById('cnt07').textContent = c07;
    document.getElementById('cntLt').textContent = clt;
}}

// 页面加载时应用筛选（不重新排序，Python已预排好）
document.addEventListener('DOMContentLoaded', function() {{
    updateTabCounts();
    const filt = document.getElementById('filterSelect');
    const score = document.getElementById('scoreFilter');
    const shop = document.getElementById('shopFilter');
    const video = document.getElementById('videoFilter');
    const daren = document.getElementById('darenFilter');
    const search = document.getElementById('searchInput');
    const hasCustom = filt.value !== 'all' || parseInt(score.value) > 0
        || shop.value.trim() || parseInt(video.value || 0) > 0
        || parseInt(daren.value || 0) > 0 || parseInt(document.getElementById('rankFilter').value || 0) > 0
        || search.value.trim();
    if (hasCustom) filterCards();

    // Enter键触发查询
    document.querySelectorAll('.filter-bar input, .filter-bar select').forEach(function(el) {{
        el.addEventListener('keydown', function(e) {{
            if (e.key === 'Enter') filterCards();
        }});
    }});
}});

function openModal(src) {{
    document.getElementById('modalImage').src = src;
    document.getElementById('imageModal').classList.add('show');
}}

function closeModal() {{
    document.getElementById('imageModal').classList.remove('show');
}}

document.addEventListener('keydown', function(e) {{
    if (e.key === 'Escape') {{ closeModal(); closeAllImgsModal(); }}
}});

function showAllImages(card) {{
    const dyImgs = JSON.parse(card.dataset.dyImgs || '[]').slice(0, 5);
    const tmImgs = JSON.parse(card.dataset.tmImgs || '[]').slice(0, 5);
    const bestIdx = parseInt(card.dataset.bestIdx || 0);
    const pid = card.dataset.pid;

    document.getElementById('allImgsTitle').textContent = '📷 所有图片对比 — 款式 ' + pid;

    var dyHtml = '';
    for (var i = 0; i < 5; i++) {{
        if (i < dyImgs.length) {{
            dyHtml += '<div style="position:relative;">'
                + '<img src="' + dyImgs[i] + '" onclick="openModal(this.src)" alt="抖音图 ' + (i+1) + '">'
                + (i === bestIdx ? '<span class="best-tag" style="position:absolute;top:4px;left:4px;background:#48bb78;color:#fff;font-size:10px;padding:1px 6px;border-radius:8px;">⭐ 最佳</span>' : '')
                + '</div>';
        }} else {{
            dyHtml += '<div style="width:100%;aspect-ratio:1;border:1px dashed #e2e8f0;border-radius:6px;"></div>';
        }}
    }}
    document.getElementById('allDyImgsGrid').innerHTML = dyHtml;

    var tmHtml = '';
    for (var i = 0; i < 5; i++) {{
        if (i < tmImgs.length) {{
            tmHtml += '<img src="' + tmImgs[i] + '" onclick="openModal(this.src)" alt="天猫图 ' + (i+1) + '">';
        }} else {{
            tmHtml += '<div style="width:100%;aspect-ratio:1;border:1px dashed #e2e8f0;border-radius:6px;"></div>';
        }}
    }}
    document.getElementById('allTmImgsGrid').innerHTML = tmHtml;

    document.getElementById('allImgsModal').classList.add('show');
}}

function closeAllImgsModal() {{
    document.getElementById('allImgsModal').classList.remove('show');
}}

// ── 下载自包含报告（图片转为 base64 嵌入 HTML）──
async function downloadSelfContainedReport() {{
    var btn = document.getElementById('downloadReportBtn');
    var origText = btn.innerHTML;
    btn.innerHTML = '⏳ 正在处理图片...';
    btn.disabled = true;

    // 浏览器端最多处理 200 张图片（防止内存溢出）
    var CLIENT_MAX_IMAGES = 200;

    // 占位图 SVG（base64 编码）
    var PLACEHOLDER = 'data:image/svg+xml,' + encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="340" height="340"><rect width="340" height="340" fill="#f7fafc"/><text x="170" y="165" text-anchor="middle" fill="#a0aec0" font-size="28">🖼</text><text x="170" y="195" text-anchor="middle" fill="#a0aec0" font-size="13">图片未嵌入</text></svg>');

    try {{
        // 获取当前页面 base URL，用于解析相对路径
        var baseUrl = window.location.origin;

        // 收集所有需要转换的图片 URL（统一存为绝对 URL）
        var urlSet = new Set();

        // 1. 所有 <img> 的 src（浏览器自动转为绝对 URL）
        document.querySelectorAll('img[src*="/serve_img/"]').forEach(function(img) {{
            urlSet.add(img.src);
        }});

        // 2. data-dy-imgs / data-tm-imgs 属性中的 JSON URL（可能是相对路径）
        document.querySelectorAll('[data-dy-imgs],[data-tm-imgs]').forEach(function(el) {{
            try {{
                var arr1 = JSON.parse(el.getAttribute('data-dy-imgs') || '[]');
                var arr2 = JSON.parse(el.getAttribute('data-tm-imgs') || '[]');
                arr1.concat(arr2).forEach(function(u) {{
                    if (u) {{
                        // 相对路径转为绝对路径
                        if (u.startsWith('/')) urlSet.add(baseUrl + u);
                        else urlSet.add(u);
                    }}
                }});
            }} catch(e) {{}}
        }});

        var urls = Array.from(urlSet);
        var total = urls.length;
        if (total === 0) {{ alert('没有需要处理的图片'); return; }}

        // 如果图片太多，截断并提示
        var truncated = false;
        if (total > CLIENT_MAX_IMAGES) {{
            urls = urls.slice(0, CLIENT_MAX_IMAGES);
            total = urls.length;
            truncated = true;
        }}

        // 分批次 fetch，每批 5 个并发
        var cache = {{}};
        var done = 0;
        var BATCH = 5;
        for (var i = 0; i < urls.length; i += BATCH) {{
            var batch = urls.slice(i, i + BATCH);
            var results = await Promise.all(batch.map(async function(url) {{
                try {{
                    var resp = await fetch(url);
                    if (!resp.ok) return null;
                    var blob = await resp.blob();
                    return new Promise(function(resolve) {{
                        var reader = new FileReader();
                        reader.onload = function() {{ resolve({{url: url, dataUri: reader.result}}); }};
                        reader.readAsDataURL(blob);
                    }});
                }} catch(e) {{ return null; }}
            }}));
            results.forEach(function(r) {{ if (r) cache[r.url] = r.dataUri; }});
            done += batch.length;
            btn.innerHTML = '⏳ 处理中 ' + done + '/' + total + '...';
        }}

        // 克隆当前 HTML
        var doc = document.documentElement.outerHTML;

        // 替换 img 的 src 属性（绝对 URL → data URI）
        document.querySelectorAll('img[src*="/serve_img/"]').forEach(function(img) {{
            var dataUri = cache[img.src];
            if (dataUri) {{
                doc = doc.split(img.src).join(dataUri);
            }} else {{
                // 未嵌入 → 占位图
                doc = doc.split(img.src).join(PLACEHOLDER);
            }}
        }});

        // 替换 data-dy-imgs / data-tm-imgs 中的 URL
        document.querySelectorAll('[data-dy-imgs],[data-tm-imgs]').forEach(function(el) {{
            try {{
                var attrs = ['data-dy-imgs', 'data-tm-imgs'];
                attrs.forEach(function(attr) {{
                    var val = el.getAttribute(attr);
                    if (!val) return;
                    var arr = JSON.parse(val);
                    var changed = false;
                    var newArr = arr.map(function(url) {{
                        // 先在缓存中查绝对 URL
                        var absUrl = url.startsWith('/') ? baseUrl + url : url;
                        if (cache[absUrl]) {{ changed = true; return cache[absUrl]; }}
                        // 未嵌入的替换为占位图（一个极小 SVG）
                        if (url.indexOf('/serve_img/') !== -1) {{ changed = true; return PLACEHOLDER; }}
                        return url;
                    }});
                    if (changed) {{
                        var newVal = JSON.stringify(newArr);
                        // HTML 属性中的 JSON 字符串可能包含 HTML 实体转义
                        // 尝试两种形式替换
                        var oldAttr1 = attr + '="' + val + '"';
                        var oldAttr2 = attr + '="' + val.replace(/"/g, '&quot;') + '"';
                        var newAttr = attr + '="' + newVal.replace(/"/g, '&quot;') + '"';
                        doc = doc.split(oldAttr1).join(newAttr);
                        doc = doc.split(oldAttr2).join(newAttr);
                    }}
                }});
            }} catch(e) {{}}
        }});

        // 保险：替换所有遗漏的 /serve_img/ URL 为占位图
        doc = doc.replace(/https?:\/\/[^\/]+\/serve_img\/\?path=[^\s"'\&\)]+/g, PLACEHOLDER);
        doc = doc.replace(/\/serve_img\/\?path=[^\s"'\&\)]+/g, PLACEHOLDER);

        // 移除原始 download 按钮（避免重复下载）
        var replaceMsg = '✅ 此报告已包含所有图片，可直接分享';
        if (truncated) {{
            replaceMsg = '⚠️ 图片较多，仅嵌入了前 ' + CLIENT_MAX_IMAGES + ' 张。<br>如需完整图片请使用页面顶部的 ZIP 下载功能。';
        }}
        doc = doc.replace(
            /<button[^>]*id="downloadReportBtn"[^>]*>[\\s\\S]*?<\\/button>/,
            '<span style="color:' + (truncated ? '#856404' : '#48bb78') + ';font-weight:600;">' + replaceMsg + '</span>'
        );

        // 生成下载
        var fullHtml = '<!DOCTYPE html>\\n' + doc;
        var blob = new Blob([fullHtml], {{ type: 'text/html;charset=utf-8' }});
        var url = URL.createObjectURL(blob);
        var a = document.createElement('a');
        a.href = url;
        a.download = 'report_self_contained_' + new Date().toISOString().slice(0,19).replace(/[:-]/g,'') + '.html';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);

        btn.innerHTML = '✅ 下载完成！';
        btn.style.background = 'linear-gradient(135deg,#48bb78,#2f855a)';
    }} catch (err) {{
        alert('下载失败: ' + err.message);
        btn.innerHTML = origText;
    }} finally {{
        setTimeout(function() {{
            btn.disabled = false;
            if (btn.innerHTML !== origText && !btn.innerHTML.startsWith('✅')) {{
                btn.innerHTML = origText;
            }}
        }}, 5000);
    }}
}}
</script>
</body>
</html>"""

    with open(report_file, 'w', encoding='utf-8') as f:
        f.write(html)

    # 生成独立详情页（纯静态HTML，零JS）
    detail_subdir = os.path.join(report_dir, 'detail')
    os.makedirs(detail_subdir, exist_ok=True)
    main_report_link = os.path.basename(report_file)

    detail_items = list(tmall_to_douyin.items())
    total_detail = len(detail_items)
    for didx, (tmall_id, douyin_entries) in enumerate(detail_items):
        if progress_callback:
            progress_callback(total_cards + didx, total_cards + total_detail,
                              f'正在生成详情页 {didx+1}/{total_detail}...')
        tmall_local_images = douyin_entries[0]['match'].get('tmall_local_images', []) if douyin_entries else []
        tmall_url = tmall_url_tpl.replace('{product_id}', tmall_id)
        count = len(douyin_entries)

        # 天猫图片
        tmall_imgs = ''.join(
            f'<img loading="lazy" src="{_local_to_url(p)}" alt="图{i+1}" style="width:100%;aspect-ratio:1;object-fit:cover;border-radius:6px;border:1px solid #e2e8f0;">'
            for i, p in enumerate(tmall_local_images[:5])
        )

        # 抖音卡片（按相似度降序排列）
        dy_cards = ''
        for entry in sorted(douyin_entries, key=lambda e: e['match'].get('max_score', 0.0), reverse=True):
            dy_id = entry['douyin_id']
            dy_images = entry.get('douyin_images', [])
            dy_metrics = entry.get('douyin_metrics', {})
            max_score = round(entry['match'].get('max_score', 0.0), 2)
            dy_url = douyin_url_tpl.replace('{product_id}', dy_id)

            metrics_rows = ''
            priority = ['商品', '关联店铺', '品牌名称', '销售额', '销量', '好评率', '排名', '评分', '佣金率']
            for pk in priority:
                if pk in dy_metrics and dy_metrics[pk] and dy_metrics[pk] != 'nan':
                    v = str(dy_metrics[pk])[:80]
                    metrics_rows += f'<tr><th style="color:#718096;font-weight:400;white-space:nowrap;width:1px;text-align:left;padding:2px 8px 2px 0;">{pk}</th><td style="color:#333;padding:2px 0;">{v}</td></tr>'

            if max_score >= 0.8: sc_cls = '#48bb78'
            elif max_score >= 0.6: sc_cls = '#ecc94b'
            else: sc_cls = '#fc8181'

            dy_imgs = ''.join(
                f'<img loading="lazy" src="{_local_to_url(p)}" alt="图{i+1}" style="width:100%;aspect-ratio:1;object-fit:cover;border-radius:6px;border:1px solid #e2e8f0;">'
                for i, p in enumerate(dy_images[:5])
            )

            dy_cards += f'''
        <div style="background:#fff;border-radius:12px;margin-bottom:16px;box-shadow:0 1px 3px rgba(0,0,0,0.08);overflow:hidden;">
            <div style="padding:12px 20px;display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid #f0f0f0;">
                <span style="font-weight:600;">🎵 抖音 ID: {dy_id}</span>
                <span style="font-weight:700;font-size:16px;color:{sc_cls};">{max_score:.2f}</span>
            </div>
            <div style="padding:16px 20px;display:flex;gap:20px;">
                <div style="flex:2;min-width:0;">
                    {f'<table style="width:100%;border-collapse:collapse;font-size:13px;">{metrics_rows}</table>' if metrics_rows else ''}
                    <a href="{dy_url}" target="_blank" style="display:inline-flex;align-items:center;gap:6px;padding:8px 18px;border-radius:8px;font-size:14px;font-weight:600;text-decoration:none;background:#1a1a2e;color:#fff;margin-top:8px;">🎵 打开抖音款</a>
                </div>
                <div style="flex:3;min-width:0;display:grid;grid-template-columns:repeat(5,1fr);gap:8px;">{dy_imgs if dy_imgs else '<span style="color:#a0aec0;">无图片</span>'}</div>
            </div>
        </div>'''

        tmall_imgs_grid = f'<div style="display:grid;grid-template-columns:repeat(5,1fr);gap:10px;max-width:1300px;margin:0 auto;">{tmall_imgs}</div>' if tmall_imgs else ''

        detail_page = f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>天猫款详情 - {tmall_id}</title>
<style>
* {{ margin:0; padding:0; box-sizing:border-box; }}
body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; background:#f0f2f5; color:#333; }}
.header {{ background:linear-gradient(135deg,#1a1a2e 0%,#16213e 50%,#0f3460 100%); color:#fff; padding:24px 30px; }}
.header a {{ color:#63b3ed; text-decoration:none; }}
.section {{ background:#fff; border-radius:12px; margin:20px; padding:20px; box-shadow:0 1px 3px rgba(0,0,0,0.08); }}
.section h2 {{ font-size:15px; margin-bottom:12px; }}
.list {{ padding:0 20px 20px; }}
</style>
</head>
<body>
<div class="header">
    <a href="../{main_report_link}" style="font-size:13px;color:#a0aec0;display:block;margin-bottom:6px;">← 返回主报告</a>
    <h1 style="font-size:20px;">🏷️ 天猫款详情 — {tmall_id}</h1>
    <p style="font-size:13px;color:#a0aec0;margin-top:4px;">共匹配 {count} 个相似抖音款式 · <a href="{tmall_url}" target="_blank">打开天猫链接 →</a></p>
</div>
<div class="section">
    <h2>🏷️ 天猫商品图片</h2>
    {tmall_imgs_grid}
</div>
<div class="list">
    <h2 style="font-size:15px;color:#4a5568;margin-bottom:12px;padding:0 4px;">🎵 相似抖音款式（共 {count} 个）</h2>
    {dy_cards}
</div>
</body>
</html>'''

        with open(os.path.join(detail_subdir, f'detail_{report_basename}_{tmall_id}.html'), 'w', encoding='utf-8') as f:
            f.write(detail_page)

    return report_file


def _local_to_url(file_path):
    """将本地图片路径转为可由Flask服务的URL"""
    import urllib.parse
    return f'/serve_img/?path={urllib.parse.quote(file_path)}'


def _build_product_card(result, idx, config, tmall_url_tpl, douyin_url_tpl, tmall_to_douyin=None, detail_file_map=None):
    """构建单个商品卡片的HTML - 只展示最佳匹配的那一对图片"""
    douyin_id = result['douyin_id']
    has_match = result['has_high_similarity']
    has_any_match = bool(result.get('matches'))
    metrics = result.get('douyin_metrics', {})
    douyin_images = result.get('douyin_images', [])
    matches = result.get('matches', [])

    if has_match:
        match_type = 'matched'
        badge_html = '<span class="badge match">✅ 高相似度</span>'
    elif has_any_match:
        match_type = 'partial'
        badge_html = '<span class="badge partial">🔶 低相似度</span>'
    else:
        match_type = 'none'
        badge_html = '<span class="badge none">❌ 未匹配</span>'

    # 抖音链接按钮
    douyin_url = douyin_url_tpl.replace('{product_id}', douyin_id)
    douyin_link = (
        f'<a href="{douyin_url}" target="_blank" class="link-btn douyin">'
        f'🎵 打开抖音款</a>'
    )

    # ======================================================================
    # 核心逻辑：从所有匹配中，找出得分最高的一对（抖音图 ↔ 天猫图）
    # ======================================================================
    # 1. 最佳天猫 match（按 max_score 降序，取第一个）
    # 2. 在这个 match 内部，找 score 最高的那张抖音图
    # 3. 天猫侧取本地目录的第一张图
    # ======================================================================

    best_overall = None   # 最佳 match 条目
    best_douyin_img = None  # 该 match 中得分最高的抖音图路径
    best_pair_score = 0.0
    best_tmall_pid = ''

    if matches:
        best_overall = matches[0]  # 已经是按 max_score 降序排列的
        best_pair_score = round(best_overall['max_score'], 2)
        best_tmall_pid = best_overall['product_id']

        # 在 matched_images 中找出 score 最高的那张抖音图（分数相同取序号最小的）
        import re as _re, os as _os
        def _img_seq(p):
            s = _os.path.splitext(_os.path.basename(p))[0]
            m = _re.search(r'_(\d+)$', s)
            return int(m.group(1)) if m else 0
        sorted_matched_imgs = sorted(
            best_overall.get('matched_images', []),
            key=lambda x: (-x['score'], _img_seq(x['douyin_image']))
        )
        if sorted_matched_imgs:
            best_douyin_img = sorted_matched_imgs[0]['douyin_image']
            best_pair_score = round(sorted_matched_imgs[0]['score'], 2)

    # ====== 对比展示区（图片+按钮，同一列完全居中） ======
    IMG_SIZE = 340
    if best_overall and best_douyin_img:
        douyin_img_url = _local_to_url(best_douyin_img)
        # 用 PicName 匹配具体图片，而不是取第一张
        tmall_local = best_overall.get('tmall_local_images', [])
        best_pic_name = sorted_matched_imgs[0].get('pic_name', '') if sorted_matched_imgs else ''
        tmall_img_path = ''
        if best_pic_name:
            for p in tmall_local:
                if os.path.basename(p) == best_pic_name:
                    tmall_img_path = p
                    break
        if not tmall_img_path and tmall_local:
            tmall_img_path = tmall_local[0]
        tmall_img_url = _local_to_url(tmall_img_path) if tmall_img_path else ''

        if best_pair_score >= 0.8: score_class = 'high'
        elif best_pair_score >= 0.6: score_class = 'medium'
        else: score_class = 'low'

        douyin_url = douyin_url_tpl.replace('{product_id}', douyin_id)
        tmall_url = tmall_url_tpl.replace('{product_id}', best_tmall_pid)

        import json as _json
        all_dy_imgs = _json.dumps([_local_to_url(p) for p in douyin_images])
        all_tm_imgs = _json.dumps([_local_to_url(p) for p in best_overall.get('tmall_local_images', [])])
        best_dy_idx = douyin_images.index(best_douyin_img) if best_douyin_img in douyin_images else 0

        tmall_tag = f'<img src="{tmall_img_url}" onclick="openModal(this.src)" style="width:{IMG_SIZE}px;height:{IMG_SIZE}px;object-fit:cover;border-radius:8px;border:2px solid #e2e8f0;cursor:pointer;">' if tmall_img_url else f'<div style="width:{IMG_SIZE}px;height:{IMG_SIZE}px;display:flex;align-items:center;justify-content:center;color:#a0aec0;font-size:13px;border:1px dashed #e2e8f0;border-radius:8px;">无图片</div>'

        # 每个图片+按钮各自一列，保证按钮在对应图片正下方居中
        douyin_img_tag = f'<img src="{douyin_img_url}" onclick="openModal(this.src)" style="width:{IMG_SIZE}px;height:{IMG_SIZE}px;object-fit:cover;border-radius:8px;border:2px solid #e2e8f0;cursor:pointer;">'
        right_content = f'''
        <div style="display:flex;flex-direction:column;align-items:center;">
            <div style="text-align:center;margin-bottom:8px;">
                <span class="score {score_class}" style="font-size:28px;font-weight:700;">{best_pair_score:.2f}</span>
                <span style="font-size:13px;color:#a0aec0;margin-left:6px;">相似度</span>
            </div>
            <div style="display:flex;gap:28px;">
                <div style="display:flex;flex-direction:column;align-items:center;">
                    {douyin_img_tag}
                    <a href="{douyin_url}" target="_blank" class="link-btn douyin" style="margin-top:10px;">🎵 打开抖音款</a>
                </div>
                <div style="display:flex;flex-direction:column;align-items:center;">
                    {tmall_tag}
                    <a href="{tmall_url}" target="_blank" class="link-btn tmall" style="margin-top:10px;">🏷️ 打开天猫款</a>
                    <a href="{detail_file_map.get(best_tmall_pid, '#')}" target="_blank" class="link-btn douyin" style="margin-top:6px;font-size:13px;padding:6px 14px;background:#5a67d8;">📋 查看所有相似抖音款</a>
                </div>
            </div>
            <div style="margin-top:8px;font-size:12px;color:#a0aec0;">商品ID: {best_tmall_pid} · 📸 {len(douyin_images)}张图 · 🏷️ {len(matches)}个匹配</div>
        </div>'''
        all_imgs_attrs = f'data-dy-imgs=\'{all_dy_imgs}\' data-tm-imgs=\'{all_tm_imgs}\' data-best-idx="{best_dy_idx}"'
    else:
        first_dy = douyin_images[0] if douyin_images else ''
        dy_tag = f'<img src="{_local_to_url(first_dy)}" onclick="openModal(this.src)" style="width:{IMG_SIZE}px;height:{IMG_SIZE}px;object-fit:cover;border-radius:8px;border:2px solid #e2e8f0;cursor:pointer;">' if first_dy else f'<div style="width:{IMG_SIZE}px;height:{IMG_SIZE}px;display:flex;align-items:center;justify-content:center;color:#a0aec0;border:1px dashed #e2e8f0;border-radius:8px;">无图片</div>'
        douyin_url = douyin_url_tpl.replace('{product_id}', douyin_id)
        import json as _json
        all_dy_imgs = _json.dumps([_local_to_url(p) for p in douyin_images])

        right_content = f'''
        <div style="display:flex;flex-direction:column;align-items:center;">
            <div style="text-align:center;margin-bottom:8px;">
                <span style="font-size:28px;color:#fc8181;font-weight:700;">✕</span>
                <span style="font-size:13px;color:#a0aec0;margin-left:6px;">未匹配</span>
            </div>
            <div style="display:flex;align-items:center;gap:24px;">
                {dy_tag}
                <div style="width:{IMG_SIZE}px;height:{IMG_SIZE}px;display:flex;align-items:center;justify-content:center;color:#a0aec0;font-size:13px;border:1px dashed #e2e8f0;border-radius:8px;">无匹配</div>
            </div>
            <div style="display:flex;gap:10px;margin-top:12px;">
                <a href="{douyin_url}" target="_blank" class="link-btn douyin">🎵 打开抖音款</a>
            </div>
        </div>'''
        extra_info = ''
        all_imgs_attrs = f'data-dy-imgs=\'{all_dy_imgs}\' data-tm-imgs="[]" data-best-idx="0"'

    # ====== 指标数据（左侧表格展示，不超过一半宽度） ======
    metrics_html = ''
    if metrics:
        rows = ''
        priority = ['商品', '关联店铺', '品牌名称', '销售额', '销量', '好评率', '排名', '评分', '佣金率']
        shown = set()
        for pk in priority:
            if pk in metrics and metrics[pk] and metrics[pk] != 'nan':
                v = str(metrics[pk])[:80]
                rows += f'<tr><th style="color:#718096;font-weight:400;font-size:12px;padding:2px 8px 2px 0;white-space:nowrap;text-align:left;width:1px;">{pk}</th><td style="color:#333;font-weight:500;font-size:13px;padding:2px 0;">{v}</td></tr>'
                shown.add(pk)
        for k, v in metrics.items():
            if k in shown or not v or v == 'nan': continue
            v = str(v)[:80]
            rows += f'<tr><th style="color:#718096;font-weight:400;font-size:12px;padding:2px 8px 2px 0;white-space:nowrap;text-align:left;width:1px;">{k}</th><td style="color:#333;font-size:13px;padding:2px 0;">{v}</td></tr>'
        if rows:
            metrics_html = f'<table style="width:100%;border-collapse:collapse;">{rows}</table>'

    # ====== 卡片数据属性 ======
    shop_name = metrics.get('关联店铺', '')
    prod_name = metrics.get('商品', '')
    brand_name = metrics.get('品牌名称', '')
    video_cnt = metrics.get('带货视频', '0')
    daren_cnt = metrics.get('带货达人', '0')
    tmall_id = best_tmall_pid if best_tmall_pid else ''
    import html as _html
    data_extra = (
        f'data-shop="{_html.escape(shop_name)}" '
        f'data-product="{_html.escape(prod_name)}" '
        f'data-brand="{_html.escape(brand_name)}" '
        f'data-video="{video_cnt}" '
        f'data-daren="{daren_cnt}" '
        f'data-tmall-id="{_html.escape(tmall_id)}"'
    )

    # ====== 卡片 ======
    return f'''
    <div class="product-card" data-rank="{idx+1}" data-match-type="{match_type}" data-pid="{douyin_id}" data-score="{best_pair_score}" {data_extra} {all_imgs_attrs}>
        <div class="card-header">
            <span class="id">📦 抖音款式 ID: {douyin_id}</span>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                <span class="view-all-link" onclick="showAllImages(this.parentElement.parentElement.parentElement)">📷 查看所有图片</span>
                {badge_html}
            </div>
        </div>
        <div class="card-body">
            <div style="display:flex;gap:16px;align-items:stretch;">
                <div style="flex:1;min-width:140px;max-width:50%;display:flex;flex-direction:column;justify-content:center;">
                    {metrics_html}
                </div>
                <div style="flex-shrink:0;text-align:center;">
                    {right_content}
                </div>
            </div>
        </div>
    </div>'''




