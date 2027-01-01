from flask import Flask, render_template, request, send_from_directory, redirect, url_for, Response, jsonify, session
from functools import wraps
import os
import re
import uuid
import threading
import time
import json
import requests
import subprocess
import shutil

# 引入核心引擎
from ppt2video_engine import run_generation, get_progress, clear_progress, _discover_cosyvoice_instances_tcp_only, TTS_PROVIDER, DASHSCOPE_API_KEY, DASHSCOPE_MODEL, validate_pptx_package
import db

# 数字人功能开关（通过环境变量控制）
DIGITAL_HUMAN_ENABLED = os.environ.get('DIGITAL_HUMAN_ENABLED', '0') == '1'

# 5003 运行时本地/云端语音切换开关（严格隔离：仅 5003 数字人端口且配置了百炼 Key 时启用，5001/5002 恒为 False）
ALLOW_TTS_PROVIDER_SWITCH = DIGITAL_HUMAN_ENABLED and bool(DASHSCOPE_API_KEY)

# 数字人时长占全片总时长的上限比例。数字人按秒计费（Avatar III ~$0.02/秒、
# IV ~$0.10/秒），而 PPT 其余页面只是本地渲染、几乎零成本；限制这个比例
# 可以避免用户一次勾选过多页面导致费用失控。
DH_DURATION_RATIO_LIMIT = float(os.environ.get('DH_DURATION_RATIO_LIMIT', '0.35'))

# 比例限制的生效门槛：**预估的数字人视频时长**超过此值才启用 35% 限制。
# 注意门槛看的是数字人时长而非全片时长——数字人用得少时（6 分钟以内）
# 一律放行，不必受比例约束；只有数字人用量超过 6 分钟时，才额外要求它
# 不超过全片的 35%，把成本真正会失控的场景兜住。
DH_DURATION_LIMIT_MIN_DH = float(os.environ.get('DH_DURATION_LIMIT_MIN_DH', '360'))

def _get_live_instances():
    """获取当前活跃的 CosyVoice 实例（同步版本，用于音色管理）"""
    urls = _discover_cosyvoice_instances_tcp_only()
    if not urls:
        print("[WARN] 未发现任何 CosyVoice 实例")
    return urls

def _upload_temp_audio(filepath):
    """将本地音频上传至 tmpfile.link，获取一个临时直链下载 URL"""
    url = "https://tmpfile.link/api/upload"
    try:
        with open(filepath, "rb") as f:
            files = {"file": f}
            r = requests.post(url, files=files, timeout=30)
            r.raise_for_status()
            res = r.json()
            dl_url = res.get("downloadLink")
            if dl_url:
                print(f"[UPLOAD_TEMP] 上传 tmpfile.link 成功: {dl_url}")
                return dl_url
            else:
                print(f"[UPLOAD_TEMP] 上传 tmpfile.link 失败，未找到 downloadLink: {res}")
    except Exception as e:
        print(f"[UPLOAD_TEMP] 上传 tmpfile.link 异常: {e}")
    return None

app = Flask(__name__)
# 从本地配置读取密钥（config_local.py 不纳入版本控制）
try:
    from config_local import FLASK_SECRET_KEY
    app.secret_key = FLASK_SECRET_KEY
except ImportError:
    app.secret_key = os.urandom(24).hex()
    print("[WARN] 未找到 config_local.py，使用随机 secret_key（重启后 session 会失效）")

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
# 演示版（run.py --demo）通过环境变量使用独立目录，生产不传则保持原路径
UPLOAD_FOLDER = os.environ.get('P2V_UPLOAD_DIR') or os.path.join(BASE_DIR, 'static', 'uploads')
OUTPUT_FOLDER = os.environ.get('P2V_OUTPUT_DIR') or os.path.join(BASE_DIR, 'static', 'outputs')

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(OUTPUT_FOLDER, exist_ok=True)

# 存储正在运行的任务
_tasks = {}

_DEFAULT_VOICE_LABELS = {
    'zh-CN-XiaoxiaoNeural': '甜美女生',
    'zh-CN-YunjianNeural': '深沉男生',
    'zero_shot': '临时克隆',
}


def clean_ppt_title(filename: str) -> str:
    """从原始 PPT 文件名提取干净标题（去除路径与扩展名）。"""
    base = os.path.basename((filename or '').strip())
    stem, _ = os.path.splitext(base)
    return stem.strip() or '未命名视频'


def sanitize_download_name(name: str, fallback: str) -> str:
    """清理下载文件名中的非法路径字符，确保以 .mp4 结尾。"""
    raw = (name or '').strip()
    if not raw:
        return fallback
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', '_', raw).strip(' .')
    if not cleaned:
        return fallback
    if not cleaned.lower().endswith('.mp4'):
        cleaned += '.mp4'
    return cleaned


def extract_video_meta_and_thumb(video_path: str, output_folder: str, thumb_key: str) -> dict:
    """
    提取已生成视频的文件大小、时长（秒）并截取封面缩略图。
    所有外部命令异常均静默降级，绝不影响视频生成主流程。
    """
    meta = {"file_size": 0, "duration": 0.0, "thumbnail_path": ""}
    if not video_path or not os.path.isfile(video_path):
        return meta

    try:
        meta["file_size"] = os.path.getsize(video_path)
    except OSError:
        pass

    # 1. ffprobe 读取视频时长
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", video_path],
            capture_output=True, text=True, encoding="utf-8", timeout=10
        )
        if probe.returncode == 0 and probe.stdout.strip():
            meta["duration"] = round(float(probe.stdout.strip()), 1)
    except Exception as e:
        print(f"[VIDEO_META] ffprobe 获取时长失败 ({thumb_key}): {e}")

    # 2. ffmpeg 截取封面缩略图（宽 320px，优先第 1 秒，不足 1 秒取 0 秒）
    try:
        thumbs_dir = os.path.join(output_folder, "thumbs")
        os.makedirs(thumbs_dir, exist_ok=True)
        safe_key = re.sub(r'[^0-9A-Za-z_\-]', '_', thumb_key or 'thumb')
        thumb_name = f"{safe_key}.jpg"
        thumb_abs = os.path.join(thumbs_dir, thumb_name)
        seek_sec = "1" if meta["duration"] >= 1.5 else "0"
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-ss", seek_sec, "-i", video_path,
            "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "4",
            thumb_abs
        ]
        subprocess.run(cmd, check=True, capture_output=True, timeout=15)
        if os.path.isfile(thumb_abs) and os.path.getsize(thumb_abs) > 0:
            meta["thumbnail_path"] = f"/static/outputs/thumbs/{thumb_name}"
    except Exception as e:
        print(f"[VIDEO_META] 封面抽帧失败 ({thumb_key}): {e}")

    return meta


def format_video_asset_for_api(item: dict, output_folder: str) -> dict:
    """为历史记录 API 补充访问 URL、友好下载名与物理文件存在标记。"""
    out_name = item.get("output_filename") or ""
    file_exists = bool(out_name) and os.path.isfile(os.path.join(output_folder, out_name))
    title = item.get("title") or "未命名视频"
    version_no = int(item.get("version_no") or 1)
    title_count = int(item.get("title_count") or 1)
    dl_stem = f"{title}_v{version_no}" if (title_count > 1 or version_no > 1) else title
    from urllib.parse import quote
    res = dict(item)
    raw_gp = res.get("gen_params")
    if isinstance(raw_gp, str) and raw_gp.strip():
        try:
            res["gen_params"] = json.loads(raw_gp)
        except Exception:
            res["gen_params"] = {}
    elif not isinstance(raw_gp, dict):
        res["gen_params"] = {}
    res["file_exists"] = file_exists
    res["video_url"] = f"/static/outputs/{out_name}" if out_name else ""
    res["preview_url"] = f"/preview/{out_name}" if out_name else ""
    res["download_url"] = f"/download/{out_name}?name={quote(dl_stem + '.mp4')}" if out_name else ""
    return res


# ─── 音频处理工具 ───

def convert_to_wav(input_path, output_path=None):
    """
    将音频文件转换为WAV格式（CosyVoice要求）
    支持: m4a, mp3, ogg, etc. → WAV (16kHz, mono)
    """
    if output_path is None:
        base, ext = os.path.splitext(input_path)
        # 始终用不同文件名，避免 FFmpeg "Output same as Input" 错误
        output_path = f"{base}_std.wav"

    # 如果已经是WAV，检查格式
    if input_path.lower().endswith('.wav'):
        # 验证是否为标准格式
        try:
            probe_cmd = ["ffprobe", "-v", "error", "-show_entries",
                        "stream=codec_name,sample_rate,channels",
                        "-of", "json", input_path]
            result = subprocess.run(probe_cmd, capture_output=True, text=True, encoding="utf-8", timeout=5)
            if result.returncode == 0:
                import json
                info = json.loads(result.stdout)
                if info.get('streams'):
                    stream = info['streams'][0]
                    # 如果已经是16kHz单声道WAV，直接返回
                    if (stream.get('codec_name') == 'pcm_s16le' and
                        stream.get('sample_rate') == '16000' and
                        stream.get('channels') == 1):
                        return input_path
        except:
            pass

    # 执行格式转换
    try:
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", input_path,
            "-ar", "16000",           # 采样率 16kHz
            "-ac", "1",                # 单声道
            "-c:a", "pcm_s16le",       # PCM 16-bit
            output_path
        ]
        subprocess.run(cmd, check=True, capture_output=True, timeout=30)
        return output_path
    except subprocess.TimeoutExpired:
        raise ValueError("音频转换超时，请尝试更短的音频")
    except subprocess.CalledProcessError as e:
        raise ValueError(f"音频转换失败: {e.stderr.decode('utf-8') if e.stderr else '未知错误'}")
    except Exception as e:
        raise ValueError(f"音频处理错误: {str(e)}")


# ─── 登录装饰器 ───

def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return wrapper


def current_user():
    """获取当前登录用户"""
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
        user = db.create_user(username, password, display_name)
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
    """注销账号：验证密码后删除用户及其所有音色数据"""
    password = request.form.get('password', '')
    if not password:
        return jsonify({"error": "请输入密码以确认注销"}), 400

    user_id = session['user_id']
    result = db.delete_user(user_id, password)
    if not result:
        return jsonify({"error": "密码错误，注销失败"}), 403

    voices = result.get('voices', [])
    
    # 1. 尝试从百炼云端删除音色 (若配置了 API Key，且映射了 dashscope_voice_id)
    if DASHSCOPE_API_KEY:
        try:
            from dashscope.audio.tts_v2 import VoiceEnrollmentService
            import dashscope
            dashscope.api_key = DASHSCOPE_API_KEY
            service = VoiceEnrollmentService()
            for v in voices:
                dash_id = v.get('dashscope_voice_id')
                if dash_id:
                    try:
                        print(f"[DASH_DELETE] 注销用户时清理云端音色: {dash_id}...")
                        service.delete_voice(voice_id=dash_id)
                    except Exception as e:
                        print(f"[DASH_DELETE] 云端删除失败 {dash_id}: {e}")
        except Exception as e:
            print(f"[DASH_DELETE] 阿里云百炼服务初始化异常: {e}")
            
    # 2. 尝试从本地 GPU 实例删除
    live_urls = _get_live_instances()
    for v in voices:
        local_id = v.get('cosyvoice_speaker_id')
        for api_url in live_urls:
            try:
                requests.delete(f"{api_url}/api/speakers/{local_id}", timeout=10)
            except:
                pass

    # 3. 清理归档的音频文件
    for v in voices:
        local_id = v.get('cosyvoice_speaker_id')
        for suffix in ['_std.wav', '_orig.wav', '_orig.mp3', '_orig.m4a']:
            fpath = os.path.join(UPLOAD_FOLDER, f"voice_{local_id}{suffix}")
            if os.path.exists(fpath):
                os.remove(fpath)

    username = result['user']['username']
    print(f"[DELETE] [Account] 用户 {username} (ID:{user_id}) 已注销，清理了 {len(voices)} 个音色")

    # 清除 session
    session.clear()
    return jsonify({"message": "账号已注销"})


# ─── 音色管理 API ───

@app.route('/api/voices', methods=['GET'])
@login_required
def list_voices():
    """获取当前用户的音色列表"""
    voices = db.get_user_voices(session['user_id'])
    return jsonify({"voices": voices})


def _register_voice_local(local_id, archived_wav_path, prompt_text):
    """将音色注册到所有活跃的本地 CosyVoice 实例，返回 (成功数, 总实例数, 错误列表)。"""
    errors = []
    live_urls = _get_live_instances()
    if not live_urls:
        return 0, 0, ["未发现任何本地 CosyVoice 实例，请确认语音服务已启动"]

    success_count = 0
    for api_url in live_urls:
        try:
            with open(archived_wav_path, 'rb') as f:
                r = requests.post(
                    f"{api_url}/api/speakers/register",
                    data={"speaker_id": local_id, "prompt_text": prompt_text},
                    files={"prompt_wav": (os.path.basename(archived_wav_path), f, "audio/wav")},
                    timeout=120
                )
                r.raise_for_status()
            success_count += 1
            print(f"[OK] [Voice] 成功注册到 {api_url}")
        except Exception as e:
            err = f"{api_url} 注册失败"
            errors.append(err)
            print(f"[ERROR] [Voice] {err}: {str(e)[:100]}")
    return success_count, len(live_urls), errors


def _register_voice_dashscope(archived_wav_path):
    """将音色注册到阿里云百炼云端，返回 (dashscope_voice_id 或 None, error_msg 或 None)。"""
    if not DASHSCOPE_API_KEY:
        return None, "未配置阿里云百炼 API Key"
    try:
        print(f"[DASH_ENROLL] 正在临时上传音频供百炼注册...")
        temp_url = _upload_temp_audio(archived_wav_path)
        if not temp_url:
            return None, "音频上传临时公网空间失败，请检查网络连接"

        print(f"[DASH_ENROLL] 临时音频 URL: {temp_url}")
        from dashscope.audio.tts_v2 import VoiceEnrollmentService
        import dashscope
        dashscope.api_key = DASHSCOPE_API_KEY
        service = VoiceEnrollmentService()

        model = DASHSCOPE_MODEL or "cosyvoice-v3.5-plus"
        print(f"[DASH_ENROLL] 开始向阿里云百炼注册音色 ({model})...")
        created_voice_id = service.create_voice(
            target_model=model,
            prefix="p2v",
            url=temp_url
        )
        print(f"[DASH_ENROLL] 阿里云百炼注册成功! Voice ID: {created_voice_id}")
        return created_voice_id, None
    except Exception as e:
        print(f"[DASH_ENROLL] 阿里云百炼注册异常: {e}")
        return None, f"阿里云百炼音色注册失败: {str(e)}"


@app.route('/api/voices/create', methods=['POST'])
@login_required
def create_voice():
    """创建新音色：上传 prompt_wav → 注册到提供商并生成归档文件 → 写数据库映射"""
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

    # 2. 转换为标准WAV格式
    try:
        prompt_path = convert_to_wav(temp_path)
        print(f"[CONVERT] [Audio] 音频已转换: {os.path.basename(temp_path)} → {os.path.basename(prompt_path)}")
    except ValueError as e:
        if os.path.exists(temp_path): os.remove(temp_path)
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        if os.path.exists(temp_path): os.remove(temp_path)
        return jsonify({"error": f"音频处理失败: {str(e)}"}), 500

    if prompt_path != temp_path and os.path.exists(temp_path):
        os.remove(temp_path)

    # 3. 保存归档标准WAV物理文件 (命名为稳定的 local ID: voice_u{user_id}_{hash}_std.wav)
    archived_wav_path = os.path.join(UPLOAD_FOLDER, f"voice_{local_id}_std.wav")
    try:
        import shutil
        shutil.copy2(prompt_path, archived_wav_path)
        print(f"[ARCHIVE] 标准WAV已归档: {os.path.basename(archived_wav_path)}")
    except Exception as e:
        print(f"[WARN] 归档标准WAV失败: {e}")

    dashscope_voice_id = None
    reg_msg_detail = ""
    local_ok = False
    cloud_ok = False

    # 4. 根据开关执行注册逻辑：
    #    - 5003 (ALLOW_TTS_PROVIDER_SWITCH=True): 并行同时注册至本地 CosyVoice + 云端百炼，支持单端失败容错
    #    - 5001 / 5002 (ALLOW_TTS_PROVIDER_SWITCH=False): 严格保持原单端注册逻辑
    if ALLOW_TTS_PROVIDER_SWITCH:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_local = pool.submit(_register_voice_local, local_id, archived_wav_path, prompt_text)
            fut_cloud = pool.submit(_register_voice_dashscope, archived_wav_path)
            local_cnt, local_tot, local_errs = fut_local.result()
            dash_id, cloud_err = fut_cloud.result()

        local_ok = local_cnt > 0
        cloud_ok = bool(dash_id)
        dashscope_voice_id = dash_id

        if not local_ok and not cloud_ok:
            if os.path.exists(prompt_path): os.remove(prompt_path)
            if os.path.exists(archived_wav_path): os.remove(archived_wav_path)
            detail = f"本地: {'; '.join(local_errs) or '失败'} | 云端: {cloud_err or '失败'}"
            return jsonify({"error": f"音色注册失败（本地与云端均未成功）。\n详情: {detail}"}), 500

        if local_ok and cloud_ok:
            reg_msg_detail = "已同步注册至本地与云端"
        elif local_ok:
            reg_msg_detail = "已注册至本地（云端注册暂未成功，切换云端时将自动补同步）"
            print(f"[WARN] [Voice] 双端注册部分成功（仅本地）: cloud_err={cloud_err}")
        else:
            reg_msg_detail = "已注册至云端（本地注册暂未成功，使用本地时将自动补同步）"
            print(f"[WARN] [Voice] 双端注册部分成功（仅云端）: local_errs={local_errs}")
    elif TTS_PROVIDER == "dashscope":
        dash_id, cloud_err = _register_voice_dashscope(archived_wav_path)
        if not dash_id:
            if os.path.exists(prompt_path): os.remove(prompt_path)
            if os.path.exists(archived_wav_path): os.remove(archived_wav_path)
            return jsonify({"error": f"音色注册失败：{cloud_err}"}), 500
        dashscope_voice_id = dash_id
        cloud_ok = True
    else:
        local_cnt, local_tot, local_errs = _register_voice_local(local_id, archived_wav_path, prompt_text)
        if local_cnt == 0:
            if os.path.exists(prompt_path): os.remove(prompt_path)
            if os.path.exists(archived_wav_path): os.remove(archived_wav_path)
            return jsonify({"error": f"音色注册失败，语音服务不可用。\n详情: {'; '.join(local_errs)}"}), 500
        local_ok = True

    # 清理临时转换文件
    if prompt_path != temp_path and os.path.exists(prompt_path):
        os.remove(prompt_path)

    # 5. 写入数据库映射记录
    try:
        voice = db.add_voice(user_id, voice_name, cosyvoice_speaker_id=local_id, prompt_text=prompt_text, dashscope_voice_id=dashscope_voice_id)
        print(f"[OK] [Voice] 用户 {user_id} 创建音色: {voice_name} -> {local_id} (本地: {local_ok}, 云端: {cloud_ok})")
        msg = f"音色「{voice_name}」创建成功（{reg_msg_detail}）" if reg_msg_detail else f"音色「{voice_name}」创建成功"
        return jsonify({"message": msg, "voice": voice, "local_ok": local_ok, "cloud_ok": cloud_ok})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.route('/api/voices/delete', methods=['POST'])
@login_required
def delete_voice():
    """删除音色"""
    voice_id = request.form.get('voice_id', type=int)
    if not voice_id:
        return jsonify({"error": "缺少 voice_id"}), 400

    voice_ids = db.delete_voice(session['user_id'], voice_id)
    if not voice_ids:
        return jsonify({"error": "音色不存在或无权删除"}), 404

    local_id = voice_ids.get("cosyvoice_speaker_id")
    dash_id = voice_ids.get("dashscope_voice_id")

    # 1. 如果有云端 ID 映射，从阿里云百炼云端注销
    if dash_id and DASHSCOPE_API_KEY:
        try:
            from dashscope.audio.tts_v2 import VoiceEnrollmentService
            import dashscope
            dashscope.api_key = DASHSCOPE_API_KEY
            service = VoiceEnrollmentService()
            print(f"[DASH_DELETE] 正在从阿里云百炼注销云端音色: {dash_id}...")
            service.delete_voice(voice_id=dash_id)
            print(f"[DASH_DELETE] 阿里云百炼音色注销成功!")
        except Exception as e:
            print(f"[DASH_DELETE] 阿里云百炼音色注销异常: {e}")

    # 2. 从所有本地 CosyVoice 实例注销
    for api_url in _get_live_instances():
        try:
            requests.delete(f"{api_url}/api/speakers/{local_id}", timeout=10)
        except:
            pass

    # 3. 删除本地的归档物理文件
    for suffix in ['_std.wav', '_orig.wav', '_orig.mp3', '_orig.m4a']:
        fpath = os.path.join(UPLOAD_FOLDER, f"voice_{local_id}{suffix}")
        if os.path.exists(fpath):
            os.remove(fpath)

    print(f"[DELETE] [Voice] 用户 {session['user_id']} 删除音色: {local_id}")
    return jsonify({"message": "已删除"})


# ─── 数字人管理 API（仅在 DIGITAL_HUMAN_ENABLED 时注册）───

if DIGITAL_HUMAN_ENABLED:

    @app.route('/api/ppt/preview', methods=['POST'])
    @login_required
    def ppt_preview():
        """PPT 预览：上传 PPTX 或复用历史 PPT，导出缩略图 + 提取备注"""
        file = request.files.get('file')
        reuse_sid = (request.form.get('reuse_ppt_session') or '').strip()
        preview_session_id = str(uuid.uuid4())[:8]
        temp_dir = os.path.join(UPLOAD_FOLDER, f"temp_{preview_session_id}")
        os.makedirs(temp_dir, exist_ok=True)

        if file and file.filename and file.filename.lower().endswith('.pptx'):
            pptx_path = os.path.join(temp_dir, file.filename)
            file.save(pptx_path)
        elif reuse_sid:
            asset = db.get_video_asset_by_session(reuse_sid, user_id=session['user_id'])
            root_sid = (asset.get('parent_session_id') or asset.get('session_id')) if asset else reuse_sid
            src_ppt = (_find_uploaded_ppt(root_sid) or _find_uploaded_ppt(reuse_sid)) if asset else None
            if not src_ppt:
                return jsonify({"error": "原 PPT 文件已不存在，请重新上传"}), 404
            pptx_path = os.path.join(temp_dir, os.path.basename(src_ppt))
            shutil.copy2(src_ppt, pptx_path)
        else:
            return jsonify({"error": "请上传 .pptx 文件"}), 400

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
                slide_count = len(presentation.Slides)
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
            print(f"[PPT_PREVIEW] 缩略图导出失败: {e}")
            return jsonify({"error": f"PPT 解析失败: {str(e)}"}), 500

        # 用 python-pptx 提取备注
        slides_info = []
        try:
            from pptx import Presentation
            # 时长估算复用后端同一个函数，避免前端另写一套公式导致
            # "页面上显示的估算" 与 "真正计费用的估算" 对不上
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
                thumbnail_url = f"/static/uploads/temp_{preview_session_id}/{i+1}.png"
                # 无讲稿的页面不会生成语音，时长按 0 计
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
            print(f"[PPT_PREVIEW] 备注提取失败: {e}")
            return jsonify({"error": f"备注提取失败: {str(e)}"}), 500

        total_est = round(sum(s["est_seconds"] for s in slides_info), 1)
        return jsonify({
            "success": True,
            "session_id": preview_session_id,
            "slides": slides_info,
            "total_pages": len(slides_info),
            "total_est_seconds": total_est,
            # 数字人时长上限：占全片总时长的比例（成本护栏）。
            # 是否生效取决于"已选页面的数字人时长"是否超过 dh_limit_min_dh，
            # 而这依赖用户勾选，故由前端在选择变化时实时判定。
            "dh_ratio_limit": DH_DURATION_RATIO_LIMIT,
            "dh_limit_seconds": round(total_est * DH_DURATION_RATIO_LIMIT, 1),
            "dh_limit_min_dh": DH_DURATION_LIMIT_MIN_DH,
        })

    @app.route('/api/ppt/classify', methods=['POST'])
    @login_required
    def ppt_classify():
        """用本地多模态模型判断每页版式，推荐数字人出场页面。

        只收 session_id，缩略图和讲稿都由服务端从 temp_<sid>/ 重新读取——
        不接受前端传路径，避免构造 ../ 读到任意文件。
        """
        data = request.get_json(silent=True) or {}
        session_id = str(data.get('session_id', ''))
        # preview 生成的是 uuid4 前 8 位，只可能是十六进制字符
        if not re.fullmatch(r'[0-9a-f]{1,32}', session_id):
            return jsonify({"error": "session_id 非法"}), 400

        temp_dir = os.path.join(UPLOAD_FOLDER, f"temp_{session_id}")
        if not os.path.isdir(temp_dir):
            return jsonify({"error": "预览会话不存在或已过期，请重新上传"}), 404

        pptx_files = [f for f in os.listdir(temp_dir) if f.lower().endswith('.pptx')]
        if not pptx_files:
            return jsonify({"error": "预览会话缺少源文件，请重新上传"}), 404

        # 讲稿是重要判据（正文页的讲稿通常明显更长），与缩略图一起送模型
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
            print(f"[PPT_CLASSIFY] 读取讲稿失败: {e}")
            return jsonify({"error": f"读取讲稿失败: {e}"}), 500

        try:
            import slide_classifier
            t0 = time.time()
            results = slide_classifier.classify_slides(slides)
            elapsed = round(time.time() - t0, 1)
        except Exception as e:
            # 智能推荐只是锦上添花，挂了不该阻断整个生成流程，
            # 前端收到 available=false 会退回首尾页启发式
            print(f"[PPT_CLASSIFY] 分类失败: {e}")
            return jsonify({"success": False, "available": False,
                            "error": str(e)}), 200

        by_model = sum(1 for r in results if r.get("source") == "model")
        recommended = [r["page"] for r in results if r.get("dh_recommended")]
        print(f"[PPT_CLASSIFY] {len(results)} 页 / {elapsed}s / "
              f"模型判定 {by_model} 页 / 推荐出场 {recommended}")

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
        """上传数字人照片"""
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
            print(f"[DH_UPLOAD] 缩略图生成失败: {e}")
            # 回退：直接复制原图作为缩略图
            shutil.copy2(save_path, thumb_path)

        # 尝试调用数字人预处理服务（可选）——engine=heygen 时这一步会自动在
        # 云端建档（或退回预置形象），返回的 avatar_id 会在写库后存进
        # digital_humans.metadata，供后续生成视频时直接复用，不用每次都
        # 重新按照片哈希查一遍
        processed_path = ""
        heygen_avatar_id = None
        heygen_avatar_source = None
        try:
            from digital_human import preprocess_photo
            preprocess_res = preprocess_photo(save_path)
            processed_path = preprocess_res.get("processed_path", "")
            heygen_avatar_id = preprocess_res.get("avatar_id")
            heygen_avatar_source = preprocess_res.get("source") or (
                "cache" if preprocess_res.get("avatar_cached") else "created")
        except ImportError:
            print("[DH_UPLOAD] digital_human 模块不可用，跳过预处理")
        except Exception as e:
            print(f"[DH_UPLOAD] 预处理失败: {e}")

        # 写入数据库
        try:
            dh = db.add_digital_human(
                user_id=user_id,
                name=name,
                original_photo_path=f"/static/uploads/{filename}",
                processed_photo_path=processed_path,
                thumbnail_path=f"/static/uploads/{thumb_filename}"
            )
            if heygen_avatar_id:
                dh = db.update_digital_human_metadata(
                    dh["id"], user_id,
                    heygen_avatar_id=heygen_avatar_id,
                    heygen_avatar_source=heygen_avatar_source,
                ) or dh
                print(f"[DH_UPLOAD] 已记录 HeyGen avatar_id={heygen_avatar_id} "
                      f"(source={heygen_avatar_source}) → 数字人#{dh['id']}")
            print(f"[OK] [DH] 用户 {user_id} 创建数字人: {name}")
            return jsonify({"message": f"数字人「{name}」创建成功", "digital_human": dh})
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

    @app.route('/api/digital-human/list', methods=['GET'])
    @login_required
    def dh_list():
        """获取当前用户的数字人列表"""
        user_id = session['user_id']
        humans = db.get_user_digital_humans(user_id)
        return jsonify({"digital_humans": humans})

    @app.route('/api/digital-human/<int:dh_id>', methods=['DELETE'])
    @login_required
    def dh_delete(dh_id):
        """删除数字人"""
        user_id = session['user_id']
        result = db.delete_digital_human(dh_id, user_id)
        if not result:
            return jsonify({"error": "数字人不存在或无权删除"}), 404

        # 清理物理文件
        for key in ['original_photo_path', 'processed_photo_path', 'thumbnail_path']:
            rel_path = result.get(key, '')
            if rel_path:
                abs_path = os.path.join(BASE_DIR, rel_path.lstrip('/'))
                if os.path.exists(abs_path):
                    try:
                        os.remove(abs_path)
                    except Exception as e:
                        print(f"[DH_DELETE] 文件清理失败 {abs_path}: {e}")

        print(f"[DELETE] [DH] 用户 {user_id} 删除数字人: {result.get('name')}")
        return jsonify({"message": "已删除"})

    @app.route('/api/digital-human/<int:dh_id>/default', methods=['POST'])
    @login_required
    def dh_set_default(dh_id):
        """设置默认数字人"""
        user_id = session['user_id']
        success = db.set_default_digital_human(dh_id, user_id)
        if not success:
            return jsonify({"error": "数字人不存在或无权操作"}), 404
        return jsonify({"message": "已设为默认"})


# ─── 主页面 ───

def _find_uploaded_ppt(session_id: str) -> str | None:
    """在 static/uploads 中查找指定 session_id 留存的原 PPT 文件。"""
    if not session_id:
        return None
    prefix = f"{session_id}_"
    try:
        for fn in os.listdir(UPLOAD_FOLDER):
            if fn.startswith(prefix) and fn.lower().endswith(('.pptx', '.ppt')):
                full = os.path.join(UPLOAD_FOLDER, fn)
                if os.path.isfile(full):
                    return full
    except OSError:
        pass
    return None


@app.route('/', methods=['GET', 'POST'])
@login_required
def index():
    if request.method == 'POST':
        file = request.files.get('file')
        reuse_sid = (request.form.get('reuse_ppt_session') or '').strip()
        orig_filename = ''
        src_reuse_path = None

        if file and file.filename:
            orig_filename = file.filename
        elif reuse_sid:
            user_id_chk = session['user_id']
            asset = db.get_video_asset_by_session(reuse_sid, user_id=user_id_chk)
            root_sid = (asset.get('parent_session_id') or asset.get('session_id')) if asset else reuse_sid
            if asset:
                src_reuse_path = _find_uploaded_ppt(root_sid) or _find_uploaded_ppt(reuse_sid)
            if not src_reuse_path:
                return jsonify({"error": "原 PPT 文件已不存在，请重新上传"}), 404
            orig_filename = (asset.get('source_filename') if asset else '') or os.path.basename(src_reuse_path).split('_', 1)[-1]
        else:
            return jsonify({"error": "未上传文件"}), 400

        if orig_filename:
            session_id = str(uuid.uuid4())[:8]
            safe_filename = f"{session_id}_{orig_filename}"
            upload_path = os.path.join(UPLOAD_FOLDER, safe_filename)
            if src_reuse_path:
                shutil.copy2(src_reuse_path, upload_path)
            else:
                file.save(upload_path)

            # PPT 包结构预检：坏包文件会让 PowerPoint COM 打开失败或 0 页导出，
            # 故障表现隐蔽（服务端日志静默），这里提前拦截并给出可操作提示
            ok, err_msg = validate_pptx_package(upload_path)
            if not ok:
                os.remove(upload_path)
                print(f"[REJECT] [Upload] 用户 {session.get('display_name')} 上传的文件未通过包结构预检: {err_msg}")
                return jsonify({"error": err_msg}), 400

            selected_voice = request.form.get('voice', '')
            video_mode = request.form.get('video_mode', 'studio')

            # 演播室学科背景选择（白名单校验，默认 tech）
            from ppt2video_engine import STUDIO_BG_PRESETS
            studio_bg = request.form.get('studio_bg', 'tech').strip()
            if studio_bg not in STUDIO_BG_PRESETS:
                studio_bg = 'tech'

            # 是否自动配硬字幕（默认关闭，用户勾选时开启）
            enable_subtitles = request.form.get('enable_subtitles', '').strip().lower() in ('1', 'true', 'on', 'yes')

            # 语速与语气风格参数（白名单 + 范围限制）
            from ppt2video_engine import TTS_STYLE_PRESETS
            try:
                tts_speed = float(request.form.get('tts_speed', '1.0') or 1.0)
            except (TypeError, ValueError):
                tts_speed = 1.0
            tts_speed = round(max(0.7, min(1.5, tts_speed)), 2)

            tts_style = (request.form.get('tts_style', 'default') or 'default').strip()
            if tts_style not in TTS_STYLE_PRESETS:
                tts_style = 'default'
            tts_style_custom = (request.form.get('tts_style_custom', '') or '').strip()[:80]

            # 换页停顿时长（0.0 ~ 3.0 秒，默认 0.8s）
            try:
                slide_pause = float(request.form.get('slide_pause', '0.8') or 0.0)
            except (TypeError, ValueError):
                slide_pause = 0.8
            slide_pause = round(max(0.0, min(3.0, slide_pause)), 2)

            from ppt2video_engine import TRANSITION_PRESETS, normalize_transition
            transition = normalize_transition(request.form.get('transition', 'fade'))

            # 5003 运行时本地/云端语音切换（5001/5002 忽略该字段，恒走全局 TTS_PROVIDER）
            req_tts_provider = None
            if ALLOW_TTS_PROVIDER_SWITCH:
                p_raw = (request.form.get('tts_provider', 'cosyvoice') or 'cosyvoice').strip().lower()
                req_tts_provider = p_raw if p_raw in ('cosyvoice', 'dashscope') else 'cosyvoice'
                if req_tts_provider == 'dashscope' and selected_voice == 'zero_shot':
                    if os.path.exists(upload_path):
                        os.remove(upload_path)
                    return jsonify({"error": "云端百炼模式暂不支持临时克隆，请直接使用「我的音色」或点击「创建新音色」"}), 400

            # 数字人相关参数提取（仅在功能启用时）
            dh_extra_kwargs = {}
            if DIGITAL_HUMAN_ENABLED:
                dh_pages_str = request.form.get('dh_pages', '')
                dh_pages = [int(p) for p in dh_pages_str.split(',') if p.strip()] if dh_pages_str else None
                digital_human_id = request.form.get('digital_human_id', '')
                if video_mode == 'presenter':
                    digital_human_photo = None
                    if digital_human_id:
                        dh_info = db.get_digital_human(int(digital_human_id), session['user_id'])
                        if dh_info:
                            photo_path = dh_info.get('processed_photo_path') or dh_info.get('original_photo_path')
                            if photo_path:
                                if photo_path.startswith('/'):
                                    digital_human_photo = os.path.join(app.root_path, photo_path.lstrip('/'))
                                else:
                                    digital_human_photo = photo_path

                    # 回退：若未选择数字人，尝试自动选择默认或第一个可用
                    if not digital_human_photo:
                        # db 里的函数名是 get_user_digital_humans；此前误写成
                        # get_digital_humans，一旦走到这个回退分支就会 AttributeError
                        all_dh = db.get_user_digital_humans(session['user_id'])
                        fallback_dh = next((d for d in all_dh if d.get('is_default')), None) or (all_dh[0] if all_dh else None)
                        if fallback_dh:
                            photo_path = fallback_dh.get('processed_photo_path') or fallback_dh.get('original_photo_path')
                            if photo_path:
                                if photo_path.startswith('/'):
                                    digital_human_photo = os.path.join(app.root_path, photo_path.lstrip('/'))
                                else:
                                    digital_human_photo = photo_path
                                print(f"[DEBUG] DH 自动回退选择: id={fallback_dh['id']}, name={fallback_dh.get('name')}")

                    # 姿态分配：由前端「姿态预设」单选统一应用到所有数字人页面。
                    # 只有支持 motionPrompt 的模型（Avatar IV）才真正生效；
                    # Avatar III 下服务端会丢弃，这里照传即可，无副作用。
                    pose_assignments = None
                    global_pose = request.form.get('dh_pose', '').strip()
                    from digital_human import POSE_PRESETS
                    if global_pose in POSE_PRESETS and dh_pages:
                        pose_assignments = {p: global_pose for p in dh_pages}

                    # 数字人版式与布局参数（仅影响合成阶段，不产生额外云端费用）
                    # - studio（演播室半身模式，默认）：可调 height_ratio (2/3 / 1/2 / 1/3)
                    # - circle（圆形头像模式）：可调 circle_position(四角)、circle_bg(多配色)、circle_ratio(大小)
                    from digital_human import DH_PIP_LAYOUT, CIRCLE_POSITIONS, CIRCLE_BG_PRESETS
                    dh_layout_style = request.form.get('dh_layout_style', 'studio').strip()
                    if dh_layout_style not in ('studio', 'circle'):
                        dh_layout_style = 'studio'

                    pip_layout = {**DH_PIP_LAYOUT, 'style': dh_layout_style}
                    if dh_layout_style == 'circle':
                        c_pos = request.form.get('dh_circle_position', 'bottom_right').strip()
                        if c_pos not in CIRCLE_POSITIONS:
                            c_pos = 'bottom_right'
                        c_bg = request.form.get('dh_circle_bg', 'soft_blue').strip()
                        if c_bg not in CIRCLE_BG_PRESETS:
                            c_bg = 'soft_blue'
                        try:
                            c_ratio = float(request.form.get('dh_circle_ratio', '0.24') or 0.24)
                        except ValueError:
                            c_ratio = 0.24
                        c_ratio = max(0.14, min(0.40, c_ratio))
                        pip_layout.update({
                            'circle_position': c_pos,
                            'circle_bg': c_bg,
                            'circle_ratio': c_ratio,
                        })
                        ratio = c_ratio
                    else:
                        try:
                            ratio = float(request.form.get('dh_height_ratio', '') or 0)
                        except ValueError:
                            ratio = 0
                        if 0.1 <= ratio <= 1.0:
                            pip_layout['height_ratio'] = ratio

                    # ── 服务端复核数字人时长阈值 ──
                    # 前端会禁用生成按钮，但那只是提示；绕过前端（改 DOM / 直接
                    # POST）仍能提交，而数字人是按秒真实扣费的，必须在服务端兜住。
                    if dh_pages:
                        try:
                            from pptx import Presentation
                            from heygen.media_adapter import estimate_speech_seconds
                            prs = Presentation(upload_path)
                            per_page, total_sec = {}, 0.0
                            for i, sl in enumerate(prs.slides):
                                txt = ''
                                if sl.has_notes_slide and sl.notes_slide.notes_text_frame:
                                    txt = sl.notes_slide.notes_text_frame.text.strip()
                                sec = estimate_speech_seconds(txt) if txt else 0.0
                                per_page[i + 1] = sec
                                total_sec += sec
                            sel_sec = sum(per_page.get(p, 0.0) for p in dh_pages)
                            limit_sec = total_sec * DH_DURATION_RATIO_LIMIT
                            # 门槛看数字人时长：用得少（10 分钟以内）一律放行
                            enforce = sel_sec > DH_DURATION_LIMIT_MIN_DH
                            if enforce and sel_sec > limit_sec:
                                msg = (f"数字人时长已达系统阈值：所选页面约 "
                                       f"{sel_sec/60:.1f} 分钟，已超过 "
                                       f"{DH_DURATION_LIMIT_MIN_DH/60:.0f} 分钟，"
                                       f"且超过全片 {total_sec/60:.1f} 分钟的 "
                                       f"{DH_DURATION_RATIO_LIMIT*100:.0f}%（上限 {limit_sec:.0f} 秒）。"
                                       f"请减少勾选的数字人页面后重试。")
                                print(f"[BLOCK] {msg}")
                                return jsonify({"error": msg, "code": "dh_duration_exceeded",
                                                "selected_seconds": round(sel_sec, 1),
                                                "limit_seconds": round(limit_sec, 1),
                                                "total_seconds": round(total_sec, 1)}), 400
                        except Exception as e:
                            # 校验本身失败不应挡住正常生成，仅记录
                            print(f"[WARN] 数字人时长阈值校验跳过: {e}")

                    # 用户选的数字人模型；只接受白名单内的值，避免任意串透传到云端
                    dh_engine = request.form.get('dh_engine', '').strip()
                    try:
                        from heygen.pose_map import ENGINES as _DH_ENGINES
                        if dh_engine not in _DH_ENGINES:
                            dh_engine = None
                    except ImportError:
                        dh_engine = None

                    # 动作表现力，仅 Avatar IV 生效；白名单校验避免任意串透传
                    dh_expressiveness = request.form.get('dh_expressiveness', '').strip()
                    if dh_expressiveness not in ('high', 'medium', 'low'):
                        dh_expressiveness = None

                    dh_extra_kwargs = {
                        'dh_pages': dh_pages,
                        'digital_human_photo': digital_human_photo,
                        'pose_assignments': pose_assignments,
                        'pip_layout': pip_layout,
                        'dh_engine': dh_engine,
                        'dh_expressiveness': dh_expressiveness,
                    }
                    print(f"[DEBUG] DH Args - mode={video_mode}, id={digital_human_id}, "
                          f"dh_pages={dh_pages}, engine={dh_engine or '服务端默认'}, "
                          f"height_ratio={ratio or '默认'}, photo={digital_human_photo}")

            # 判断音色类型
            user_id = session['user_id']
            prompt_wav_path = None
            prompt_text = ''
            voice_label = _DEFAULT_VOICE_LABELS.get(selected_voice, selected_voice or '系统默认')

            if selected_voice.startswith('u'):
                # 用户自定义音色，验证所有权
                voice_info = db.get_voice_by_speaker_id(user_id, selected_voice)
                if not voice_info:
                    return jsonify({"error": "音色不存在或无权使用"}), 403
                voice_label = voice_info.get('voice_name') or voice_label
                # 使用已注册的 speaker_id，设为 zero_shot 模式
                voice_config = {
                    "voice_name": "zero_shot",
                    "prompt_wav": None,
                    "prompt_text": "",
                    "registered_speaker_id": selected_voice  # 直接传 speaker_id
                }
            elif selected_voice == 'zero_shot':
                # 临时零样本模式（上传新音频）
                prompt_text = request.form.get('prompt_text', '')
                if 'prompt_wav' in request.files:
                    prompt_file = request.files['prompt_wav']
                    if prompt_file.filename != '':
                        prompt_wav_path = os.path.join(UPLOAD_FOLDER, f"prompt_{session_id}_{prompt_file.filename}")
                        prompt_file.save(prompt_wav_path)
                voice_config = {
                    "voice_name": selected_voice,
                    "prompt_wav": prompt_wav_path,
                    "prompt_text": prompt_text
                }
            else:
                voice_config = {
                    "voice_name": selected_voice,
                    "prompt_wav": None,
                    "prompt_text": ""
                }

            output_video_name = f"{session_id}_output.mp4"
            output_video_path = os.path.join(OUTPUT_FOLDER, output_video_name)

            # 记录视频资产（含完整生成参数快照，方便在「我的视频」中区分不同版本）
            slide_count = 0
            try:
                from pptx import Presentation
                slide_count = len(Presentation(upload_path).slides)
            except Exception:
                pass

            eff_tts_prov = 'edge' if (isinstance(selected_voice, str) and 'Neural' in selected_voice) else (req_tts_provider or TTS_PROVIDER)
            style_label = tts_style_custom if tts_style_custom else TTS_STYLE_PRESETS.get(tts_style, {}).get('label', '默认自然')
            gen_params = {
                'voice_name': voice_label,
                'tts_provider': eff_tts_prov,
                'tts_speed': tts_speed,
                'tts_style': style_label,
                'slide_pause': slide_pause,
                'transition': transition,
                'enable_subtitles': bool(enable_subtitles),
                'video_mode': video_mode,
            }
            if video_mode == 'studio':
                gen_params['studio_bg'] = STUDIO_BG_PRESETS.get(studio_bg, {}).get('label', studio_bg)
            elif video_mode == 'presenter' and dh_extra_kwargs:
                pl = dh_extra_kwargs.get('pip_layout') or {}
                l_style = pl.get('style', 'studio')
                gen_params['dh_layout_style'] = l_style
                if l_style == 'studio':
                    gen_params['studio_bg'] = STUDIO_BG_PRESETS.get(studio_bg, {}).get('label', studio_bg)
                    r_val = pl.get('height_ratio') or 0.6667
                    r_map = {67: '2/3', 50: '1/2', 33: '1/3'}
                    gen_params['dh_height_ratio'] = r_map.get(int(round(float(r_val) * 100)), f"{int(round(float(r_val)*100))}%")
                else:
                    from digital_human import CIRCLE_POSITIONS, CIRCLE_BG_PRESETS
                    c_pos_k = pl.get('circle_position', 'bottom_right')
                    c_bg_k = pl.get('circle_bg', 'soft_blue')
                    c_r = float(pl.get('circle_ratio') or 0.24)
                    c_size_lbl = '大' if c_r >= 0.26 else ('小' if c_r <= 0.21 else '中')
                    gen_params['dh_circle_position'] = CIRCLE_POSITIONS.get(c_pos_k, c_pos_k)
                    gen_params['dh_circle_bg'] = CIRCLE_BG_PRESETS.get(c_bg_k, {}).get('label', c_bg_k)
                    gen_params['dh_circle_ratio'] = c_size_lbl
                if dh_extra_kwargs.get('dh_pages'):
                    gen_params['dh_pages'] = dh_extra_kwargs['dh_pages']
                if dh_extra_kwargs.get('dh_engine'):
                    try:
                        from heygen.pose_map import ENGINES as _ENG_MAP
                        gen_params['dh_engine'] = _ENG_MAP.get(dh_extra_kwargs['dh_engine'], {}).get('label', dh_extra_kwargs['dh_engine'])
                    except Exception:
                        gen_params['dh_engine'] = dh_extra_kwargs['dh_engine']
                if request.form.get('dh_pose', '').strip():
                    try:
                        from digital_human import POSE_PRESETS as _P_MAP
                        pk = request.form.get('dh_pose', '').strip()
                        gen_params['dh_pose'] = _P_MAP.get(pk, {}).get('desc', pk)
                    except Exception:
                        pass
                try:
                    dh_id_str = request.form.get('digital_human_id', '').strip()
                    if dh_id_str:
                        dh_rec = db.get_digital_human(int(dh_id_str), user_id)
                        if dh_rec and dh_rec.get('name'):
                            gen_params['dh_name'] = dh_rec['name']
                except Exception:
                    pass

            try:
                db.create_video_asset(
                    user_id=user_id,
                    session_id=session_id,
                    title=clean_ppt_title(orig_filename),
                    source_filename=orig_filename,
                    output_filename=output_video_name,
                    video_mode=video_mode,
                    voice_name=voice_label,
                    slide_count=slide_count,
                    status='processing',
                    gen_params=gen_params,
                )
            except Exception as e:
                print(f"[WARN] 写入视频资产记录失败 ({session_id}): {e}")

            # 是否先审听语音（所有模式均支持；开启时跑完 TTS + AI 初审即暂停并跳转 /review/<session_id>）
            review_audio_first = request.form.get('review_audio_first', '').strip().lower() in ('1', 'true', 'on', 'yes')

            print(f"\n[VIDEO] [Web] 用户: {session.get('display_name')} | 任务: {safe_filename} | 音色: {selected_voice} | 语音引擎: {req_tts_provider or TTS_PROVIDER} | 模式: {video_mode} | 背景: {studio_bg} | 硬字幕: {enable_subtitles} | 语速: {tts_speed}x | 语气: {tts_style_custom or tts_style} | 换页停顿: {slide_pause}s | 画面切换: {transition} | 先审听: {review_audio_first}")

            def _run_task():
                success = run_generation(upload_path, output_video_path, session_id, voice_config,
                                         video_mode=video_mode, studio_bg=studio_bg,
                                         enable_subtitles=enable_subtitles,
                                         tts_speed=tts_speed, tts_style=tts_style,
                                         tts_style_custom=tts_style_custom,
                                         slide_pause=slide_pause,
                                         transition=transition,
                                         tts_provider=req_tts_provider,
                                         stop_after_tts_for_review=review_audio_first,
                                         review_meta={'user_id': user_id, 'title': clean_ppt_title(orig_filename), 'slide_count': slide_count},
                                         **dh_extra_kwargs)
                _tasks[session_id]["success"] = success
                if review_audio_first:
                    if not success:
                        try:
                            prog = get_progress(session_id) or {}
                            db.fail_video_asset(session_id, prog.get("detail") or "语音准备失败")
                        except Exception:
                            pass
                    return
                try:
                    if success and os.path.isfile(output_video_path):
                        meta = extract_video_meta_and_thumb(output_video_path, OUTPUT_FOLDER, session_id)
                        db.complete_video_asset(
                            session_id=session_id,
                            duration=meta["duration"],
                            file_size=meta["file_size"],
                            thumbnail_path=meta["thumbnail_path"],
                            slide_count=slide_count or None,
                        )
                    else:
                        prog = get_progress(session_id) or {}
                        db.fail_video_asset(session_id, prog.get("detail") or "视频生成失败")
                except Exception as e:
                    print(f"[WARN] 更新视频资产状态失败 ({session_id}): {e}")

            t = threading.Thread(target=_run_task, daemon=True)
            _tasks[session_id] = {
                "thread": t,
                "output": output_video_name,
                "success": None,
                "review_redirect": f"/review/{session_id}" if review_audio_first else None,
            }
            t.start()

            return jsonify({"session_id": session_id})

    user = current_user()
    user_id = session['user_id']
    voices = db.get_user_voices(user_id)
    # 数字人列表（仅在功能启用时查询）
    digital_humans = db.get_user_digital_humans(user_id) if DIGITAL_HUMAN_ENABLED else []
    # 数字人模型清单（含价格与能力）；取不到就传空列表，前端自动隐藏该选择器
    dh_engines, dh_default_engine = [], ''
    if DIGITAL_HUMAN_ENABLED:
        try:
            from heygen.pose_map import engine_options
            dh_engines = engine_options()
            from config_local import HEYGEN_CONFIG
            dh_default_engine = HEYGEN_CONFIG.get('default_engine', 'avatar_iii')
        except Exception as e:
            print(f"[WARN] 读取数字人模型清单失败: {e}")

    from ppt2video_engine import STUDIO_BG_PRESETS, TTS_STYLE_PRESETS, TRANSITION_PRESETS
    return render_template('index.html', user=user, voices=voices,
                           digital_humans=digital_humans,
                           dh_engines=dh_engines,
                           dh_default_engine=dh_default_engine,
                           studio_bg_presets=STUDIO_BG_PRESETS,
                           tts_style_presets=TTS_STYLE_PRESETS,
                           transition_presets=TRANSITION_PRESETS,
                           allow_tts_switch=ALLOW_TTS_PROVIDER_SWITCH,
                           default_tts_provider='cosyvoice',
                           dashscope_model=DASHSCOPE_MODEL,
                           digital_human_enabled=DIGITAL_HUMAN_ENABLED)


@app.route('/api/progress/<session_id>')
def progress_stream(session_id):
    """SSE 端点：推送实时进度"""
    def event_stream():
        while True:
            prog = get_progress(session_id)
            task = _tasks.get(session_id, {})

            if prog.get("done"):
                if prog.get("success"):
                    if task.get("review_redirect"):
                        prog["redirect"] = task["review_redirect"]
                    elif task.get("output"):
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
    """查询当前登录用户的历史视频资产（只读，不提供删除接口）。"""
    user_id = session['user_id']
    keyword = request.args.get('q', '').strip()
    mode = request.args.get('mode', '').strip().lower()
    if mode == 'presenter' and not DIGITAL_HUMAN_ENABLED:
        mode = ''
    try:
        page = int(request.args.get('page', 1))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = int(request.args.get('page_size', 12))
    except (TypeError, ValueError):
        page_size = 12

    data = db.get_user_videos(user_id, keyword=keyword, mode=mode, page=page, page_size=page_size)
    from ppt2video_engine import REVIEW_DIR
    enriched = []
    for it in data["items"]:
        fmt = format_video_asset_for_api(it, OUTPUT_FOLDER)
        root_sid = it.get("parent_session_id") or it.get("session_id") or ""
        rev_state = os.path.join(REVIEW_DIR, root_sid, "review_state.json") if root_sid else ""
        has_rev = bool(rev_state and os.path.isfile(rev_state))
        has_ppt = bool(_find_uploaded_ppt(root_sid) or _find_uploaded_ppt(it.get("session_id") or ""))
        fmt["has_review"] = has_rev
        fmt["review_url"] = f"/review/{root_sid}" if has_rev else ""
        fmt["has_source_ppt"] = has_ppt
        fmt["redo_url"] = f"/?redo={root_sid}" if has_ppt else ""
        enriched.append(fmt)
    data["items"] = enriched
    data["digital_human_enabled"] = DIGITAL_HUMAN_ENABLED
    return jsonify(data)


@app.route('/api/redo/<session_id>', methods=['GET'])
@login_required
def api_redo_info(session_id):
    """获取某历史任务的原 PPT 与生成参数，供首页「一键重做」自动回填。"""
    user_id = session['user_id']
    asset = db.get_video_asset_by_session(session_id, user_id=user_id)
    if not asset:
        return jsonify({'error': '未找到该视频记录'}), 404
    root_sid = asset.get('parent_session_id') or asset.get('session_id') or session_id
    ppt_path = _find_uploaded_ppt(root_sid) or _find_uploaded_ppt(session_id)
    if not ppt_path:
        return jsonify({'error': '该任务的原始 PPT 文件已不存在，请重新上传'}), 404
    gp = {}
    if asset.get('gen_params'):
        try:
            gp = json.loads(asset['gen_params']) if isinstance(asset['gen_params'], str) else dict(asset['gen_params'])
        except Exception:
            gp = {}
    src_name = asset.get('source_filename') or os.path.basename(ppt_path).split('_', 1)[-1]
    return jsonify({
        'session_id': root_sid,
        'title': asset.get('title') or '',
        'source_filename': src_name,
        'video_mode': asset.get('video_mode') or gp.get('video_mode') or 'studio',
        'voice_name': asset.get('voice_name') or gp.get('voice_name') or '',
        'gen_params': gp,
    })


@app.route('/preview/<filename>')
@login_required
def preview(filename):
    from ppt2video_engine import STUDIO_BG_PRESETS, TRANSITION_PRESETS
    hide_cost_copy = (not DIGITAL_HUMAN_ENABLED) and (TTS_PROVIDER == 'cosyvoice')
    return render_template('preview.html', filename=filename,
                           studio_bg_presets=STUDIO_BG_PRESETS,
                           transition_presets=TRANSITION_PRESETS,
                           digital_human_enabled=DIGITAL_HUMAN_ENABLED,
                           hide_cost_copy=hide_cost_copy)

@app.route('/download/<filename>')
@login_required
def download(filename):
    dl_name = sanitize_download_name(request.args.get('name', ''), filename)
    return send_from_directory(OUTPUT_FOLDER, filename, as_attachment=True, download_name=dl_name)


# ─── 🆕 语音审听与 AI 质检工作台路由 ───

def _calc_review_dh_summary(state: dict) -> dict:
    """根据审听页真实音频时长计算精确数字人时长与预估费用。"""
    slides = state.get("slides") or []
    dh_slides = [s for s in slides if s.get("is_dh")]
    dh_sec = round(sum(float(s.get("duration") or 0.0) for s in dh_slides), 1)
    total_sec = round(sum(float(s.get("duration") or 0.0) for s in slides), 1)
    engine_key = state.get("dh_engine") or ""
    usd_per_sec = 0.0371
    engine_label = "Avatar IV"
    try:
        from heygen.pose_map import ENGINES
        if not engine_key:
            from config_local import HEYGEN_CONFIG
            engine_key = HEYGEN_CONFIG.get("default_engine", "avatar_iv")
        einfo = ENGINES.get(engine_key) or ENGINES.get("avatar_iv") or {}
        usd_per_sec = float(einfo.get("usd_per_sec", 0.0371))
        engine_label = einfo.get("label", engine_key)
    except Exception:
        pass
    est_usd = round(dh_sec * usd_per_sec, 2)
    est_rmb = round(est_usd * 7.2, 1)
    return {
        "dh_count": len(dh_slides),
        "dh_seconds": dh_sec,
        "total_seconds": total_sec,
        "engine_label": engine_label,
        "est_usd": est_usd,
        "est_rmb": est_rmb,
    }


@app.route('/review/<session_id>')
@login_required
def review_page(session_id):
    from ppt2video_engine import load_review_state
    state = load_review_state(session_id)
    if not state:
        return "未找到该任务的审听记录（可能已过期或不存在）", 404
    meta = state.get("review_meta") or {}
    if meta.get("user_id") and meta.get("user_id") != session.get("user_id"):
        return "无权访问该审听任务", 403
    dh_summary = _calc_review_dh_summary(state)
    return render_template(
        'review.html',
        session_id=session_id,
        state=state,
        dh_summary=dh_summary,
        digital_human_enabled=DIGITAL_HUMAN_ENABLED,
    )


@app.route('/static/review/<session_id>/<path:subpath>')
@login_required
def review_static(session_id, subpath):
    from ppt2video_engine import REVIEW_DIR, load_review_state
    state = load_review_state(session_id)
    if not state:
        return "Not Found", 404
    meta = state.get("review_meta") or {}
    if meta.get("user_id") and meta.get("user_id") != session.get("user_id"):
        return "Forbidden", 403
    return send_from_directory(os.path.join(REVIEW_DIR, session_id), subpath)


@app.route('/api/review/<session_id>/regen_slide', methods=['POST'])
@login_required
def api_review_regen_slide(session_id):
    from ppt2video_engine import load_review_state, regenerate_single_slide_audio
    state = load_review_state(session_id)
    if not state:
        return jsonify({"error": "审听会话不存在"}), 404
    meta = state.get("review_meta") or {}
    if meta.get("user_id") and meta.get("user_id") != session.get("user_id"):
        return jsonify({"error": "无权操作"}), 403

    page_num = request.form.get("page_num", type=int)
    new_tts_text = (request.form.get("tts_text") or "").strip()
    if not page_num or not new_tts_text:
        return jsonify({"error": "缺少页码或朗读稿文本"}), 400

    try:
        updated_slide = regenerate_single_slide_audio(session_id, page_num, new_tts_text)
        fresh_state = load_review_state(session_id) or state
        dh_summary = _calc_review_dh_summary(fresh_state)
        return jsonify({
            "ok": True,
            "slide": updated_slide,
            "audio_url": f"/static/review/{session_id}/audio/{page_num}.wav?t={int(time.time() * 1000)}",
            "dh_summary": dh_summary,
        })
    except Exception as e:
        print(f"[ERROR] [Review] 单页重合成失败 ({session_id} P{page_num}): {e}")
        return jsonify({"error": f"单页语音重合成失败: {e}"}), 500


@app.route('/api/review/<session_id>/regen_segment', methods=['POST'])
@login_required
def api_review_regen_segment(session_id):
    """仅重新合成该页中的某一小段语音（3-6秒），并自动重拼整页 WAV 与 AI 复检。"""
    from ppt2video_engine import load_review_state, regenerate_single_segment_audio
    state = load_review_state(session_id)
    if not state:
        return jsonify({"error": "审听会话不存在"}), 404
    meta = state.get("review_meta") or {}
    if meta.get("user_id") and meta.get("user_id") != session.get("user_id"):
        return jsonify({"error": "无权操作"}), 403

    page_num = request.form.get("page_num", type=int)
    seg_idx = request.form.get("seg_idx", type=int)
    new_seg_text = (request.form.get("seg_text") or "").strip()
    if page_num is None or seg_idx is None or not new_seg_text:
        return jsonify({"error": "缺少页码、段号或该段朗读稿"}), 400

    try:
        updated_slide = regenerate_single_segment_audio(session_id, page_num, seg_idx, new_seg_text)
        fresh_state = load_review_state(session_id) or state
        dh_summary = _calc_review_dh_summary(fresh_state)
        return jsonify({
            "ok": True,
            "slide": updated_slide,
            "audio_url": f"/static/review/{session_id}/audio/{page_num}.wav?t={int(time.time() * 1000)}",
            "dh_summary": dh_summary,
        })
    except Exception as e:
        print(f"[ERROR] [Review] 单段重合成失败 ({session_id} P{page_num} S{seg_idx}): {e}")
        return jsonify({"error": f"单段语音重合成失败: {e}"}), 500


@app.route('/api/review/<session_id>/confirm', methods=['POST'])
@login_required
def api_review_confirm(session_id):
    from ppt2video_engine import load_review_state, run_resume_review
    state = load_review_state(session_id)
    if not state:
        return jsonify({"error": "审听会话不存在"}), 404
    meta = state.get("review_meta") or {}
    if meta.get("user_id") and meta.get("user_id") != session.get("user_id"):
        return jsonify({"error": "无权操作"}), 403

    output_video_name = state.get("output_filename") or f"{session_id}_output.mp4"
    output_video_path = state.get("output_video_path") or os.path.join(OUTPUT_FOLDER, output_video_name)
    slide_count = meta.get("slide_count") or len(state.get("slides") or [])

    def _run_resume():
        success = run_resume_review(session_id)
        _tasks[session_id]["success"] = success
        try:
            if success and os.path.isfile(output_video_path):
                vmeta = extract_video_meta_and_thumb(output_video_path, OUTPUT_FOLDER, session_id)
                db.complete_video_asset(
                    session_id=session_id,
                    duration=vmeta["duration"],
                    file_size=vmeta["file_size"],
                    thumbnail_path=vmeta["thumbnail_path"],
                    slide_count=slide_count or None,
                )
            else:
                prog = get_progress(session_id) or {}
                db.fail_video_asset(session_id, prog.get("detail") or "视频合成失败")
        except Exception as e:
            print(f"[WARN] [Review] 更新视频资产状态失败 ({session_id}): {e}")

    t = threading.Thread(target=_run_resume, daemon=True)
    _tasks[session_id] = {"thread": t, "output": output_video_name, "success": None, "review_redirect": None}
    t.start()
    return jsonify({"session_id": session_id})


@app.route('/api/recompose', methods=['POST'])
@login_required
def api_recompose():
    """
    用已留档的素材，按新的数字人版式/比例/位置/配色重新合成成片。

    纯本地 FFmpeg 操作：复用已生成的数字人产物，**不重新调用云端、不产生费用**。
    输出为新文件（不覆盖原片），便于用户对比后自行取舍。

    表单参数：
      - session_id
      - layout_style: 'studio'（默认） | 'circle'
      - studio 模式下传 height_ratio (0.1~1.0)
      - circle 模式下传 circle_position / circle_bg / circle_ratio
    """
    session_id = (request.form.get('session_id') or '').strip()
    if not session_id:
        return jsonify({'error': '缺少 session_id'}), 400

    from digital_human import DH_PIP_LAYOUT, CIRCLE_POSITIONS, CIRCLE_BG_PRESETS
    from ppt2video_engine import recompose_with_layout, STUDIO_BG_PRESETS, TRANSITION_PRESETS

    layout_style = (request.form.get('layout_style') or 'studio').strip()
    if layout_style not in ('studio', 'circle', 'general'):
        return jsonify({'error': '非法的 layout_style'}), 400

    # 硬字幕选项：前端显式传参则按传参切换，未传时保持原任务设置
    sub_raw = request.form.get('enable_subtitles')
    if sub_raw is None or sub_raw == '':
        enable_subtitles = None
    else:
        enable_subtitles = sub_raw.strip().lower() in ('1', 'true', 'on', 'yes')

    # 换页停顿选项：前端显式传参则覆盖，未传时保持原任务设置
    pause_raw = request.form.get('slide_pause')
    if pause_raw is None or pause_raw == '':
        slide_pause = None
    else:
        try:
            slide_pause = round(max(0.0, min(3.0, float(pause_raw))), 2)
        except (TypeError, ValueError):
            slide_pause = None

    # 画面切换方式：前端显式传参则覆盖，未传时保持原任务设置
    trans_raw = (request.form.get('transition') or '').strip().lower()
    transition = trans_raw if trans_raw in TRANSITION_PRESETS else None

    studio_bg = None
    layout = None
    target_video_mode = None
    if layout_style == 'general':
        vm_in = (request.form.get('video_mode') or '').strip().lower()
        if vm_in in ('studio', 'default'):
            target_video_mode = vm_in
        bg_in = (request.form.get('studio_bg') or '').strip()
        if bg_in in STUDIO_BG_PRESETS:
            studio_bg = bg_in
        parts = []
        if target_video_mode == 'studio':
            parts.append('演播室')
            if studio_bg:
                parts.append(STUDIO_BG_PRESETS[studio_bg]['label'])
        elif target_video_mode == 'default':
            parts.append('全屏')
        elif studio_bg:
            parts.append(STUDIO_BG_PRESETS[studio_bg]['label'])
        if slide_pause is not None:
            parts.append(f"停顿{slide_pause:g}s")
        title_suffix = "·".join(parts) if parts else "重合成"
        log_desc = f"style=general, mode={target_video_mode}, studio_bg={studio_bg}, pause={slide_pause}"
    elif layout_style == 'circle':
        c_pos = (request.form.get('circle_position') or 'bottom_right').strip()
        if c_pos not in CIRCLE_POSITIONS:
            c_pos = 'bottom_right'
        c_bg = (request.form.get('circle_bg') or 'soft_blue').strip()
        if c_bg not in CIRCLE_BG_PRESETS:
            c_bg = 'soft_blue'
        try:
            c_ratio = float(request.form.get('circle_ratio', '0.24') or 0.24)
        except (TypeError, ValueError):
            c_ratio = 0.24
        c_ratio = max(0.14, min(0.40, c_ratio))
        layout = {
            **DH_PIP_LAYOUT,
            'style': 'circle',
            'circle_position': c_pos,
            'circle_bg': c_bg,
            'circle_ratio': c_ratio,
        }
        title_suffix = f"圆形·{CIRCLE_POSITIONS[c_pos]}·{CIRCLE_BG_PRESETS[c_bg]['label']}"
        log_desc = f"style=circle, pos={c_pos}, bg={c_bg}, cr={c_ratio}, pause={slide_pause}"
    else:
        try:
            ratio = float(request.form.get('height_ratio', ''))
        except (TypeError, ValueError):
            return jsonify({'error': '缺少或非法的 height_ratio'}), 400
        if not (0.1 <= ratio <= 1.0):
            return jsonify({'error': 'height_ratio 需在 0.1~1.0 之间'}), 400
        studio_bg = (request.form.get('studio_bg') or 'tech').strip()
        if studio_bg not in STUDIO_BG_PRESETS:
            studio_bg = 'tech'
        layout = {**DH_PIP_LAYOUT, 'style': 'studio', 'height_ratio': ratio, 'studio_bg': studio_bg}
        ratio_map = {67: '2/3', 50: '1/2', 33: '1/3'}
        pct = int(round(ratio * 100))
        r_label = ratio_map.get(pct, f'{pct}%')
        bg_label = STUDIO_BG_PRESETS[studio_bg]['label']
        title_suffix = f"数字人 {r_label}·{bg_label}" if studio_bg != 'tech' else f"数字人 {r_label}"
        log_desc = f"style=studio, ratio={ratio}, studio_bg={studio_bg}, pause={slide_pause}"

    if enable_subtitles:
        title_suffix = f"{title_suffix}·硬字幕"
        log_desc = f"{log_desc}, sub=True"
    elif enable_subtitles is False:
        log_desc = f"{log_desc}, sub=False"
    if transition and transition != 'fade' and transition in TRANSITION_PRESETS:
        title_suffix = f"{title_suffix}·{TRANSITION_PRESETS[transition]['label']}"
        log_desc = f"{log_desc}, transition={transition}"
    elif transition == 'fade':
        log_desc = f"{log_desc}, transition=fade"

    try:
        out_name = recompose_with_layout(session_id, layout, studio_bg=studio_bg,
                                         enable_subtitles=enable_subtitles,
                                         slide_pause=slide_pause,
                                         transition=transition,
                                         video_mode_override=target_video_mode)
    except FileNotFoundError as e:
        return jsonify({'error': str(e), 'code': 'assets_unavailable'}), 404
    except Exception as e:
        print(f"[ERROR] 重合成失败: {e}")
        return jsonify({'error': f'重合成失败: {e}'}), 500

    # 将重合成的新成片也登记为用户的视频资产（继承原参数并覆写变更项）
    try:
        user_id = session['user_id']
        orig = db.get_video_asset_by_session(session_id, user_id=user_id)
        base_title = (orig.get('title') if orig else session_id)
        orig_mode = target_video_mode or (orig.get('video_mode') if orig else ('presenter' if layout_style != 'general' else 'default'))
        recomp_params = {}
        if orig and orig.get('gen_params'):
            try:
                recomp_params = json.loads(orig['gen_params']) if isinstance(orig['gen_params'], str) else dict(orig['gen_params'])
            except Exception:
                recomp_params = {}
        if target_video_mode:
            recomp_params['video_mode'] = target_video_mode
            if target_video_mode == 'default':
                recomp_params.pop('studio_bg', None)
        if slide_pause is not None:
            recomp_params['slide_pause'] = slide_pause
        if transition is not None:
            recomp_params['transition'] = transition
        if enable_subtitles is not None:
            recomp_params['enable_subtitles'] = bool(enable_subtitles)
        if studio_bg and target_video_mode != 'default':
            recomp_params['studio_bg'] = STUDIO_BG_PRESETS[studio_bg]['label']
        if layout_style == 'circle':
            recomp_params['dh_layout_style'] = 'circle'
            recomp_params.pop('studio_bg', None)
            recomp_params.pop('dh_height_ratio', None)
            recomp_params['dh_circle_position'] = CIRCLE_POSITIONS[c_pos]
            recomp_params['dh_circle_bg'] = CIRCLE_BG_PRESETS[c_bg]['label']
            recomp_params['dh_circle_ratio'] = '大' if c_ratio >= 0.26 else ('小' if c_ratio <= 0.21 else '中')
        elif layout_style == 'studio':
            recomp_params['dh_layout_style'] = 'studio'
            recomp_params.pop('dh_circle_position', None)
            recomp_params.pop('dh_circle_bg', None)
            recomp_params.pop('dh_circle_ratio', None)
            recomp_params['dh_height_ratio'] = r_label

        recomp_sid = os.path.splitext(out_name)[0]
        out_abs = os.path.join(OUTPUT_FOLDER, out_name)
        meta = extract_video_meta_and_thumb(out_abs, OUTPUT_FOLDER, recomp_sid)
        db.create_video_asset(
            user_id=user_id,
            session_id=recomp_sid,
            title=f"{base_title} ({title_suffix})",
            source_filename=(orig.get('source_filename') if orig else ''),
            output_filename=out_name,
            video_mode=orig_mode,
            voice_name=(orig.get('voice_name') if orig else ''),
            slide_count=(orig.get('slide_count') if orig else 0),
            status='completed',
            parent_session_id=session_id,
            duration=meta["duration"],
            file_size=meta["file_size"],
            thumbnail_path=meta["thumbnail_path"],
            gen_params=recomp_params,
        )
    except Exception as e:
        print(f"[WARN] 记录重合成视频资产失败 ({session_id}): {e}")

    print(f"[OK] [Recompose] {session_id} → {out_name} ({log_desc})")
    return jsonify({'filename': out_name,
                    'url': f'/static/outputs/{out_name}',
                    'preview': f'/preview/{out_name}'})


@app.route('/api/recompose/available/<session_id>', methods=['GET'])
@login_required
def api_recompose_available(session_id):
    """查询某任务是否还留有可重合成的素材（供前端决定是否显示调整面板）。"""
    from ppt2video_engine import RECOMPOSE_DIR, REVIEW_DIR
    mf = os.path.join(RECOMPOSE_DIR, session_id, 'manifest.json')
    has_rev = os.path.isfile(os.path.join(REVIEW_DIR, session_id, 'review_state.json'))
    has_ppt = bool(_find_uploaded_ppt(session_id))
    if not os.path.isfile(mf):
        return jsonify({
            'available': False,
            'has_review': has_rev,
            'review_url': f'/review/{session_id}' if has_rev else '',
            'has_source_ppt': has_ppt,
            'redo_url': f'/?redo={session_id}' if has_ppt else '',
        })
    try:
        with open(mf, encoding='utf-8') as f:
            m = json.load(f)
        dh_pages = [p['page_num'] for p in m.get('pages', []) if p.get('has_dh')]
        pl = m.get('pip_layout') or {}
        has_notes = any(bool(p.get('notes_display')) for p in m.get('pages', []))
        return jsonify({
            'available': bool(m.get('pages')),
            'has_dh': bool(dh_pages),
            'video_mode': m.get('video_mode', 'studio'),
            'dh_pages': dh_pages,
            'current_style': pl.get('style', 'studio'),
            'current_ratio': pl.get('height_ratio'),
            'current_studio_bg': m.get('studio_bg', 'tech'),
            'current_enable_subtitles': bool(m.get('enable_subtitles', False)),
            'current_slide_pause': float(m.get('slide_pause', 0.8) if m.get('slide_pause') is not None else 0.8),
            'current_transition': m.get('transition', 'fade'),
            'has_subtitle_notes': has_notes,
            'current_circle_position': pl.get('circle_position', 'bottom_right'),
            'current_circle_bg': pl.get('circle_bg', 'soft_blue'),
            'current_circle_ratio': pl.get('circle_ratio', 0.24),
            'has_review': has_rev,
            'review_url': f'/review/{session_id}' if has_rev else '',
            'has_source_ppt': has_ppt,
            'redo_url': f'/?redo={session_id}' if has_ppt else '',
        })
    except Exception:
        return jsonify({'available': False})

if __name__ == '__main__':
    print("[START] 服务启动: http://0.0.0.0:5001")
    app.run(host='0.0.0.0', port=5001, debug=True)