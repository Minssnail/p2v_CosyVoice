# -*- coding: utf-8 -*-
"""
演示版生成引擎（5004 端口，零付费）
====================================

与生产引擎（ppt2video_engine.run_generation）的关系：

  生产链路：PPT 解析 → CosyVoice/DashScope TTS → HeyGen 数字人生成（按秒计费）
            → 抠图 → 逐页渲染 → 合并 → 真实成片
  演示链路：同一套前端流程与进度协议，但后台只**模拟**各阶段进度，
            完成后把「系统中已生成的历史数字人成片」复制为本次产物。

历史成片来源：static/outputs/recompose/<session>/manifest.json 是真实生成任务
留档的记录（含哪些页有数字人），据此筛出含数字人的成片构成演示视频库；
没有 manifest 时回退到 static/outputs 下所有 *_output.mp4。

进度协议与生产完全一致（写 ppt2video_engine 的进度存储，SSE 端点直接复用），
阶段名：init / parse / tts / dh_generate / matting / render / merge / done / error。
"""

import os
import glob
import json
import time
import shutil
import itertools

# 进度存储直接复用生产模块的，SSE 推送端点无需任何改动
from ppt2video_engine import update_progress

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 历史成片库（生产系统的输出目录，只读复用）
PROD_OUTPUT_DIR = os.path.join(BASE_DIR, 'static', 'outputs')
RECOMPOSE_DIR = os.path.join(PROD_OUTPUT_DIR, 'recompose')

# 演示产物写入独立 demo_outputs 目录（经 P2V_OUTPUT_DIR 由 run.py --demo 注入；
# 直接运行 app_demo.py 时默认走演示目录），通过 data/demo_sessions.json 台账
# 登记会话，清理时只删台账内的演示文件，绝不动生产成片
DEMO_OUTPUT_DIR = os.environ.get('P2V_OUTPUT_DIR') or os.path.join(BASE_DIR, 'static', 'demo_outputs')
DEMO_LEDGER_PATH = os.path.join(BASE_DIR, 'data', 'demo_sessions.json')

# 演示产物保留个数，超过则按时间清理最旧的，防止反复演示撑爆磁盘
MAX_DEMO_OUTPUTS = 20

# 各阶段模拟耗时（秒/页，另有阶段保底耗时），凑出"真实感"的总时长
_TIMING = {
    "parse":      {"per_page": 0.35, "min": 1.5},
    "tts":        {"per_page": 0.60, "min": 3.0},
    "dh_generate": {"per_page": 2.50, "min": 6.0},
    "render":     {"per_page": 0.50, "min": 3.0},
}

# 同差值候选池内的轮转计数器（跨任务递增，让重复演示看到不同样片）
_rr_counter = itertools.count()


def build_library() -> list[dict]:
    """
    扫描历史生成记录，构建演示视频库。

    Returns:
        [{session, filename, path, has_dh, dh_count, total_pages, created_at}]
        按 created_at 新→旧排序；库为空返回 []。
    """
    library = []

    # 优先走 recompose 留档：能准确知道哪些页含数字人
    for mf in sorted(glob.glob(os.path.join(RECOMPOSE_DIR, '*', 'manifest.json'))):
        try:
            with open(mf, encoding='utf-8') as f:
                m = json.load(f)
        except Exception as e:
            print(f"[DEMO] 忽略无法解析的留档记录 {mf}: {e}")
            continue
        filename = m.get('output') or ''
        path = os.path.join(PROD_OUTPUT_DIR, filename)
        if not filename or not os.path.isfile(path):
            continue
        pages = m.get('pages') or []
        dh_count = sum(1 for p in pages if p.get('has_dh'))
        library.append({
            'session': m.get('session_id') or '',
            'filename': filename,
            'path': path,
            'has_dh': dh_count > 0,
            'dh_count': dh_count,
            'total_pages': len(pages) or m.get('total_pages') or 0,
            'created_at': m.get('created_at') or '',
        })

    # 回退：没有任何留档记录时，把 outputs 下所有成片都视为候选
    if not library:
        for path in sorted(glob.glob(os.path.join(PROD_OUTPUT_DIR, '*_output.mp4'))):
            library.append({
                'session': os.path.basename(path).split('_')[0],
                'filename': os.path.basename(path),
                'path': path,
                'has_dh': True,  # 无法判定，按含数字人处理，保证 presenter 模式有片可看
                'dh_count': 1,
                'total_pages': 0,
                'created_at': '',
            })

    return library


def pick_video(library: list[dict], video_mode: str, dh_count: int) -> dict | None:
    """
    从视频库挑选本次演示要展示的成片。

    策略：presenter 模式只看含数字人的成片；再按 |库中数字人页数 − 用户所选页数|
    升序，取差值最小的一档，档内轮转（重复演示会看到不同样片）。
    """
    if not library:
        return None
    if video_mode == 'presenter':
        cands = [v for v in library if v['has_dh']] or list(library)
    else:
        cands = list(library)
    cands.sort(key=lambda v: abs(v['dh_count'] - dh_count))
    best = abs(cands[0]['dh_count'] - dh_count)
    pool = [v for v in cands if abs(v['dh_count'] - dh_count) == best]
    return pool[next(_rr_counter) % len(pool)]


def record_demo_session(session_id: str, filename: str):
    """把演示会话登记进台账（供 cleanup 精确清理演示产物）。"""
    try:
        ledger = []
        if os.path.isfile(DEMO_LEDGER_PATH):
            with open(DEMO_LEDGER_PATH, encoding='utf-8') as f:
                ledger = json.load(f)
        ledger.append({'session': session_id, 'file': filename, 'ts': time.time()})
        with open(DEMO_LEDGER_PATH, 'w', encoding='utf-8') as f:
            json.dump(ledger, f, ensure_ascii=False)
    except Exception as e:
        print(f"[DEMO] 台账登记失败（不影响演示）: {e}")


def cleanup_old_outputs(keep: int = MAX_DEMO_OUTPUTS):
    """只清理台账内登记过的旧演示产物，绝不动目录里的其他（生产）成片。

    双保险：删除前校验文件名必须严格等于 "<session>_output.mp4"，
    即使台账被篡改也删不到无关文件。
    """
    try:
        if not os.path.isfile(DEMO_LEDGER_PATH):
            return
        with open(DEMO_LEDGER_PATH, encoding='utf-8') as f:
            ledger = json.load(f)
        if len(ledger) <= keep:
            return
        stale = ledger[:-keep]
        kept = ledger[-keep:]
        for entry in stale:
            session = str(entry.get('session') or '')
            fname = str(entry.get('file') or '')
            if not re_fullmatch_demo(session, fname):
                print(f"[DEMO] 台账记录异常，跳过清理: {entry}")
                continue
            fpath = os.path.join(DEMO_OUTPUT_DIR, fname)
            if os.path.isfile(fpath):
                os.remove(fpath)
                print(f"[DEMO] 清理旧演示产物: {fname}")
        with open(DEMO_LEDGER_PATH, 'w', encoding='utf-8') as f:
            json.dump(kept, f, ensure_ascii=False)
    except Exception as e:
        print(f"[DEMO] 旧产物清理失败（不影响演示）: {e}")


def re_fullmatch_demo(session: str, fname: str) -> bool:
    import re
    return bool(re.fullmatch(r'[0-9a-f]{8}', session)) and fname == f"{session}_output.mp4"


def _sim_stage(session_id, stage, total, per_page_msg, done_msg,
               per_page_pause, min_pause):
    """模拟一个按页推进的阶段：逐页更新进度并暂停。"""
    pause = max(min_pause, per_page_pause)
    for i in range(1, total + 1):
        update_progress(session_id, stage, i, total, per_page_msg.format(i=i, n=total))
        time.sleep(pause)
    update_progress(session_id, stage, total, total, done_msg.format(n=total))


def run_demo_generation(output_path, session_id, video_mode, total_pages,
                        dh_pages, voice_label, demo_video):
    """
    演示版"生成"：按生产协议的 6 阶段模拟进度，最后复制历史成片作为产物。

    Args:
        output_path:    演示产物输出路径（demo_outputs/<session>_output.mp4）
        session_id:     任务会话号（进度存储键）
        video_mode:     studio | default | presenter
        total_pages:    PPT 总页数（模拟 parse/tts/render 阶段用）
        dh_pages:       用户勾选的数字人页码列表
        voice_label:    音色显示名（让 TTS 阶段文案更真实）
        demo_video:     选中的历史成片绝对路径
    """
    t_start = time.time()
    dh_total = len(dh_pages)
    print(f"[DEMO] 模拟生成开始: session={session_id} mode={video_mode} "
          f"pages={total_pages} dh_pages={dh_total} 样片={os.path.basename(demo_video)}")

    update_progress(session_id, "init", 0, 0, "任务已提交，正在初始化...")
    time.sleep(1.0)

    try:
        # ── 阶段 1：解析 PPT ──
        _sim_stage(session_id, "parse", total_pages,
                   "正在解析第 {i}/{n} 页讲稿...",
                   "PPT 解析完成，共 {n} 页",
                   _TIMING["parse"]["per_page"], _TIMING["parse"]["min"])

        # ── 阶段 2：TTS 语音合成 ──
        _sim_stage(session_id, "tts", total_pages,
                   f"正在用「{voice_label}」合成第 {{i}}/{{n}} 页语音...",
                   "全部 {n} 页语音合成完成",
                   _TIMING["tts"]["per_page"], _TIMING["tts"]["min"])

        # ── 阶段 3+4：数字人生成 + 抠图（仅 presenter）──
        if video_mode == "presenter" and dh_total > 0:
            dh_list = "、".join(str(p) for p in sorted(dh_pages))
            update_progress(session_id, "dh_generate", 0, dh_total,
                            f"已选数字人出场页: 第 {dh_list} 页")
            time.sleep(1.2)
            _sim_stage(session_id, "dh_generate", dh_total,
                       "正在生成第 {i}/{n} 页数字人视频...",
                       "数字人视频生成完成，共 {n} 页",
                       _TIMING["dh_generate"]["per_page"], _TIMING["dh_generate"]["min"])
            update_progress(session_id, "matting", 1, 2, "正在对数字人视频进行抠图处理...")
            time.sleep(1.5)
            update_progress(session_id, "matting", 2, 2, "数字人抠图完成")
            time.sleep(0.8)

        # ── 阶段 5：逐页渲染 ──
        _sim_stage(session_id, "render", total_pages,
                   "正在渲染第 {i}/{n} 页画面...",
                   "全部 {n} 页渲染完成",
                   _TIMING["render"]["per_page"], _TIMING["render"]["min"])

        # ── 阶段 6：合并输出（复制历史成片）──
        update_progress(session_id, "merge", 0, 1, "正在合并视频片段并输出最终文件...")
        time.sleep(1.5)

        if not os.path.isfile(demo_video):
            raise FileNotFoundError(f"演示样片不存在: {demo_video}")
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        shutil.copy2(demo_video, output_path)
        elapsed = time.time() - t_start
        print(f"[DEMO] 模拟生成完成: {output_path} ({elapsed:.1f}s)")

        update_progress(session_id, "done", 1, 1, "视频生成完成！", done=True, success=True)
        return True

    except Exception as e:
        print(f"[DEMO] 模拟生成失败: {e}")
        update_progress(session_id, "error", done=True, success=False,
                        detail=f"生成失败: {e}")
        return False
