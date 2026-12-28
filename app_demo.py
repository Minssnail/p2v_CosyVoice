# -*- coding: utf-8 -*-
"""
演示版 Web 应用（5004 端口 · 数字人零付费演示）
=================================================

与 5003 生产系统（app.py）的关系：

  - 页面模板、前端流程、进度协议与生产**完全一致**（直接复用 templates/ 原文件，
    不做任何演示化改写）；用户需正常注册/登录后使用，账号与 5003 生产系统互通；
  - 数据复用：直接使用生产数据库与生产上传目录（登录后，该用户的音色/数字人
    直接可用）；
  - 所有「花钱」的环节全部本地化/模拟化：
      · 创建数字人  —— 只存照片，跳过 HeyGen 云端建档（真实链路 $1/张）；
      · 创建音色    —— 只归档 WAV，跳过 DashScope/CosyVoice 注册；
      · 视频生成    —— demo_engine 模拟 6 阶段进度，完成后复制历史成片；
  - 产物写入生产 static/outputs 目录（与生产一致的访问路径），但通过
    data/demo_sessions.json 台账登记，演示产物只清台账内的文件，
    绝不动生产成片；账号注销接口在演示版中禁用，防止误删共用账号。

启动方式：run.py --port 5004 --digital-human --demo
"""

import os
from flask import Flask, render_template, request, send_from_directory, redirect, url_for, Response, jsonify, session
from functools import wraps
import re
import uuid
import shutil
import threading
import time
import json

import db
from ppt2video_engine import get_progress, clear_progress
from demo_engine import (build_library, pick_video, run_demo_generation,
                         cleanup_old_outputs, record_demo_session)
# 复用生产 app 的本地工具与目录配置（--demo 启动时 run.py 已通过环境变量把
# 目录切到演示专用位置；无环境变量时即生产路径，本模块不改动任何默认行为）
from app import (convert_to_wav, UPLOAD_FOLDER, OUTPUT_FOLDER,
                 clean_ppt_title, sanitize_download_name,
                 extract_video_meta_and_thumb, format_video_asset_for_api)

# 演示目录对应的前端静态路径前缀。templates/ 与生产完全同一份、硬编码
# /static/uploads 与 /static/outputs，这里仅在演示应用内做映射，不改模板：
#  - 上传相关（PPT 缩略图、数字人照片）在写入 DB 时直接用本前缀
#  - 产物取片由下方的 /static/outputs/<path> shim 路由映射到演示产物目录
UPLOAD_STATIC_PREFIX = '/static/' + os.path.basename(UPLOAD_FOLDER)

app = Flask(__name__)
try:
    from config_local import FLASK_SECRET_KEY
    app.secret_key = FLASK_SECRET_KEY
except ImportError:
    app.secret_key = os.urandom(24).hex()
    print("[WARN][DEMO] 未找到 config_local.py，使用随机 secret_key")

BASE_DIR = os.path.abspath(os.path.dirname(__file__))

# ── 演示环境固定启用数字人功能 ──
DIGITAL_HUMAN_ENABLED = True
# 演示不校验数字人时长占比（无真实成本）：预览接口返回 ratio=1.0、min_dh=0，
# 前端展示"已选 N 页 · 数字人约 Xs / 上限 Ys"但永不拦截提交
DEMO_DH_RATIO_LIMIT = 1.0
DEMO_DH_LIMIT_MIN_DH = 0.0

# 系统默认音色的显示名（让模拟 TTS 阶段的进度文案更真实）
_VOICE_LABELS = {
    'zh-CN-XiaoxiaoNeural': '甜美女生',
    'zh-CN-YunjianNeural': '深沉男生',
    'zero_shot': '临时克隆音色',
}

# 存储正在运行的任务
_tasks = {}


# ─── 登录装饰器 ───

def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return wrapper


def current_user():
    uid = session.get('user_id')
    if uid:
        return db.get_user_by_id(uid)
    return None


# ─── 认证路由 ───

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        user = db.verify_user(username, password)
        if user:
            session['user_id'] = user['id']
            session['display_name'] = user['display_name'] or user['username']
            return redirect(url_for('index'))
        return render_template('login.html', error='用户名或密码错误', tab='login')
    return render_template('login.html')


@app.route('/register', methods=['POST'])
def register():
    username = request.form.get('username', '').strip()
    password = request.form.get('password', '')
    display_name = request.form.get('display_name', '').strip()
    if len(username) < 2:
        return render_template('login.html', error='用户名至少2个字符', tab='register')
    if len(password) < 4:
        return render_template('login.html', error='密码至少4个字符', tab='register')
    try:
        db.create_user(username, password, display_name)
        return render_template('login.html', success='注册成功，请登录', tab='login')
    except ValueError as e:
        return render_template('login.html', error=str(e), tab='register')


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


@app.route('/api/account/delete', methods=['POST'])
@login_required
def delete_account():
    """演示版禁用账号注销：5004 与 5003 共用数据库，防止误删共用账号。"""
    return jsonify({"error": "当前环境不支持注销账号"}), 403


# ─── 音色管理 API（演示版：跳过一切云端注册/注销）───

@app.route('/api/voices', methods=['GET'])
@login_required
def list_voices():
    voices = db.get_user_voices(session['user_id'])
    return jsonify({"voices": voices})


@app.route('/api/voices/create', methods=['POST'])
@login_required
def create_voice():
    voice_name = request.form.get('voice_name', '').strip()
    prompt_text = request.form.get('prompt_text', '').strip()

    if not voice_name:
        return jsonify({"error": "请输入音色名称"}), 400
    if not prompt_text:
        return jsonify({"error": "请输入参考音频中的原话"}), 400
    if 'prompt_wav' not in request.files:
        return jsonify({"error": "请上传参考录音"}), 400

    prompt_file = request.files['prompt_wav']
    if prompt_file.filename == '':
        return jsonify({"error": "请选择录音文件"}), 400

    user_id = session['user_id']
    local_id = db.make_speaker_id(user_id, voice_name)

    # 1. 保存原始上传文件
    temp_path = os.path.join(UPLOAD_FOLDER, f"voice_{local_id}_orig{os.path.splitext(prompt_file.filename)[1]}")
    prompt_file.save(temp_path)

    # 2. 转换为标准WAV格式（纯本地 ffmpeg）
    try:
        prompt_path = convert_to_wav(temp_path)
    except ValueError as e:
        if os.path.exists(temp_path): os.remove(temp_path)
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        if os.path.exists(temp_path): os.remove(temp_path)
        return jsonify({"error": f"音频处理失败: {str(e)}"}), 500

    if prompt_path != temp_path and os.path.exists(temp_path):
        os.remove(temp_path)

    # 3. 归档标准WAV（演示环境仅本地保存，不注册到任何云端/本地语音服务）
    archived_wav_path = os.path.join(UPLOAD_FOLDER, f"voice_{local_id}_std.wav")
    try:
        shutil.copy2(prompt_path, archived_wav_path)
    except Exception as e:
        print(f"[WARN][DEMO] 归档标准WAV失败: {e}")

    if prompt_path != temp_path and os.path.exists(prompt_path):
        os.remove(prompt_path)

    # 4. 写入数据库（dashscope_voice_id 留空 = 未上云）
    try:
        voice = db.add_voice(user_id, voice_name, cosyvoice_speaker_id=local_id,
                             prompt_text=prompt_text, dashscope_voice_id=None)
        print(f"[OK][DEMO] 用户 {user_id} 创建音色(未上云): {voice_name} -> {local_id}")
        return jsonify({"message": f"音色「{voice_name}」创建成功", "voice": voice})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.route('/api/voices/delete', methods=['POST'])
@login_required
def delete_voice():
    voice_id = request.form.get('voice_id', type=int)
    if not voice_id:
        return jsonify({"error": "缺少 voice_id"}), 400

    voice_ids = db.delete_voice(session['user_id'], voice_id)
    if not voice_ids:
        return jsonify({"error": "音色不存在或无权删除"}), 404

    local_id = voice_ids.get("cosyvoice_speaker_id")

    # 演示环境只清理本地归档文件，不调用任何云端注销
    for suffix in ['_std.wav', '_orig.wav', '_orig.mp3', '_orig.m4a']:
        fpath = os.path.join(UPLOAD_FOLDER, f"voice_{local_id}{suffix}")
        if os.path.exists(fpath):
            os.remove(fpath)

    print(f"[DELETE][DEMO] 用户 {session['user_id']} 删除音色: {local_id}")
    return jsonify({"message": "已删除"})


# ─── 数字人管理 API（演示版：跳过 HeyGen 云端建档）───

@app.route('/api/ppt/preview', methods=['POST'])
@login_required
def ppt_preview():
    """PPT 预览：上传 PPTX，导出缩略图 + 提取备注（本地 PowerPoint，零成本）"""
    if 'file' not in request.files:
        return jsonify({"error": "未上传文件"}), 400
    file = request.files['file']
    if file.filename == '' or not file.filename.lower().endswith('.pptx'):
        return jsonify({"error": "请上传 .pptx 文件"}), 400

    preview_session_id = str(uuid.uuid4())[:8]
    temp_dir = os.path.join(UPLOAD_FOLDER, f"temp_{preview_session_id}")
    os.makedirs(temp_dir, exist_ok=True)

    pptx_path = os.path.join(temp_dir, file.filename)
    file.save(pptx_path)

    # 导出缩略图（480x270）
    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        powerpoint = None
        try:
            powerpoint = win32com.client.Dispatch("PowerPoint.Application")
            presentation = powerpoint.Presentations.Open(
                os.path.abspath(pptx_path), ReadOnly=True, WithWindow=False
            )
            for i, slide in enumerate(presentation.Slides):
                img_path = os.path.join(temp_dir, f"{i+1}.png")
                slide.Export(img_path, "PNG", 480, 270)
            presentation.Close()
        finally:
            if powerpoint:
                try:
                    powerpoint.Quit()
                except:
                    pass
            pythoncom.CoUninitialize()
    except Exception as e:
        print(f"[PPT_PREVIEW][DEMO] 缩略图导出失败: {e}")
        return jsonify({"error": f"PPT 解析失败: {str(e)}"}), 500

    # 用 python-pptx 提取备注（时长估算与生产同一函数）
    slides_info = []
    try:
        from pptx import Presentation
        try:
            from heygen.media_adapter import estimate_speech_seconds
        except ImportError:
            def estimate_speech_seconds(t, chars_per_second=4.5, min_seconds=2.0):
                return max(min_seconds, len((t or '').strip()) / chars_per_second)

        prs = Presentation(pptx_path)
        for i, slide in enumerate(prs.slides):
            notes_text = ''
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                notes_text = slide.notes_slide.notes_text_frame.text.strip()
            notes_preview = (notes_text[:80] + '...') if len(notes_text) > 80 else notes_text
            thumbnail_url = f"{UPLOAD_STATIC_PREFIX}/temp_{preview_session_id}/{i+1}.png"
            est = round(estimate_speech_seconds(notes_text), 1) if notes_text else 0.0
            slides_info.append({
                "page": i + 1,
                "thumbnail_url": thumbnail_url,
                "notes": notes_text,
                "notes_preview": notes_preview,
                "char_count": len(notes_text),
                "est_seconds": est,
            })
    except Exception as e:
        print(f"[PPT_PREVIEW][DEMO] 备注提取失败: {e}")
        return jsonify({"error": f"备注提取失败: {str(e)}"}), 500

    total_est = round(sum(s["est_seconds"] for s in slides_info), 1)
    return jsonify({
        "success": True,
        "session_id": preview_session_id,
        "slides": slides_info,
        "total_pages": len(slides_info),
        "total_est_seconds": total_est,
        # 演示环境不限制数字人时长：ratio=1.0（所选即上限）、门槛 0，
        # 前端展示计数但永远不会拦截提交
        "dh_ratio_limit": DEMO_DH_RATIO_LIMIT,
        "dh_limit_seconds": round(total_est * DEMO_DH_RATIO_LIMIT, 1),
        "dh_limit_min_dh": DEMO_DH_LIMIT_MIN_DH,
    })


@app.route('/api/ppt/classify', methods=['POST'])
@login_required
def ppt_classify():
    """智能推荐：本地多模态模型判断版式（与生产一致，失败自动回退启发式）"""
    data = request.get_json(silent=True) or {}
    session_id = str(data.get('session_id', ''))
    if not re.fullmatch(r'[0-9a-f]{1,32}', session_id):
        return jsonify({"error": "session_id 非法"}), 400

    temp_dir = os.path.join(UPLOAD_FOLDER, f"temp_{session_id}")
    if not os.path.isdir(temp_dir):
        return jsonify({"error": "预览会话不存在或已过期，请重新上传"}), 404

    pptx_files = [f for f in os.listdir(temp_dir) if f.lower().endswith('.pptx')]
    if not pptx_files:
        return jsonify({"error": "预览会话缺少源文件，请重新上传"}), 404

    slides = []
    try:
        from pptx import Presentation
        prs = Presentation(os.path.join(temp_dir, pptx_files[0]))
        for i, slide in enumerate(prs.slides):
            notes = ''
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                notes = slide.notes_slide.notes_text_frame.text.strip()
            slides.append({
                "page": i + 1,
                "thumbnail_path": os.path.join(temp_dir, f"{i+1}.png"),
                "notes": notes,
            })
    except Exception as e:
        print(f"[PPT_CLASSIFY][DEMO] 读取讲稿失败: {e}")
        return jsonify({"error": f"读取讲稿失败: {e}"}), 500

    try:
        import slide_classifier
        t0 = time.time()
        results = slide_classifier.classify_slides(slides)
        elapsed = round(time.time() - t0, 1)
    except Exception as e:
        print(f"[PPT_CLASSIFY][DEMO] 分类失败: {e}")
        return jsonify({"success": False, "available": False, "error": str(e)}), 200

    by_model = sum(1 for r in results if r.get("source") == "model")
    recommended = [r["page"] for r in results if r.get("dh_recommended")]
    print(f"[PPT_CLASSIFY][DEMO] {len(results)} 页 / {elapsed}s / 模型判定 {by_model} 页 / 推荐出场 {recommended}")

    return jsonify({
        "success": True,
        "available": by_model > 0,
        "slides": results,
        "recommended_pages": recommended,
        "elapsed": elapsed,
    })


@app.route('/api/digital-human/upload', methods=['POST'])
@login_required
def dh_upload():
    """上传数字人照片（演示版：只存照片，跳过 HeyGen 云端建档，$0）"""
    if 'photo' not in request.files:
        return jsonify({"error": "请上传照片"}), 400
    photo = request.files['photo']
    name = request.form.get('name', '').strip()
    if not name:
        return jsonify({"error": "请输入数字人名称"}), 400
    if photo.filename == '':
        return jsonify({"error": "请选择照片文件"}), 400

    user_id = session['user_id']
    ext = os.path.splitext(photo.filename)[1].lower() or '.png'
    file_id = str(uuid.uuid4())[:8]
    filename = f"dh_u{user_id}_{file_id}{ext}"
    save_path = os.path.join(UPLOAD_FOLDER, filename)
    photo.save(save_path)

    # 创建缩略图（200x200）
    thumb_filename = f"dh_u{user_id}_{file_id}_thumb{ext}"
    thumb_path = os.path.join(UPLOAD_FOLDER, thumb_filename)
    try:
        from PIL import Image
        img = Image.open(save_path)
        img.thumbnail((200, 200), Image.LANCZOS)
        img.save(thumb_path)
    except Exception as e:
        print(f"[DH_UPLOAD][DEMO] 缩略图生成失败: {e}")
        shutil.copy2(save_path, thumb_path)

    # 演示环境：不调用 digital_human.preprocess_photo（真实链路会在 HeyGen 云端建档 $1/张）
    try:
        dh = db.add_digital_human(
            user_id=user_id,
            name=name,
            original_photo_path=f"{UPLOAD_STATIC_PREFIX}/{filename}",
            processed_photo_path="",
            thumbnail_path=f"{UPLOAD_STATIC_PREFIX}/{thumb_filename}"
        )
        print(f"[OK][DEMO] 用户 {user_id} 创建数字人(未云端建档): {name}")
        return jsonify({"message": f"数字人「{name}」创建成功", "digital_human": dh})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.route('/api/digital-human/list', methods=['GET'])
@login_required
def dh_list():
    humans = db.get_user_digital_humans(session['user_id'])
    return jsonify({"digital_humans": humans})


@app.route('/api/digital-human/<int:dh_id>', methods=['DELETE'])
@login_required
def dh_delete(dh_id):
    user_id = session['user_id']
    result = db.delete_digital_human(dh_id, user_id)
    if not result:
        return jsonify({"error": "数字人不存在或无权删除"}), 404

    for key in ['original_photo_path', 'processed_photo_path', 'thumbnail_path']:
        rel_path = result.get(key, '')
        if rel_path:
            abs_path = os.path.join(BASE_DIR, rel_path.lstrip('/'))
            if os.path.exists(abs_path):
                try:
                    os.remove(abs_path)
                except Exception as e:
                    print(f"[DH_DELETE][DEMO] 文件清理失败 {abs_path}: {e}")

    print(f"[DELETE][DEMO] 用户 {user_id} 删除数字人: {result.get('name')}")
    return jsonify({"message": "已删除"})


@app.route('/api/digital-human/<int:dh_id>/default', methods=['POST'])
@login_required
def dh_set_default(dh_id):
    user_id = session['user_id']
    success = db.set_default_digital_human(dh_id, user_id)
    if not success:
        return jsonify({"error": "数字人不存在或无权操作"}), 404
    return jsonify({"message": "已设为默认"})


# ─── 主页面 ───

@app.route('/', methods=['GET', 'POST'])
@login_required
def index():
    if request.method == 'POST':
        if 'file' not in request.files:
            return jsonify({"error": "未上传文件"}), 400
        file = request.files['file']
        if file.filename == '':
            return jsonify({"error": "文件名为空"}), 400

        session_id = str(uuid.uuid4())[:8]
        safe_filename = f"{session_id}_{file.filename}"
        upload_path = os.path.join(UPLOAD_FOLDER, safe_filename)
        file.save(upload_path)

        selected_voice = request.form.get('voice', '')
        video_mode = request.form.get('video_mode', 'studio')

        # ── 数字人参数解析（与生产同一套白名单校验，保证表单契约一致）──
        dh_pages = None
        dh_id_for_log = ''
        if DIGITAL_HUMAN_ENABLED:
            dh_pages_str = request.form.get('dh_pages', '')
            dh_pages = [int(p) for p in dh_pages_str.split(',') if p.strip()] if dh_pages_str else None
            dh_id_for_log = request.form.get('digital_human_id', '')
            if video_mode == 'presenter' and dh_pages:
                from digital_human import POSE_PRESETS
                global_pose = request.form.get('dh_pose', '').strip()
                if global_pose not in POSE_PRESETS:
                    global_pose = ''
                try:
                    ratio = float(request.form.get('dh_height_ratio', '') or 0)
                except ValueError:
                    ratio = 0
                print(f"[DEMO] DH 参数: id={dh_id_for_log}, pages={dh_pages}, "
                      f"pose={global_pose or '默认'}, ratio={ratio or '默认'}")
                # 注：演示不校验数字人时长占比（无真实成本）

        # ── 音色合法性校验（与生产一致）──
        user_id = session['user_id']
        voice_label = _VOICE_LABELS.get(selected_voice, selected_voice or '系统默认')

        if selected_voice.startswith('u'):
            voice_info = db.get_voice_by_speaker_id(user_id, selected_voice)
            if not voice_info:
                return jsonify({"error": "音色不存在或无权使用"}), 403
            voice_label = voice_info.get('voice_name') or voice_label
        elif selected_voice == 'zero_shot':
            if 'prompt_wav' in request.files:
                prompt_file = request.files['prompt_wav']
                if prompt_file.filename != '':
                    prompt_wav_path = os.path.join(UPLOAD_FOLDER, f"prompt_{session_id}_{prompt_file.filename}")
                    prompt_file.save(prompt_wav_path)

        # ── 演示片源选择：按勾选页复用历史成片 ──
        # 勾选第 1 页 → 复用 slide_NEW_trimmed.mp4；勾选第 3 页 → 复用 e2f4dc47_output.mp4
        # DEMO_SAMPLE_PAGE1 / DEMO_SAMPLE_PAGE3 可覆盖默认路径；DEMO_SAMPLE_VIDEO 作兜底样片
        _default_page_samples = {
            1: os.path.join(BASE_DIR, 'static', 'outputs', 'bottom_fix', 'slide_NEW_trimmed.mp4'),
            3: os.path.join(BASE_DIR, 'static', 'outputs', 'e2f4dc47_output.mp4'),
        }
        page_samples = {p: (os.environ.get(f'DEMO_SAMPLE_PAGE{p}', '').strip() or default)
                        for p, default in _default_page_samples.items()}
        picked = None
        for p in sorted(dh_pages or []):
            cand = page_samples.get(p)
            if cand and os.path.isfile(cand):
                picked = cand
                break
        forced = os.environ.get('DEMO_SAMPLE_VIDEO', '').strip()
        if picked is None and forced and os.path.isfile(forced):
            picked = forced
        if picked:
            demo_video = {'session': os.path.basename(picked).split('_')[0],
                          'filename': os.path.basename(picked), 'path': picked,
                          'has_dh': True, 'dh_count': 1, 'total_pages': 0, 'created_at': ''}
            print(f"[DEMO] 使用指定样片: {picked}")
        else:
            library = build_library()
            if not library:
                print("[DEMO] 演示视频库为空")
                return jsonify({"error": "系统暂无可用于演示的历史成片记录"}), 400
            demo_video = pick_video(library, video_mode, len(dh_pages or []))

        # ── 总页数（python-pptx 本地解析，仅用于模拟进度与选片）──
        try:
            from pptx import Presentation
            total_pages = len(Presentation(upload_path).slides)
        except Exception as e:
            print(f"[DEMO] PPT 页数解析失败（用默认值）: {e}")
            total_pages = max(max(dh_pages or [5]), 5)

        output_video_name = f"{session_id}_output.mp4"
        output_video_path = os.path.join(OUTPUT_FOLDER, output_video_name)

        # 演示产物滚动清理（只清台账内登记过的演示文件，绝不动生产成片）
        cleanup_old_outputs()

        try:
            db.create_video_asset(
                user_id=user_id,
                session_id=session_id,
                title=clean_ppt_title(file.filename),
                source_filename=file.filename,
                output_filename=output_video_name,
                video_mode=video_mode,
                voice_name=voice_label,
                slide_count=total_pages,
                status='processing',
            )
        except Exception as e:
            print(f"[WARN][DEMO] 写入视频资产记录失败 ({session_id}): {e}")

        print(f"\n[DEMO] [Web] 用户: {session.get('display_name')} | 任务: {safe_filename} | "
              f"模式: {video_mode} | 音色: {selected_voice} | 样片: {demo_video['filename']}")

        def _run_task():
            success = run_demo_generation(
                output_path=output_video_path,
                session_id=session_id,
                video_mode=video_mode,
                total_pages=total_pages,
                dh_pages=dh_pages or [],
                voice_label=voice_label,
                demo_video=demo_video['path'],
            )
            if success:
                record_demo_session(session_id, output_video_name)
            _tasks[session_id]["success"] = success
            try:
                if success and os.path.isfile(output_video_path):
                    meta = extract_video_meta_and_thumb(output_video_path, OUTPUT_FOLDER, session_id)
                    db.complete_video_asset(
                        session_id=session_id,
                        duration=meta["duration"],
                        file_size=meta["file_size"],
                        thumbnail_path=meta["thumbnail_path"],
                        slide_count=total_pages or None,
                    )
                else:
                    prog = get_progress(session_id) or {}
                    db.fail_video_asset(session_id, prog.get("detail") or "演示视频生成失败")
            except Exception as e:
                print(f"[WARN][DEMO] 更新视频资产状态失败 ({session_id}): {e}")

        t = threading.Thread(target=_run_task, daemon=True)
        _tasks[session_id] = {"thread": t, "output": output_video_name, "success": None}
        t.start()

        return jsonify({"session_id": session_id})

    user = current_user()
    user_id = session['user_id']
    voices = db.get_user_voices(user_id)
    digital_humans = db.get_user_digital_humans(user_id)
    dh_engines, dh_default_engine = [], ''
    try:
        from heygen.pose_map import engine_options
        dh_engines = engine_options()
        from config_local import HEYGEN_CONFIG
        dh_default_engine = HEYGEN_CONFIG.get('default_engine', 'avatar_iii')
    except Exception as e:
        print(f"[WARN][DEMO] 读取数字人模型清单失败: {e}")

    from ppt2video_engine import STUDIO_BG_PRESETS, TTS_STYLE_PRESETS, DASHSCOPE_MODEL
    return render_template('index.html', user=user, voices=voices,
                           digital_humans=digital_humans,
                           dh_engines=dh_engines,
                           dh_default_engine=dh_default_engine,
                           studio_bg_presets=STUDIO_BG_PRESETS,
                           tts_style_presets=TTS_STYLE_PRESETS,
                           allow_tts_switch=True,
                           default_tts_provider='cosyvoice',
                           dashscope_model=DASHSCOPE_MODEL,
                           digital_human_enabled=True)


@app.route('/api/progress/<session_id>')
def progress_stream(session_id):
    """SSE 端点：推送实时进度（与生产同一协议）"""
    def event_stream():
        while True:
            prog = get_progress(session_id)
            task = _tasks.get(session_id, {})

            if prog.get("done"):
                if prog.get("success") and task.get("output"):
                    prog["redirect"] = f"/preview/{task['output']}"
                yield f"data: {json.dumps(prog, ensure_ascii=False)}\n\n"
                if prog.get("done"):
                    clear_progress(session_id)
                    break

            yield f"data: {json.dumps(prog, ensure_ascii=False)}\n\n"
            time.sleep(0.8)

    return Response(event_stream(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/videos', methods=['GET'])
@login_required
def api_list_videos():
    """查询当前登录用户的演示视频资产（只读，不提供删除接口）。"""
    user_id = session['user_id']
    keyword = request.args.get('q', '').strip()
    mode = request.args.get('mode', '').strip().lower()
    try:
        page = int(request.args.get('page', 1))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = int(request.args.get('page_size', 12))
    except (TypeError, ValueError):
        page_size = 12

    data = db.get_user_videos(user_id, keyword=keyword, mode=mode, page=page, page_size=page_size)
    data["items"] = [format_video_asset_for_api(it, OUTPUT_FOLDER) for it in data["items"]]
    data["digital_human_enabled"] = DIGITAL_HUMAN_ENABLED
    return jsonify(data)


@app.route('/preview/<filename>')
@login_required
def preview(filename):
    from ppt2video_engine import STUDIO_BG_PRESETS
    return render_template('preview.html', filename=filename,
                           studio_bg_presets=STUDIO_BG_PRESETS,
                           digital_human_enabled=DIGITAL_HUMAN_ENABLED)


@app.route('/static/outputs/<path:filename>')
def demo_outputs_static(filename):
    """演示产物放在独立 demo_outputs 目录；preview.html（与生产同一份模板）硬编码
    /static/outputs/ 取片，这里仅在演示应用内把该前缀映射到演示产物目录。
    生产 5003 走 Flask 内置 static 路由，互不影响。"""
    return send_from_directory(OUTPUT_FOLDER, filename)


@app.route('/download/<filename>')
@login_required
def download(filename):
    dl_name = sanitize_download_name(request.args.get('name', ''), filename)
    return send_from_directory(OUTPUT_FOLDER, filename, as_attachment=True, download_name=dl_name)


if __name__ == '__main__':
    print("[START][DEMO] 演示服务启动: http://0.0.0.0:5004")
    app.run(host='0.0.0.0', port=5004, debug=True)
