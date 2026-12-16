import argparse
import os
import sys
import ctypes

# 强制将标准输出/错误设为 utf-8，解决 Windows 下 GBK 编码打印 emoji 报错。
# stderr 同样要处理：异常栈里若带 emoji（合成模块的日志就有），
# 只改 stdout 仍会在打印 traceback 时二次崩溃，把真正的错误盖掉。
for _s in (sys.stdout, sys.stderr):
    try:
        if _s is not None and getattr(_s, 'encoding', '') != 'utf-8':
            _s.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, ValueError, OSError):
        pass

def disable_quick_edit():
    """
    禁用 Windows 控制台的“快速编辑模式” (Quick Edit Mode)。
    该模式下，鼠标点击控制台会导致程序挂起 (假死)，直到按下回车键。
    """
    if sys.platform != "win32":
        return

    try:
        kernel32 = ctypes.windll.kernel32
        hStdIn = kernel32.GetStdHandle(-10) # STD_INPUT_HANDLE
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(hStdIn, ctypes.byref(mode)):
            return
            
        # 移除快速编辑模式和插入模式
        new_mode = mode.value
        new_mode &= ~0x0040 # 禁用快速编辑
        new_mode &= ~0x0020 # 禁用插入模式

        kernel32.SetConsoleMode(hStdIn, new_mode)
        print("✅ [System] 已禁用 Windows 控制台快速编辑模式，防止点击挂起。")
    except Exception as e:
        print(f"⚠️ [System] 无法禁用快速编辑模式: {e}")

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="P2V CosyVoice Web App")
    parser.add_argument("--port", type=int, default=5001, help="运行端口号 (默认 5001)")
    parser.add_argument("--provider", type=str, default="cosyvoice", choices=["cosyvoice", "dashscope", "azure", "edge"], help="TTS合成服务提供商")
    parser.add_argument("--digital-human", action="store_true", help="启用数字人功能 (仅5003端口)")
    parser.add_argument("--dh-provider", type=str, default="echomimic", choices=["echomimic", "alibaba_cloud"], help="数字人生成引擎")
    parser.add_argument("--demo", action="store_true", help="演示模式 (5004端口): 数字人零付费演示版，生成过程为模拟")
    args = parser.parse_args()

    # 在导入 app 之前，先将配置写入环境变量，保证各模块能正确读取
    os.environ["TTS_PROVIDER"] = args.provider.lower()
    os.environ["DIGITAL_HUMAN_ENABLED"] = "1" if args.digital_human else "0"
    os.environ["DH_PROVIDER"] = args.dh_provider.lower()
    if args.demo:
        # 演示版：完全隔离的演示环境（独立 DB/上传/输出目录），对生产数据库与
        # 生产目录只读；mins 账号数据由 scratch/seed_demo_user.py 从生产库复制
        _base = os.path.dirname(os.path.abspath(__file__))
        os.environ.setdefault("P2V_DB_PATH", os.path.join(_base, 'data', 'p2v_demo.db'))
        os.environ.setdefault("P2V_UPLOAD_DIR", os.path.join(_base, 'static', 'demo_uploads'))
        os.environ.setdefault("P2V_OUTPUT_DIR", os.path.join(_base, 'static', 'demo_outputs'))
        os.environ["DEMO_MODE"] = "1"
        args.digital_human = True
        os.environ["DIGITAL_HUMAN_ENABLED"] = "1"

    # 延迟导入 app 模块
    if args.demo:
        from app_demo import app
    else:
        from app import app
    from waitress import serve

    disable_quick_edit()

    dh_status = f"✅ 已启用 (引擎: {args.dh_provider.upper()})" if args.digital_human else "❌ 未启用"
    demo_status = "✅ 演示模式（零付费，模拟生成）" if args.demo else "❌ 关闭"
    print("==================================================")
    print("  P2V CosyVoice Web App Booting...")
    print(f"  Port:         {args.port}")
    print(f"  TTS Provider: {os.environ['TTS_PROVIDER'].upper()}")
    print(f"  Digital Human: {dh_status}")
    print(f"  Demo Mode:    {demo_status}")
    print("==================================================")
    print(f"--- 正在启动生产级 Waitress 服务器 ---")
    print(f"--- 服务器运行在 http://0.0.0.0:{args.port} ---")
    print(f"--- 现在可以通过浏览器访问 ---")
    
    serve(app, host='0.0.0.0', port=args.port)