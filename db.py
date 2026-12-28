# -*- coding: utf-8 -*-
"""
用户管理 + 音色数据库层
SQLite, 零依赖
"""
import sqlite3
import hashlib
import json
import os
import time

# 允许演示版（app_demo.py / run.py --demo）通过环境变量切换到独立数据库，
# 生产环境不传该变量时行为与原先完全一致
DB_PATH = os.environ.get('P2V_DB_PATH') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'p2v.db')


def _get_conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    """建表（幂等）与架构升级"""
    conn = _get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            display_name TEXT DEFAULT '',
            created_at REAL DEFAULT (strftime('%s','now'))
        );
        CREATE TABLE IF NOT EXISTS user_voices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            voice_name TEXT NOT NULL,
            cosyvoice_speaker_id TEXT UNIQUE NOT NULL,
            prompt_text TEXT DEFAULT '',
            created_at REAL DEFAULT (strftime('%s','now')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS digital_humans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            original_photo_path TEXT NOT NULL,
            processed_photo_path TEXT DEFAULT '',
            thumbnail_path TEXT DEFAULT '',
            pose_variants TEXT DEFAULT '{}',
            is_default INTEGER DEFAULT 0,
            metadata TEXT DEFAULT '{}',
            created_at REAL DEFAULT (strftime('%s','now')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS video_assets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            session_id TEXT NOT NULL,
            title TEXT NOT NULL,
            version_no INTEGER DEFAULT 1,
            source_filename TEXT DEFAULT '',
            output_filename TEXT NOT NULL,
            thumbnail_path TEXT DEFAULT '',
            video_mode TEXT DEFAULT 'studio',
            voice_name TEXT DEFAULT '',
            slide_count INTEGER DEFAULT 0,
            duration REAL DEFAULT 0,
            file_size INTEGER DEFAULT 0,
            status TEXT DEFAULT 'processing',
            error_msg TEXT DEFAULT '',
            parent_session_id TEXT DEFAULT '',
            gen_params TEXT DEFAULT '{}',
            created_at REAL DEFAULT (strftime('%s','now')),
            completed_at REAL DEFAULT 0,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_video_assets_user_created
            ON video_assets(user_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_video_assets_session
            ON video_assets(session_id);
    """)
    conn.commit()
    
    # 动态为 user_voices 新增 dashscope_voice_id 映射列
    try:
        conn.execute("ALTER TABLE user_voices ADD COLUMN dashscope_voice_id TEXT")
        conn.commit()
        print("[DB] 成功为 user_voices 表新增 dashscope_voice_id 列")
    except sqlite3.OperationalError:
        # 列已经存在
        pass

    # 动态为 video_assets 新增 gen_params JSON 参数记录列
    try:
        conn.execute("ALTER TABLE video_assets ADD COLUMN gen_params TEXT DEFAULT '{}'")
        conn.commit()
        print("[DB] 成功为 video_assets 表新增 gen_params 列")
    except sqlite3.OperationalError:
        pass
    
    conn.close()
    
    # 启动自愈逻辑
    _self_heal_database()


def _hash_pw(password: str) -> str:
    return hashlib.sha256(password.encode('utf-8')).hexdigest()


# ─── 用户操作 ───

def create_user(username: str, password: str, display_name: str = "") -> dict:
    """注册用户, 返回 user dict 或 raise"""
    conn = _get_conn()
    try:
        conn.execute(
            "INSERT INTO users (username, password_hash, display_name) VALUES (?,?,?)",
            (username.strip(), _hash_pw(password), display_name or username)
        )
        conn.commit()
        user = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        return dict(user)
    except sqlite3.IntegrityError:
        raise ValueError(f"用户名 '{username}' 已存在")
    finally:
        conn.close()


def verify_user(username: str, password: str) -> dict | None:
    """验证密码, 成功返回 user dict, 失败返回 None"""
    conn = _get_conn()
    user = conn.execute(
        "SELECT * FROM users WHERE username=? AND password_hash=?",
        (username.strip(), _hash_pw(password))
    ).fetchone()
    conn.close()
    return dict(user) if user else None


def get_user_by_id(user_id: int) -> dict | None:
    conn = _get_conn()
    user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    conn.close()
    return dict(user) if user else None


# ─── 音色操作 ───

def make_speaker_id(user_id: int, voice_name: str) -> str:
    """生成唯一的 CosyVoice speaker_id: u{user_id}_{hash}"""
    h = hashlib.md5(voice_name.encode()).hexdigest()[:8]
    return f"u{user_id}_{h}"


def add_voice(user_id: int, voice_name: str, cosyvoice_speaker_id: str, prompt_text: str = "", dashscope_voice_id: str = None) -> dict:
    conn = _get_conn()
    try:
        conn.execute(
            "INSERT INTO user_voices (user_id, voice_name, cosyvoice_speaker_id, prompt_text, dashscope_voice_id) VALUES (?,?,?,?,?)",
            (user_id, voice_name, cosyvoice_speaker_id, prompt_text, dashscope_voice_id)
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM user_voices WHERE cosyvoice_speaker_id=?", (cosyvoice_speaker_id,)
        ).fetchone()
        return dict(row)
    except sqlite3.IntegrityError:
        raise ValueError(f"音色名 '{voice_name}' 已存在")
    finally:
        conn.close()


def get_user_voices(user_id: int) -> list[dict]:
    import os
    # 修复路径计算：db.py在项目根目录下，不需要两次dirname
    UPLOAD_FOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'uploads')

    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM user_voices WHERE user_id=? ORDER BY created_at DESC", (user_id,)
    ).fetchall()
    conn.close()

    voices = []
    for r in rows:
        voice = dict(r)
        # 添加归档WAV文件路径（如果存在）
        speaker_id = voice['cosyvoice_speaker_id']
        archived_wav = os.path.join(UPLOAD_FOLDER, f"voice_{speaker_id}_std.wav")
        if os.path.exists(archived_wav):
            voice['prompt_wav'] = archived_wav
        voices.append(voice)

    return voices


def delete_voice(user_id: int, voice_id: int) -> dict | None:
    """删除音色, 返回被删除音色的映射 ID 信息 (用于调 API 清理)"""
    conn = _get_conn()
    row = conn.execute(
        "SELECT cosyvoice_speaker_id, dashscope_voice_id FROM user_voices WHERE id=? AND user_id=?",
        (voice_id, user_id)
    ).fetchone()
    if not row:
        conn.close()
        return None
    res = {
        "cosyvoice_speaker_id": row['cosyvoice_speaker_id'],
        "dashscope_voice_id": row['dashscope_voice_id']
    }
    conn.execute("DELETE FROM user_voices WHERE id=? AND user_id=?", (voice_id, user_id))
    conn.commit()
    conn.close()
    return res


def get_voice_by_speaker_id(user_id: int, cosyvoice_speaker_id: str) -> dict | None:
    """验证某个 speaker_id 确实属于该用户"""
    conn = _get_conn()
    row = conn.execute(
        "SELECT * FROM user_voices WHERE user_id=? AND cosyvoice_speaker_id=?",
        (user_id, cosyvoice_speaker_id)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_voice_by_only_speaker_id(cosyvoice_speaker_id: str) -> dict | None:
    """仅通过 speaker_id 获取音色记录，用于多机同步"""
    conn = _get_conn()
    row = conn.execute(
        "SELECT * FROM user_voices WHERE cosyvoice_speaker_id=?",
        (cosyvoice_speaker_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def delete_user(user_id: int, password: str) -> dict | None:
    """
    注销用户账号：验证密码后删除用户及其所有音色
    - 返回 {"user": user_dict, "voices": [...]} 用于后续清理
    - 密码错误返回 None
    """
    conn = _get_conn()
    # 1. 验证密码
    user = conn.execute(
        "SELECT * FROM users WHERE id=? AND password_hash=?",
        (user_id, _hash_pw(password))
    ).fetchone()
    if not user:
        conn.close()
        return None

    # 2. 获取该用户所有音色数据
    rows = conn.execute(
        "SELECT cosyvoice_speaker_id, dashscope_voice_id FROM user_voices WHERE user_id=?", (user_id,)
    ).fetchall()
    voices = [{"cosyvoice_speaker_id": r['cosyvoice_speaker_id'], "dashscope_voice_id": r['dashscope_voice_id']} for r in rows]

    # 3. 删除用户（ON DELETE CASCADE 会自动删除 user_voices）
    conn.execute("DELETE FROM users WHERE id=?", (user_id,))
    conn.commit()
    conn.close()

    return {"user": dict(user), "voices": voices}


def update_dashscope_voice_id(cosyvoice_speaker_id: str, dashscope_voice_id: str):
    """
    更新自定义音色的 dashscope_voice_id，用于在切换至云端百炼模式时映射本地音色与百炼 Voice ID
    """
    conn = _get_conn()
    try:
        conn.execute(
            "UPDATE user_voices SET dashscope_voice_id = ? WHERE cosyvoice_speaker_id = ?",
            (dashscope_voice_id, cosyvoice_speaker_id)
        )
        conn.commit()
        print(f"[DB] 成功映射云端音色ID: {cosyvoice_speaker_id} -> {dashscope_voice_id}")
    except sqlite3.IntegrityError as e:
        print(f"[DB] 映射云端音色ID失败: {e}")
    finally:
        conn.close()


def get_dashscope_voice_id(cosyvoice_speaker_id: str) -> str | None:
    """查询某个本地 ID 是否已经映射了云端 Voice ID"""
    conn = _get_conn()
    row = conn.execute(
        "SELECT dashscope_voice_id FROM user_voices WHERE cosyvoice_speaker_id = ?",
        (cosyvoice_speaker_id,)
    ).fetchone()
    conn.close()
    return row['dashscope_voice_id'] if row else None


# ─── 数字人操作 ───

def add_digital_human(user_id: int, name: str, original_photo_path: str,
                      processed_photo_path: str = "", thumbnail_path: str = "",
                      pose_variants: str = "{}") -> dict:
    """创建数字人记录"""
    conn = _get_conn()
    try:
        conn.execute(
            """INSERT INTO digital_humans
               (user_id, name, original_photo_path, processed_photo_path, thumbnail_path, pose_variants)
               VALUES (?,?,?,?,?,?)""",
            (user_id, name, original_photo_path, processed_photo_path, thumbnail_path, pose_variants)
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM digital_humans WHERE id=last_insert_rowid()"
        ).fetchone()
        return dict(row)
    except sqlite3.IntegrityError as e:
        raise ValueError(f"创建数字人失败: {e}")
    finally:
        conn.close()


def get_user_digital_humans(user_id: int) -> list[dict]:
    """获取用户所有数字人"""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM digital_humans WHERE user_id=? ORDER BY is_default DESC, created_at DESC",
        (user_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_digital_human(dh_id: int, user_id: int) -> dict | None:
    """获取单个数字人详情"""
    conn = _get_conn()
    row = conn.execute(
        "SELECT * FROM digital_humans WHERE id=? AND user_id=?",
        (dh_id, user_id)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def delete_digital_human(dh_id: int, user_id: int) -> dict | None:
    """删除数字人, 返回被删除的记录（用于文件清理）"""
    conn = _get_conn()
    row = conn.execute(
        "SELECT * FROM digital_humans WHERE id=? AND user_id=?",
        (dh_id, user_id)
    ).fetchone()
    if not row:
        conn.close()
        return None
    result = dict(row)
    conn.execute("DELETE FROM digital_humans WHERE id=? AND user_id=?", (dh_id, user_id))
    conn.commit()
    conn.close()
    return result


def set_default_digital_human(dh_id: int, user_id: int) -> bool:
    """设为默认数字人（先清除该用户其他默认，再设置当前）"""
    conn = _get_conn()
    # 验证记录存在
    row = conn.execute(
        "SELECT id FROM digital_humans WHERE id=? AND user_id=?",
        (dh_id, user_id)
    ).fetchone()
    if not row:
        conn.close()
        return False
    # 清除该用户所有默认
    conn.execute("UPDATE digital_humans SET is_default=0 WHERE user_id=?", (user_id,))
    # 设置新默认
    conn.execute("UPDATE digital_humans SET is_default=1 WHERE id=?", (dh_id,))
    conn.commit()
    conn.close()
    return True


def get_default_digital_human(user_id: int) -> dict | None:
    """获取默认数字人"""
    conn = _get_conn()
    row = conn.execute(
        "SELECT * FROM digital_humans WHERE user_id=? AND is_default=1",
        (user_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def update_digital_human_metadata(dh_id: int, user_id: int, **fields) -> dict | None:
    """
    合并更新 digital_humans.metadata JSON 字段（浅合并，None 值跳过不写入）。

    用于挂载 HeyGen 云端引擎的关联信息（heygen_avatar_id / heygen_voice_id 等），
    复用现成的 metadata 列，不需要新增数据库字段。
    """
    conn = _get_conn()
    row = conn.execute(
        "SELECT metadata FROM digital_humans WHERE id=? AND user_id=?",
        (dh_id, user_id)
    ).fetchone()
    if not row:
        conn.close()
        return None

    try:
        meta = json.loads(row["metadata"] or "{}")
    except (json.JSONDecodeError, TypeError):
        meta = {}
    meta.update({k: v for k, v in fields.items() if v is not None})

    conn.execute(
        "UPDATE digital_humans SET metadata=? WHERE id=? AND user_id=?",
        (json.dumps(meta, ensure_ascii=False), dh_id, user_id)
    )
    conn.commit()
    updated = conn.execute("SELECT * FROM digital_humans WHERE id=?", (dh_id,)).fetchone()
    conn.close()
    return dict(updated) if updated else None


def get_digital_human_metadata(dh_id: int, user_id: int) -> dict:
    """读取 digital_humans.metadata JSON 字段，解析失败或不存在时返回空 dict。"""
    dh = get_digital_human(dh_id, user_id)
    if not dh:
        return {}
    try:
        return json.loads(dh.get("metadata") or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}


def _self_heal_database():
    """
    自愈式数据迁移：
    1. 查找所有 cosyvoice_speaker_id 以 'cosyvoice-v3.5-plus-' 开头的旧迁移数据。
    2. 计算其 deterministic local ID: u{user_id}_{hash}。
    3. 将 cosyvoice_speaker_id 还原为 local ID，并把原云端 ID 填入 dashscope_voice_id。
    4. 重命名 static/uploads/ 下对应的物理文件。
    """
    import os
    import shutil
    conn = _get_conn()
    try:
        rows = conn.execute(
            "SELECT id, user_id, voice_name, cosyvoice_speaker_id FROM user_voices WHERE cosyvoice_speaker_id LIKE 'cosyvoice-v3.5-plus-%'"
        ).fetchall()
        if rows:
            print(f"[DB_HEAL] 发现 {len(rows)} 条旧迁移的云端音色记录，开始自愈还原...")
            UPLOAD_FOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'uploads')
            for r in rows:
                row_id = r['id']
                user_id = r['user_id']
                voice_name = r['voice_name']
                old_spk_id = r['cosyvoice_speaker_id']
                
                # 计算 deterministic local ID
                local_id = make_speaker_id(user_id, voice_name)
                print(f"[DB_HEAL] 记录 ID {row_id}: 还原 {old_spk_id} -> {local_id}")
                
                # 更新数据库
                conn.execute(
                    "UPDATE user_voices SET cosyvoice_speaker_id = ?, dashscope_voice_id = ? WHERE id = ?",
                    (local_id, old_spk_id, row_id)
                )
                
                # 物理文件重命名还原
                if os.path.exists(UPLOAD_FOLDER):
                    for suffix in ['_std.wav', '_orig.wav', '_orig.mp3', '_orig.m4a']:
                        old_f = os.path.join(UPLOAD_FOLDER, f"voice_{old_spk_id}{suffix}")
                        new_f = os.path.join(UPLOAD_FOLDER, f"voice_{local_id}{suffix}")
                        if os.path.exists(old_f):
                            try:
                                shutil.move(old_f, new_f)
                                print(f"[DB_HEAL] 文件自愈更名: {os.path.basename(old_f)} -> {os.path.basename(new_f)}")
                            except Exception as e:
                                print(f"[DB_HEAL] 文件更名失败 {old_f}: {e}")
            conn.commit()
            print("[DB_HEAL] 数据库及物理文件自愈还原成功！")
    except Exception as e:
        print(f"[DB_HEAL] 自愈过程中出现错误: {e}")
    finally:
        conn.close()


# ─── 视频资产（历史记录，只读不提供删除） ───

def create_video_asset(user_id: int, session_id: str, title: str,
                       source_filename: str = "", output_filename: str = "",
                       video_mode: str = "studio", voice_name: str = "",
                       slide_count: int = 0, status: str = "processing",
                       parent_session_id: str = "",
                       duration: float = 0.0, file_size: int = 0,
                       thumbnail_path: str = "",
                       gen_params: dict | str | None = None) -> dict:
    """创建视频资产记录；同一用户重复制作同名 PPT 时自动递增 version_no。"""
    import json as _json
    clean_title = (title or "").strip() or session_id
    now = time.time()
    completed_at = now if status == "completed" else 0.0
    if isinstance(gen_params, dict):
        params_json = _json.dumps(gen_params, ensure_ascii=False)
    elif isinstance(gen_params, str) and gen_params.strip():
        params_json = gen_params
    else:
        params_json = "{}"
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT COALESCE(MAX(version_no), 0) AS max_v FROM video_assets WHERE user_id=? AND title=?",
            (user_id, clean_title)
        ).fetchone()
        version_no = (row["max_v"] if row else 0) + 1
        cur = conn.execute(
            """INSERT INTO video_assets
               (user_id, session_id, title, version_no, source_filename, output_filename,
                thumbnail_path, video_mode, voice_name, slide_count, duration, file_size,
                status, parent_session_id, gen_params, created_at, completed_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (user_id, session_id, clean_title, version_no, source_filename, output_filename,
             thumbnail_path, video_mode, voice_name, int(slide_count or 0),
             float(duration or 0.0), int(file_size or 0),
             status, parent_session_id, params_json, now, completed_at)
        )
        conn.commit()
        created = conn.execute("SELECT * FROM video_assets WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(created) if created else {}
    finally:
        conn.close()


def complete_video_asset(session_id: str, duration: float = 0.0, file_size: int = 0,
                         thumbnail_path: str = "", slide_count: int | None = None,
                         output_filename: str | None = None):
    """视频生成完成后更新元数据与状态为 completed。"""
    conn = _get_conn()
    try:
        fields = [
            "status = 'completed'",
            "duration = ?",
            "file_size = ?",
            "thumbnail_path = ?",
            "completed_at = ?",
            "error_msg = ''",
        ]
        params = [float(duration or 0.0), int(file_size or 0), thumbnail_path or "", time.time()]
        if slide_count is not None and slide_count > 0:
            fields.append("slide_count = ?")
            params.append(int(slide_count))
        if output_filename:
            fields.append("output_filename = ?")
            params.append(output_filename)
        params.append(session_id)
        conn.execute(
            f"UPDATE video_assets SET {', '.join(fields)} WHERE session_id = ?",
            params
        )
        conn.commit()
    finally:
        conn.close()


def fail_video_asset(session_id: str, error_msg: str = ""):
    """视频生成失败时记录状态与失败原因。"""
    conn = _get_conn()
    try:
        conn.execute(
            "UPDATE video_assets SET status = 'failed', error_msg = ?, completed_at = ? WHERE session_id = ?",
            ((error_msg or "视频生成失败")[:500], time.time(), session_id)
        )
        conn.commit()
    finally:
        conn.close()


def get_video_asset_by_session(session_id: str, user_id: int | None = None) -> dict | None:
    """按 session_id 查询视频资产（可选校验归属 user_id）。"""
    conn = _get_conn()
    try:
        if user_id is not None:
            row = conn.execute(
                "SELECT * FROM video_assets WHERE session_id = ? AND user_id = ? ORDER BY id DESC LIMIT 1",
                (session_id, user_id)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM video_assets WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                (session_id,)
            ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_user_videos(user_id: int, keyword: str = "", mode: str = "",
                    page: int = 1, page_size: int = 12) -> dict:
    """分页查询当前用户的视频资产列表（支持标题/PPT名/配音模糊搜索与模式筛选）。"""
    page = max(1, int(page or 1))
    page_size = min(50, max(1, int(page_size or 12)))
    offset = (page - 1) * page_size

    where = ["user_id = ?"]
    params = [user_id]
    kw = (keyword or "").strip()
    if kw:
        where.append("(title LIKE ? OR source_filename LIKE ? OR voice_name LIKE ?)")
        like = f"%{kw}%"
        params.extend([like, like, like])
    m = (mode or "").strip().lower()
    if m and m != "all":
        where.append("video_mode = ?")
        params.append(m)

    where_sql = " AND ".join(where)
    conn = _get_conn()
    try:
        all_total = conn.execute(
            "SELECT COUNT(*) AS cnt FROM video_assets WHERE user_id = ?", (user_id,)
        ).fetchone()["cnt"]
        total = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM video_assets WHERE {where_sql}", params
        ).fetchone()["cnt"]
        rows = conn.execute(
            f"""SELECT v.*,
                       (SELECT COUNT(*) FROM video_assets v2
                        WHERE v2.user_id = v.user_id AND v2.title = v.title) AS title_count
                FROM video_assets v
                WHERE {where_sql}
                ORDER BY v.created_at DESC, v.id DESC
                LIMIT ? OFFSET ?""",
            params + [page_size, offset]
        ).fetchall()
        total_pages = max(1, (total + page_size - 1) // page_size)
        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "all_total": all_total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        }
    finally:
        conn.close()


# 启动时自动建表与自愈
init_db()
