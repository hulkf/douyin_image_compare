"""Flask Web 应用 - 配置管理、对比运行、报告查看"""

import os
import json
import re
import time
import threading
import logging
from pathlib import Path

from flask import (
    Flask, render_template, request, jsonify, send_from_directory,
    redirect, url_for, send_file, abort, Response
)

from config_manager import load_config, save_config, get_default_config
from comparer import ComparisonEngine
from db import Database
import download_utils

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), 'app.log'),
            encoding='utf-8'
        )
    ]
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Flask App 初始化
# ---------------------------------------------------------------------------
app = Flask(__name__)
app.config['SECRET_KEY'] = 'douyin-compare-secret-key'
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # 50MB

# 全局变量
current_config = load_config()
comparison_thread = None
background_engine = None

# 报告生成进度
report_gen_progress = {'running': False, 'current': 0, 'total': 100, 'message': ''}
report_gen_lock = threading.Lock()

# 简单内存缓存（减少重复 API 查询延迟）
_api_cache = {}
_api_cache_lock = threading.Lock()
API_CACHE_TTL = 5  # 秒


# ---------------------------------------------------------------------------
# 全局错误处理：API 路由永远返回 JSON，不返回 HTML 错误页
# ---------------------------------------------------------------------------
from flask import Response as FlaskResponse

@app.errorhandler(404)
def not_found(e):
    return jsonify({'success': False, 'error': '接口不存在'}), 404

@app.errorhandler(405)
def method_not_allowed(e):
    return jsonify({'success': False, 'error': '请求方法不允许'}), 405

@app.errorhandler(500)
def server_error(e):
    return jsonify({'success': False, 'error': f'服务器内部错误: {str(e)}'}), 500


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _reload_config():
    """重新读取配置"""
    global current_config
    current_config = load_config()


def _get_results_dir():
    return current_config.get('paths', {}).get(
        'results_output_dir',
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'results')
    )


def _get_reports_dir():
    return current_config.get('paths', {}).get(
        'report_output_dir',
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'reports')
    )


def _api_cache_get(key):
    """获取缓存，命中且未过期则返回，否则 None"""
    with _api_cache_lock:
        entry = _api_cache.get(key)
        if entry and (time.time() - entry['time']) < API_CACHE_TTL:
            return entry['data']
        return None


def _api_cache_set(key, data):
    """写入缓存"""
    with _api_cache_lock:
        _api_cache[key] = {'data': data, 'time': time.time()}
    # 控制缓存大小：超过 200 条时清理最旧的 50%
    if len(_api_cache) > 200:
        with _api_cache_lock:
            items = sorted(_api_cache.items(), key=lambda x: x[1]['time'])
            for k, _ in items[:len(items)//2]:
                del _api_cache[k]


# ---------------------------------------------------------------------------
# 页面路由
# ---------------------------------------------------------------------------
@app.route('/')
def index():
    """首页"""
    _reload_config()
    return render_template('index.html', config=current_config)


@app.route('/config', methods=['GET', 'POST'])
def config_page():
    """配置页面"""
    _reload_config()

    if request.method == 'POST':
        new_config = {
            "aliyun": {
                "access_key_id": request.form.get('aliyun_access_key_id', '').strip(),
                "access_key_secret": request.form.get('aliyun_access_key_secret', '').strip(),
                "instance_name": request.form.get('aliyun_instance_name', '').strip(),
                "region": request.form.get('aliyun_region', 'cn-shanghai').strip(),
                "endpoint": request.form.get('aliyun_endpoint', 'imagesearch.cn-shanghai.aliyuncs.com').strip(),
            },
            "paths": {
                "tmall_images_dir": request.form.get('tmall_images_dir', '').strip(),
                "douyin_images_dir": request.form.get('douyin_images_dir', '').strip(),
                "report_output_dir": request.form.get('report_output_dir', _get_reports_dir()).strip(),
                "results_output_dir": request.form.get('results_output_dir', _get_results_dir()).strip(),
            },
            "excel": {
                "file_path": request.form.get('excel_file_path', '').strip(),
                "id_column": request.form.get('excel_id_column', '').strip(),
            },
            "search": {
                "similarity_threshold": float(request.form.get('similarity_threshold', 0.6)),
                "max_results_per_image": int(request.form.get('max_results_per_image', 10)),
                "delay_between_requests": float(request.form.get('delay_between_requests', 0.1)),
                "max_concurrency": int(request.form.get('max_concurrency', 5)),
                "resize_images": request.form.get('resize_images') == '1',
                "resize_max_dimension": int(request.form.get('resize_max_dimension', 800)),
                "supported_formats": [".jpg", ".jpeg", ".png", ".webp", ".bmp"],
            },
            "product_urls": {
                "douyin_template": request.form.get('douyin_template', 'https://www.douyin.com/product/{product_id}').strip(),
                "tmall_template": request.form.get('tmall_template', 'https://detail.tmall.com/item.htm?id={product_id}').strip(),
            }
        }
        save_config(new_config)
        _reload_config()
        return redirect(url_for('config_page'))

    return render_template('config.html', config=current_config)


@app.route('/run')
def run_page():
    """运行对比页面"""
    _reload_config()
    return render_template('run.html', config=current_config)


@app.route('/browse')
def browse_page():
    """SQLite 数据浏览页面（高性能分页+筛选）"""
    _reload_config()
    db = Database()
    runs = db.list_runs()
    return render_template('browse.html', config=current_config, runs=runs)


@app.route('/reports')
def reports_list():
    """报告列表页面（标注 SQLite 已导入的报告）"""
    _reload_config()
    reports_dir = _get_reports_dir()
    results_dir = _get_results_dir()
    reports = []

    # 收集已导入 SQLite 的 run_id
    db = Database()
    imported_ids = set()
    try:
        imported_ids = {r['run_id'] for r in db.list_runs()}
    except Exception:
        pass

    # 扫描 results/ 目录获取所有结果文件的时间戳
    result_ts_set = set()
    if os.path.exists(results_dir):
        for f in os.listdir(results_dir):
            m = re.search(r'results_(\d{8}_\d{6})', f)
            if m:
                result_ts_set.add(m.group(1))

    if os.path.exists(reports_dir):
        for fname in sorted(os.listdir(reports_dir), reverse=True):
            if fname.endswith('.html'):
                fpath = os.path.join(reports_dir, fname)
                mtime = os.path.getmtime(fpath)
                size = os.path.getsize(fpath)
                # 从报告文件名提取时间戳
                m = re.search(r'report_(\d{8}_\d{6})', fname)
                report_ts = m.group(1) if m else None

                # 推断对应的 run_id（结果文件比报告早几秒生成）
                matched_run_id = None
                if report_ts and result_ts_set:
                    if report_ts in result_ts_set:
                        matched_run_id = report_ts
                    else:
                        # 模糊匹配：找最早的结果时间戳 ≤ 报告时间戳（5分钟窗口）
                        from datetime import datetime
                        try:
                            rpt_dt = datetime.strptime(report_ts, '%Y%m%d_%H%M%S')
                            candidates = []
                            for rts in result_ts_set:
                                try:
                                    res_dt = datetime.strptime(rts, '%Y%m%d_%H%M%S')
                                    diff = (rpt_dt - res_dt).total_seconds()
                                    if 0 <= diff <= 300:  # 5分钟内
                                        candidates.append((diff, rts))
                                except ValueError:
                                    pass
                            if candidates:
                                candidates.sort()
                                matched_run_id = candidates[0][1]
                        except ValueError:
                            pass

                has_sqlite = matched_run_id and matched_run_id in imported_ids
                # 即使时间戳不匹配，只要 SQLite 有数据，view_report 也会自动兜底到最新 run
                has_sqlite = has_sqlite or bool(imported_ids)
                reports.append({
                    'filename': fname,
                    'path': fpath,
                    'mtime': mtime,
                    'size': size,
                    'has_sqlite': has_sqlite,
                    'run_id': matched_run_id or '',
                })

    return render_template('reports.html', reports=reports)


@app.route('/report/<path:filename>')
def view_report(filename):
    """
    查看报告（优先 SQLite 动态渲染，降级为静态 HTML）。

    动态模式：从 SQLite 查询数据，服务器端分页/筛选，按需加载。
    静态模式：读取旧版本生成的完整 HTML 文件，注入下载工具栏后返回。
    """
    reports_dir = _get_reports_dir()
    safe_path = os.path.normpath(os.path.join(reports_dir, filename))
    if not safe_path.startswith(os.path.normpath(reports_dir)):
        abort(403)
    if not os.path.exists(safe_path):
        abort(404)

    # ── 优先 SQLite 动态渲染 ──
    _reload_config()

    # 收集所有已导入的 run
    db = Database()
    all_runs = []
    imported_ids = set()
    try:
        all_runs = db.list_runs()
        imported_ids = {r['run_id'] for r in all_runs}
    except Exception:
        pass

    # 确定 run_id：查询参数 > 文件名模糊匹配 > 最新导入的 run
    run_id = request.args.get('run_id', '') or ''
    run_id = run_id.strip()
    if not run_id:
        m = re.search(r'report_(\d{8}_\d{6})', filename)
        if m:
            report_ts = m.group(1)
            # 精确匹配
            if report_ts in imported_ids:
                run_id = report_ts
            else:
                # 模糊匹配：找最早的结果（5分钟窗口）
                from datetime import datetime
                try:
                    rpt_dt = datetime.strptime(report_ts, '%Y%m%d_%H%M%S')
                    candidates = []
                    for rid in imported_ids:
                        try:
                            res_dt = datetime.strptime(rid, '%Y%m%d_%H%M%S')
                            diff = (rpt_dt - res_dt).total_seconds()
                            if 0 <= diff <= 600:
                                candidates.append((diff, rid))
                        except ValueError:
                            pass
                    if candidates:
                        candidates.sort()
                        run_id = candidates[0][1]
                except ValueError:
                    pass

    # 仍未匹配到但 SQLite 中有数据 → 用最新 run 作为兜底
    if not run_id and imported_ids:
        if all_runs:
            run_id = all_runs[0]['run_id']  # list_runs 已按 id DESC 排序
        else:
            run_id = sorted(imported_ids, reverse=True)[0]

    # 有 run_id 且在 SQLite 中 → 渲染动态模板
    if run_id and run_id in imported_ids:
        # 预计算统计数据（避免前端额外 API 调用）
        pre_stats = None
        try:
            pre_stats = db.get_stats(run_id)
        except Exception:
            pass
        return render_template(
            'report_viewer.html',
            config=current_config,
            run_id=run_id,
            all_runs=all_runs,
            filename=filename,
            pre_stats=pre_stats,
        )

    # ── 降级：静态 HTML（SQLite 完全为空时） ──
    with open(safe_path, 'r', encoding='utf-8') as f:
        html = f.read()

    import html as _html
    safe_filename = _html.escape(filename)
    import json as _json
    js_filename = _json.dumps(filename)

    toolbar = f'''
    <!-- ── 下载工具栏 ── -->
    <div id="downloadToolbar" style="
        position:fixed; top:0; left:0; right:0; z-index:99999;
        background:linear-gradient(135deg,#1a1a2e 0%,#0f3460 100%);
        color:#fff; padding:8px 24px;
        display:flex; align-items:center; justify-content:space-between;
        box-shadow:0 2px 12px rgba(0,0,0,0.35);
        font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;
    ">
        <div style="display:flex; align-items:center; gap:12px;">
            <span style="font-size:15px; font-weight:600;">📄 报告</span>
            <span style="font-size:13px; color:#a0aec0; max-width:400px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">{safe_filename}</span>
        </div>
        <div style="display:flex; align-items:center; gap:8px;">
            <button onclick="downloadReport('html')" style="
                padding:7px 16px; background:#48bb78; color:#fff; border:none;
                border-radius:6px; font-size:13px; font-weight:600; cursor:pointer;
                transition:opacity 0.2s;
            " onmouseover="this.style.opacity='0.85'" onmouseout="this.style.opacity='1'">📥 下载 HTML</button>
            <button onclick="downloadReport('pdf')" style="
                padding:7px 16px; background:#4299e1; color:#fff; border:none;
                border-radius:6px; font-size:13px; font-weight:600; cursor:pointer;
                transition:opacity 0.2s;
            " onmouseover="this.style.opacity='0.85'" onmouseout="this.style.opacity='1'">📥 下载 PDF</button>
            <button onclick="downloadReport('zip')" style="
                padding:7px 16px; background:#805ad5; color:#fff; border:none;
                border-radius:6px; font-size:13px; font-weight:600; cursor:pointer;
                transition:opacity 0.2s;
            " onmouseover="this.style.opacity='0.85'" onmouseout="this.style.opacity='1'">📦 下载 ZIP</button>
        </div>
    </div>
    <style>
        body {{ padding-top: 50px !important; }}
        #downloadToolbar + * {{ margin-top: 0; }}
    </style>
    <script>
    var REPORT_FILENAME = {js_filename};

    async function downloadReport(format) {{
        var btn = event.target;
        var orig = btn.textContent;
        btn.textContent = '⏳ 处理中...';
        btn.disabled = true;
        try {{
            var resp = await fetch('/api/report/' + encodeURIComponent(REPORT_FILENAME) + '/download?format=' + format);
            if (!resp.ok) {{
                var errText = await resp.text().catch(function() {{ return '未知错误'; }});
                throw new Error(errText);
            }}
            var blob = await resp.blob();
            var disp = resp.headers.get('Content-Disposition') || '';
            var match = disp.match(/filename[^;=\\n]*=((['"]).*?\\2|[^;\\n]*)/);
            var fname = match ? match[1].replace(/['"]/g, '') : ('report.' + (format === 'html' ? 'html' : format));
            var url = URL.createObjectURL(blob);
            var a = document.createElement('a');
            a.href = url;
            a.download = fname;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(url);
        }} catch (err) {{
            alert('下载失败: ' + err.message);
        }} finally {{
            btn.textContent = orig;
            btn.disabled = false;
        }}
    }}
    </script>
    '''

    html = html.replace('<body>', '<body>' + toolbar)
    return html


@app.route('/api/report/<filename>/download')
def download_report(filename):
    """
    下载报告（自包含HTML / PDF / ZIP）。
    通过 format 查询参数指定格式：html | pdf | zip
    """
    format_type = request.args.get('format', 'html').lower()
    if format_type not in ('html', 'pdf', 'zip'):
        return jsonify({'success': False, 'error': '不支持的格式，请使用 html / pdf / zip'}), 400

    reports_dir = _get_reports_dir()
    safe_path = os.path.normpath(os.path.join(reports_dir, filename))
    if not safe_path.startswith(os.path.normpath(reports_dir)):
        return jsonify({'success': False, 'error': '非法路径'}), 403
    if not os.path.exists(safe_path):
        return jsonify({'success': False, 'error': '文件不存在'}), 404

    filename_noext = os.path.splitext(filename)[0]

    if format_type == 'html':
        # ── 自包含 HTML（图片缩放到显示尺寸后嵌入）──
        try:
            tmp_path, img_count, total_mb, truncated = download_utils.create_self_contained_html(safe_path)
            return send_file(
                tmp_path,
                mimetype='text/html',
                as_attachment=True,
                download_name=f'{filename_noext}_self-contained.html',
            )
        except Exception as e:
            logger.exception('生成自包含HTML失败')
            return jsonify({'success': False, 'error': f'生成HTML失败: {str(e)}'}), 500

    elif format_type == 'zip':
        # ── ZIP 打包（原图）──
        try:
            zip_path, zip_name, img_count, total_mb = download_utils.create_report_zip(safe_path)
            return send_file(
                zip_path,
                mimetype='application/zip',
                as_attachment=True,
                download_name=zip_name,
            )
        except Exception as e:
            logger.exception('打包ZIP失败')
            return jsonify({'success': False, 'error': f'打包ZIP失败: {str(e)}'}), 500

    elif format_type == 'pdf':
        # ── PDF 生成（通过访问页面生成PDF，无需嵌入图片）──
        try:
            server_url = request.host_url.rstrip('/')
            pdf_bytes = download_utils.convert_report_to_pdf(
                safe_path, server_base_url=server_url, timeout_ms=300000
            )
            return Response(
                pdf_bytes,
                mimetype='application/pdf',
                headers={
                    'Content-Disposition': f'attachment; filename="{filename_noext}.pdf"',
                }
            )
        except ImportError:
            return jsonify({
                'success': False,
                'error': 'PDF生成需要 Playwright，请运行: pip install playwright && python -m playwright install chromium'
            }), 500
        except Exception as e:
            logger.exception('生成PDF失败')
            return jsonify({'success': False, 'error': f'生成PDF失败: {str(e)}'}), 500


@app.route('/api/report/<filename>', methods=['DELETE'])
def delete_report(filename):
    """删除单个报告文件"""
    reports_dir = _get_reports_dir()
    safe_path = os.path.normpath(os.path.join(reports_dir, filename))
    if not safe_path.startswith(os.path.normpath(reports_dir)):
        return jsonify({'success': False, 'error': '非法路径'}), 403
    if not os.path.exists(safe_path):
        return jsonify({'success': False, 'error': '文件不存在'}), 404
    try:
        os.remove(safe_path)
        return jsonify({'success': True, 'message': f'已删除 {filename}'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/reports/all', methods=['DELETE'])
def delete_all_reports():
    """删除所有报告文件"""
    reports_dir = _get_reports_dir()
    deleted = 0
    errors = []
    if os.path.exists(reports_dir):
        for fname in os.listdir(reports_dir):
            if fname.endswith('.html'):
                try:
                    os.remove(os.path.join(reports_dir, fname))
                    deleted += 1
                except Exception as e:
                    errors.append(f'{fname}: {e}')
    msg = f'已删除 {deleted} 个报告'
    if errors:
        msg += f'，{len(errors)} 个失败'
    return jsonify({'success': True, 'message': msg, 'deleted': deleted})


@app.route('/api/regenerate_report', methods=['POST'])
def regenerate_report():
    """基于最近一次对比结果JSON重新生成报告（后台线程，前端轮询进度）"""
    global report_gen_progress

    with report_gen_lock:
        if report_gen_progress.get('running'):
            return jsonify({'success': False, 'error': '已有报告正在生成中'}), 400
        report_gen_progress = {'running': True, 'current': 0, 'total': 100, 'message': '准备中...'}

    _reload_config()
    results_dir = _get_results_dir()
    result_files = []
    if os.path.exists(results_dir):
        for f in os.listdir(results_dir):
            if f.startswith('results_') and f.endswith('.json'):
                result_files.append(os.path.join(results_dir, f))
    if not result_files:
        with report_gen_lock:
            report_gen_progress['running'] = False
        return jsonify({'success': False, 'error': '没有找到已保存的对比结果'}), 404
    latest = max(result_files, key=os.path.getmtime)
    try:
        with open(latest, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        with report_gen_lock:
            report_gen_progress['running'] = False
        return jsonify({'success': False, 'error': f'读取结果文件失败: {e}'}), 500
    results = data.get('results', [])
    if not results:
        with report_gen_lock:
            report_gen_progress['running'] = False
        return jsonify({'success': False, 'error': '结果文件中没有数据'}), 400

    def _run():
        global report_gen_progress
        import importlib, report_builder
        importlib.reload(report_builder)
        from report_builder import generate_report
        try:
            def cb(cur, tot, msg):
                with report_gen_lock:
                    report_gen_progress['current'] = cur
                    report_gen_progress['total'] = tot
                    report_gen_progress['message'] = msg
            report_path = generate_report(results, current_config, progress_callback=cb)
            filename = os.path.basename(report_path)
            with report_gen_lock:
                report_gen_progress.update(
                    running=False, current=report_gen_progress['total'],
                    message=f'报告已生成: {filename}',
                    done=True, filename=filename,
                    success=True
                )
        except Exception as e:
            logger.exception("后台生成报告失败")
            with report_gen_lock:
                report_gen_progress.update(
                    running=False, done=True, success=False,
                    message=f'生成报告失败: {str(e)}'
                )

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return jsonify({'success': True, 'message': '报告正在生成中...'})


@app.route('/api/report_progress')
def get_report_progress():
    """获取报告生成进度"""
    global report_gen_progress
    with report_gen_lock:
        return jsonify(report_gen_progress)


# ---------------------------------------------------------------------------
# API 接口
# ---------------------------------------------------------------------------
@app.route('/api/progress')
def get_progress():
    """获取当前对比进度"""
    global background_engine
    if background_engine:
        progress = background_engine.progress
    else:
        # 尝试从文件读取
        progress_file = os.path.join(_get_results_dir(), 'current_progress.json')
        if os.path.exists(progress_file):
            try:
                with open(progress_file, 'r', encoding='utf-8') as f:
                    progress = json.load(f)
            except Exception:
                progress = {'status': 'idle', 'message': '无运行中的任务'}
        else:
            progress = {'status': 'idle', 'message': '无运行中的任务'}
    return jsonify(progress)


@app.route('/api/run', methods=['POST'])
def start_comparison():
    """启动对比任务（后台线程）"""
    global comparison_thread, background_engine

    if comparison_thread and comparison_thread.is_alive():
        return jsonify({'success': False, 'error': '已有对比任务正在进行中'}), 400

    # 清理上次残留进度文件，确保新任务状态干净
    for f in ['current_progress.json', 'stop_flag.txt']:
        fp = os.path.join(_get_results_dir(), f)
        if os.path.exists(fp):
            try:
                os.remove(fp)
            except Exception:
                pass

    _reload_config()

    # 验证必要配置
    aliyun = current_config.get('aliyun', {})
    if not aliyun.get('access_key_id') or not aliyun.get('access_key_secret'):
        return jsonify({'success': False, 'error': '请先配置阿里云AccessKey'}), 400
    if not aliyun.get('instance_name'):
        return jsonify({'success': False, 'error': '请先填写阿里云图像搜索实例名称(InstanceName)'}), 400

    douyin_dir = current_config.get('paths', {}).get('douyin_images_dir', '')
    if not douyin_dir or not os.path.exists(douyin_dir):
        return jsonify({'success': False, 'error': f'抖音图片目录不存在: {douyin_dir}'}), 400

    engine = ComparisonEngine(current_config)
    background_engine = engine

    def _run():
        global comparison_thread
        try:
            engine.run()
        finally:
            comparison_thread = None

    comparison_thread = threading.Thread(target=_run, daemon=True)
    comparison_thread.start()

    return jsonify({'success': True, 'message': '对比任务已启动'})


@app.route('/api/stop', methods=['POST'])
def stop_comparison():
    """请求停止当前对比任务"""
    global comparison_thread, background_engine

    if not (comparison_thread and comparison_thread.is_alive()):
        return jsonify({'success': False, 'error': '没有正在运行的对比任务'}), 400

    if background_engine:
        background_engine.stop()
        return jsonify({'success': True, 'message': '已请求停止，正在等待当前图片处理完成...'})

    return jsonify({'success': False, 'error': '引擎状态异常'}), 500


@app.route('/api/generate_report', methods=['POST'])
def generate_partial_report():
    """
    基于当前已查询的局部结果直接生成报告。
    当对比被暂停或有部分结果时调用此接口。
    """
    global background_engine

    _reload_config()

    results = []
    if background_engine:
        results = background_engine.progress.get('results', [])

    # 如果内存中没有，尝试从磁盘加载最近的进度文件
    if not results:
        progress_file = os.path.join(_get_results_dir(), 'current_progress.json')
        if os.path.exists(progress_file):
            try:
                with open(progress_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                results = data.get('results', [])
            except Exception:
                pass

    if not results:
        return jsonify({'success': False, 'error': '没有可用的对比结果数据'}), 400

    try:
        import importlib, report_builder
        importlib.reload(report_builder)
        from report_builder import generate_report
        report_path = generate_report(results, current_config)

        matched_count = sum(1 for r in results if r.get('has_high_similarity'))
        return jsonify({
            'success': True,
            'message': f'报告已生成！基于 {len(results)} 个款式数据，高相似度匹配 {matched_count} 个',
            'report_path': report_path,
            'filename': os.path.basename(report_path),
        })
    except Exception as e:
        logger.exception("生成报告失败")
        return jsonify({'success': False, 'error': f'生成报告失败: {str(e)}'}), 500


@app.route('/api/reset', methods=['POST'])
def force_reset():
    """强制重置所有状态（卡死时使用）"""
    global comparison_thread, background_engine

    results_dir = _get_results_dir()
    for f in ['current_progress.json', 'stop_flag.txt']:
        fp = os.path.join(results_dir, f)
        if os.path.exists(fp):
            try:
                os.remove(fp)
            except Exception:
                pass

    # 也尝试设置停止标记让后台线程退出
    if background_engine and comparison_thread and comparison_thread.is_alive():
        background_engine.stop()

    comparison_thread = None
    background_engine = None
    logger.warning("用户强制重置状态")
    return jsonify({'success': True, 'message': '已强制重置，可以重新开始'})


@app.route('/api/test_connection', methods=['POST'])
def test_connection():
    """测试阿里云连接"""
    _reload_config()
    from image_search import AlibabaImageSearch
    searcher = AlibabaImageSearch(current_config)
    success, msg = searcher.test_connection()
    return jsonify({'success': success, 'message': msg})


@app.route('/api/scan_stats')
def scan_stats():
    """扫描统计信息（预览目录内容）"""
    _reload_config()
    from scanner import scan_douyin_images, scan_tmall_images
    from excel_data import load_excel_data

    douyin_dir = current_config.get('paths', {}).get('douyin_images_dir', '')
    tmall_dir = current_config.get('paths', {}).get('tmall_images_dir', '')
    excel_path = current_config.get('excel', {}).get('file_path', '')

    stats = {}

    if douyin_dir and os.path.exists(douyin_dir):
        douyin_data = scan_douyin_images(douyin_dir)
        stats['douyin'] = {
            'product_count': len(douyin_data),
            'image_count': sum(len(v) for v in douyin_data.values()),
            'directory': douyin_dir,
        }
    else:
        stats['douyin'] = {'product_count': 0, 'image_count': 0, 'directory': douyin_dir}

    if tmall_dir and os.path.exists(tmall_dir):
        tmall_data = scan_tmall_images(tmall_dir)
        stats['tmall'] = {
            'product_count': len(tmall_data),
            'directory': tmall_dir,
        }
    else:
        stats['tmall'] = {'product_count': 0, 'directory': tmall_dir}

    if excel_path and os.path.exists(excel_path):
        try:
            excel_data = load_excel_data(excel_path)
            stats['excel'] = {
                'record_count': len(excel_data),
                'file_path': excel_path,
            }
        except Exception as e:
            stats['excel'] = {'record_count': 0, 'file_path': excel_path, 'error': str(e)}
    else:
        stats['excel'] = {'record_count': 0, 'file_path': excel_path}

    return jsonify(stats)


@app.route('/api/excel_columns')
def excel_columns():
    """获取Excel文件的列名"""
    _reload_config()
    excel_path = current_config.get('excel', {}).get('file_path', '')
    from excel_data import get_available_columns
    columns = get_available_columns(excel_path)
    return jsonify({'columns': columns})


@app.route('/api/excel_peek')
def excel_peek():
    """预览Excel前几行数据，帮助诊断ID列"""
    _reload_config()
    excel_path = current_config.get('excel', {}).get('file_path', '')
    from excel_data import peek_excel_data
    data = peek_excel_data(excel_path, n=5)
    return jsonify(data)


# ---------------------------------------------------------------------------
# SQLite 数据查询 API - 高性能筛选/分页
# ---------------------------------------------------------------------------
@app.route('/api/runs')
def api_list_runs():
    """列出已导入 SQLite 的对比运行"""
    db = Database()
    runs = db.list_runs()
    return jsonify({'success': True, 'runs': runs})


@app.route('/api/runs/import', methods=['POST'])
def api_import_run():
    """将最新 JSON 结果导入 SQLite"""
    results_dir = current_config.get('paths', {}).get(
        'results_output_dir',
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'results')
    )
    # 找最新的 results_*.json
    candidates = []
    if os.path.exists(results_dir):
        for f in os.listdir(results_dir):
            if f.startswith('results_') and f.endswith('.json') and 'current_progress' not in f:
                candidates.append(os.path.join(results_dir, f))
    if not candidates:
        return jsonify({'success': False, 'error': '没有可导入的 JSON 结果文件'}), 404

    latest = max(candidates, key=os.path.getmtime)
    db = Database()
    run_id, count = db.import_json_file(latest)
    if run_id:
        return jsonify({
            'success': True, 'message': f'已导入 {run_id} ({count} 个商品)',
            'run_id': run_id, 'count': count
        })
    else:
        return jsonify({'success': False, 'error': '导入失败，请检查日志'}), 500


@app.route('/api/products')
def api_query_products():
    """
    分页查询商品列表。
    查询参数:
      run_id      - 必需，运行ID
      page        - 页码，默认1
      page_size   - 每页条数，默认50，最大200
      min_score   - 最低相似度 0~1
      max_score   - 最高相似度 0~1
      match_type  - matched/partial/none
      shop_name   - 店铺名模糊搜索
      search      - 综合搜索（商品名/店铺/品牌/ID）
      min_video   - 最低带货视频数
      min_daren   - 最低带货达人数
      min_rank    - 最高排名（排名 <= 此值）
      sort_by     - 排序字段
      sort_order  - asc/desc
    """
    run_id = request.args.get('run_id', '')
    if not run_id:
        return jsonify({'success': False, 'error': '缺少 run_id 参数'}), 400

    try:
        page = int(request.args.get('page', 1))
    except ValueError:
        page = 1
    try:
        page_size = int(request.args.get('page_size', 50))
    except ValueError:
        page_size = 50

    # 内存缓存：相同查询参数在 5 秒内命中缓存，避免重复 SQL
    cache_key = f'products:{run_id}:{page}:{page_size}:{request.query_string.decode("utf-8","ignore")}'
    cached = _api_cache_get(cache_key)
    if cached is not None:
        return jsonify(cached)

    # 可选参数
    min_score = request.args.get('min_score')
    max_score = request.args.get('max_score')
    if min_score is not None:
        min_score = float(min_score)
    if max_score is not None:
        max_score = float(max_score)

    db = Database()
    try:
        result = db.query_products(
            run_id=run_id,
            page=page,
            page_size=page_size,
            min_score=min_score,
            max_score=max_score,
            match_type=request.args.get('match_type'),
            shop_name=request.args.get('shop_name'),
            search=request.args.get('search'),
            min_video=request.args.get('min_video', type=int),
            min_daren=request.args.get('min_daren', type=int),
            min_rank=request.args.get('min_rank', type=int),
            sort_by=request.args.get('sort_by', 'best_match_score'),
            sort_order=request.args.get('sort_order', 'desc'),
        )
        _api_cache_set(cache_key, {'success': True, **result})
        return jsonify({'success': True, **result})
    except Exception as e:
        logger.exception('查询商品失败')
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/products/stats')
def api_products_stats():
    """获取指定 run 的统计数据"""
    run_id = request.args.get('run_id', '')
    if not run_id:
        return jsonify({'success': False, 'error': '缺少 run_id 参数'}), 400
    db = Database()
    stats = db.get_stats(run_id)
    if stats is None:
        return jsonify({'success': False, 'error': f'未找到 run_id={run_id}'}), 404
    return jsonify({'success': True, **stats})


@app.route('/api/products/bytmall')
def api_products_by_tmall():
    """查找匹配了指定天猫ID的所有抖音商品（"查看所有相似抖音款"）"""
    run_id = request.args.get('run_id', '')
    tmall_id = request.args.get('tmall_id', '')
    if not run_id or not tmall_id:
        return jsonify({'success': False, 'error': '缺少 run_id 或 tmall_id 参数'}), 400
    db = Database()
    try:
        products = db.query_products_by_tmall(run_id, tmall_id)
        return jsonify({'success': True, 'count': len(products), 'products': products})
    except Exception as e:
        logger.exception('查询bytmall失败')
        return jsonify({'success': False, 'error': str(e)}), 500


# ---------------------------------------------------------------------------
# 图片服务路由 - 用于在报告中显示本地图片
# ---------------------------------------------------------------------------
@app.route('/serve_img/')
def serve_local_image():
    """
    通过完整路径读取本地图片并返回。
    用法: /serve_img/?path=D%3A%5Cpath%5Cto%5Cimage.jpg
    """
    import urllib.parse
    encoded_path = request.args.get('path', '')
    if not encoded_path:
        abort(400, 'Missing path parameter')

    file_path = urllib.parse.unquote(encoded_path)

    norm_path = os.path.normpath(file_path)

    if not os.path.exists(norm_path):
        # 报告中可能保存了旧目录的绝对路径，尝试在当前配置的目录中查找
        # 从文件名中提取商品ID（如 3808500207063269636_2.png → 3808500207063269636）
        filename = os.path.basename(norm_path)
        import re as _re
        id_match = _re.match(r'(\d+)_\d+', filename)
        if id_match:
            product_id = id_match.group(1)
            douyin_dir = current_config.get('paths', {}).get('douyin_images_dir', '')
            tmall_dir = current_config.get('paths', {}).get('tmall_images_dir', '')
            for base_dir in [douyin_dir, tmall_dir]:
                if base_dir:
                    # 尝试 <base>/<product_id>/主图/<filename>
                    candidate = os.path.join(base_dir, product_id, '主图', filename)
                    if os.path.exists(candidate):
                        norm_path = candidate
                        break

    if not os.path.exists(norm_path):
        abort(404, 'File not found')

    return send_file(norm_path)


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------
def _timestamp_to_date(ts):
    """将Unix时间戳转为日期字符串 (Jinja2 filter)"""
    from datetime import datetime
    return datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S')


# 注册 Jinja2 过滤器
app.jinja_env.filters['timestamp_to_date'] = _timestamp_to_date


def ensure_dirs():
    """确保必要的目录存在"""
    for d in [_get_reports_dir(), _get_results_dir()]:
        os.makedirs(d, exist_ok=True)


if __name__ == '__main__':
    ensure_dirs()
    logger.info("=" * 60)
    logger.info("抖音 vs 天猫 款式对比工具")
    logger.info(f"配置文件: {os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')}")
    logger.info(f"报告目录: {_get_reports_dir()}")
    logger.info("启动访问: http://127.0.0.1:5000")
    logger.info("=" * 60)

    # 注意：如果页面打不开，先运行下面命令杀掉旧进程：
    #   taskkill /f /fi "PID gt 0" /fi "IMAGENAME eq python.exe"
    app.run(
        host='127.0.0.1',
        port=5000,
        debug=False,
        use_reloader=False,
        threaded=True,
    )
