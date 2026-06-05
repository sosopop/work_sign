import cv2
import time
import json
import re
import os
import platform
import threading
import ctypes  # 引入 ctypes 以调用 Windows API
from datetime import datetime
from rapidocr_onnxruntime import RapidOCR
import argparse # 引入 argparse 以支持命令行参数
import sys
import numpy as np
from PIL import Image, ImageDraw, ImageFont

# ================= 工具类：配置加载 =================

def load_config(config_file):
    if not os.path.exists(config_file):
        print(f"[ERROR] 找不到配置文件 {config_file}")
        return None
    try:
        with open(config_file, 'r', encoding='utf-8') as f:
            cfg = json.load(f)
            print(f"[INIT] 配置文件加载成功: {cfg}")
            return cfg
    except Exception as e:
        print(f"[ERROR] 配置文件读取失败: {e}")
        return None

# ================= 工具类：窗口控制 =================

def enforce_window_restrictions(window_name):
    """
    强制设置窗口策略：
    1. 始终置顶
    2. (Windows) 移除关闭按钮
    3. (Windows) 移除最小化/最大化按钮
    """
    # 1. OpenCV 原生置顶尝试
    try:
        cv2.setWindowProperty(window_name, cv2.WND_PROP_TOPMOST, 1)
    except:
        pass

    # 2. Windows 平台底层 API 强制处理
    if platform.system() == 'Windows':
        try:
            hwnd = ctypes.windll.user32.FindWindowW(None, window_name)
            if hwnd:
                GWL_STYLE = -16
                WS_MINIMIZEBOX = 0x00020000
                WS_MAXIMIZEBOX = 0x00010000
                WS_SYSMENU = 0x00080000
                
                HWND_TOPMOST = -1
                SWP_NOMOVE = 0x0002
                SWP_NOSIZE = 0x0001
                SWP_SHOWWINDOW = 0x0040

                # A. 强制置顶
                ctypes.windll.user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, 
                                                  SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)

                # B. 修改样式
                current_style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_STYLE)
                new_style = current_style & ~WS_MINIMIZEBOX & ~WS_MAXIMIZEBOX & ~WS_SYSMENU
                ctypes.windll.user32.SetWindowLongW(hwnd, GWL_STYLE, new_style)
        except Exception as e:
            pass

# ================= 手动触发 OCR：鼠标回调与按钮绘制 =================

ocr_active = False
ocr_start_time = 0
button_rect = None

def start_ocr():
    global ocr_active, ocr_start_time
    if not ocr_active:
        ocr_active = True
        ocr_start_time = time.time()

def on_mouse_click(event, x, y, flags, param):
    if event == cv2.EVENT_LBUTTONDOWN and button_rect is not None:
        x1, y1, x2, y2 = button_rect
        if x1 <= x <= x2 and y1 <= y <= y2:
            start_ocr()

def draw_chinese_button(img, text, rect, bg_color=(0, 165, 255), text_color=(255, 255, 255)):
    """在 OpenCV 图像上用 PIL 绘制带中文文字的按钮"""
    x1, y1, x2, y2 = rect
    cv2.rectangle(img, (x1, y1), (x2, y2), bg_color, -1)
    cv2.rectangle(img, (x1, y1), (x2, y2), (255, 255, 255), 2)

    img_pil = Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
    draw = ImageDraw.Draw(img_pil)

    font_paths = [
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simsun.ttc",
    ]
    font = None
    for fp in font_paths:
        if os.path.exists(fp):
            try:
                font = ImageFont.truetype(fp, 28)
                break
            except Exception:
                continue

    if font is None:
        font = ImageFont.load_default()

    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = x1 + (x2 - x1 - tw) // 2
    ty = y1 + (y2 - y1 - th) // 2

    draw.text((tx, ty), text, font=font, fill=text_color)
    result = cv2.cvtColor(np.array(img_pil), cv2.COLOR_RGB2BGR)
    img[:] = result[:]

# ================= 核心逻辑：时间处理 =================

def get_current_active_slot(slots):
    now = datetime.now()
    current_time_str = now.strftime("%H:%M")
    current_dt = datetime.strptime(current_time_str, "%H:%M")

    for slot in slots:
        start_dt = datetime.strptime(slot['start'], "%H:%M")
        end_dt = datetime.strptime(slot['end'], "%H:%M")
        
        if start_dt <= current_dt <= end_dt:
            return True, slot
            
    return False, None

def parse_ocr_time(text):
    """
    从单个文本块中尝试提取时间。
    支持格式: 
    1. YYYY年MM月DD日HH:MM (例如: 2025年11月26日 12:08)
    2. YYYY-MM-DDHH:MM (例如: 2025-11-2618:01, 允许中间有空格)
    返回: datetime 对象 或 None
    """
    patterns = [
        r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})",
        r"(\d{4})-(\d{1,2})-(\d{1,2})\s*(\d{1,2}):(\d{2})"
    ]
    
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            year, month, day, hour, minute = map(int, match.groups())
            try:
                # 构造 datetime 对象
                dt = datetime(year, month, day, hour, minute)
                return dt, match.group(0)
            except ValueError:
                continue
            
    return None, None

def is_valid_checkin_time(ocr_dt, slot):
    """
    判断 OCR 提取的时间是否有效：
    1. 日期必须是今天 (OCR日期 == 系统当前日期)
    2. 时间必须在 slot 配置的范围内
    """
    now = datetime.now()
    
    # 1. 校验日期
    if ocr_dt.date() != now.date():
        print(f"     [INVALID] 日期不匹配: OCR日期 {ocr_dt.date()} vs 今天 {now.date()}")
        return False

    # 2. 校验时间
    try:
        t_check = ocr_dt.time()
        t_start = datetime.strptime(slot['start'], "%H:%M").time()
        t_end = datetime.strptime(slot['end'], "%H:%M").time()
        
        if t_start <= t_check <= t_end:
            return True
        else:
            print(f"     [INVALID] 时间不在范围内: {t_check} 不在 {t_start}-{t_end}")
            return False
    except ValueError:
        return False

# ================= 主程序 =================

def main():
    global ocr_active, ocr_start_time, button_rect
    # 解析命令行参数
    parser = argparse.ArgumentParser(description="自动签到检测程序")
    parser.add_argument('-c', '--config', type=str, default='config.json', help='配置文件路径 (默认: config.json)')
    args = parser.parse_args()

    config_path = args.config
    print(f"[INFO] 使用配置文件: {config_path}")

    # 1. 加载配置
    config = load_config(config_path)
    if not config: return

    slots = config.get('checkin_time_slots', [])
    target_keywords = set(config.get('target_keywords', []))
    
    # 2. 初始化 OCR
    print("[INIT] 正在初始化 RapidOCR 模型...")
    ocr = RapidOCR()
    print("[INIT] RapidOCR 初始化完成")

    # 状态变量
    cap = None
    
    # 记录已完成打卡的时间段
    processed_slots = set()
    
    # 记录上一次运行的日期，用于跨天重置
    current_run_date = datetime.now().strftime("%Y-%m-%d")

    print("\n" + "="*50)
    print("系统启动成功。程序将自动运行，检测期间窗口将强制置顶且无法关闭。")
    print("支持长期运行，跨天自动重置。")
    print("如需强制退出，请在终端按 Ctrl+C。")
    print("="*50 + "\n")

    try:
        while True:
            # === [新功能] 跨天检测与清理 ===
            # 每次循环检查日期是否变化，如果跨天了，清空历史记录
            now_date_str = datetime.now().strftime("%Y-%m-%d")
            if now_date_str != current_run_date:
                print(f"\n[INFO] 检测到日期变更 ({current_run_date} -> {now_date_str})")
                print("[INFO] 自动清空昨日打卡记录，准备开始新的一天检测。")
                processed_slots.clear()
                current_run_date = now_date_str

            # 获取当前系统状态
            in_slot, active_slot = get_current_active_slot(slots)
            should_activate_camera = False
            current_slot_key = ""
            
            # 判断是否应该开启检测
            if in_slot:
                # 生成唯一key，包含日期，确保每天都会重新检测
                current_slot_key = f"{now_date_str}_{active_slot['start']}"
                
                # 如果这个时间段今天还没打过卡，则开启摄像头
                if current_slot_key not in processed_slots:
                    should_activate_camera = True

            # ================= 分支 A: 需要开启摄像头进行检测 =================
            if should_activate_camera:
                # 如果摄像头没打开，则打开
                if cap is None:
                    print(f"\n[INFO] 进入时间段 {active_slot['start']}-{active_slot['end']} 且未打卡，开启摄像头...")
                    cap = cv2.VideoCapture(0)
                    if not cap.isOpened():
                        print("[ERROR] 无法打开摄像头，等待重试...")
                        cap = None
                        time.sleep(5)
                        continue
                    
                    # 创建窗口并绑定鼠标回调
                    cv2.namedWindow('Auto Check-in', cv2.WINDOW_NORMAL)
                    cv2.setMouseCallback('Auto Check-in', on_mouse_click)

                ret, frame = cap.read()
                if not ret:
                    print("[ERROR] 视频流中断")
                    break

                # UI 顶部状态文字
                ui_color = (0, 165, 255)
                ui_text = f"Click button or press Space to scan [{active_slot['start']}-{active_slot['end']}]"

                # 计算按钮位置
                fh, fw = frame.shape[:2]
                bw, bh = 200, 56
                bx1 = fw // 2 - bw // 2
                by1 = fh - 90
                bx2 = bx1 + bw
                by2 = by1 + bh
                button_rect = (bx1, by1, bx2, by2)

                # 确定按钮文字及是否执行 OCR
                should_ocr = False
                if ocr_active:
                    elapsed = time.time() - ocr_start_time
                    remaining = max(0, 30 - int(elapsed))
                    if remaining > 0:
                        button_text = f"正在识别 ({remaining}s)"
                        should_ocr = True
                    else:
                        ocr_active = False
                        button_text = "点击识别"
                else:
                    button_text = "点击识别"

                draw_chinese_button(frame, button_text, button_rect)

                # ---------------- 自动连续 OCR 识别逻辑 ----------------
                if should_ocr:
                    print(f"\n>>> [OCR CHECK] {datetime.now().strftime('%H:%M:%S')} <<<")

                    result, elapse = ocr(frame)

                    if result:
                        found_keywords = set()
                        found_valid_time = False
                        ocr_time_str = None

                        for line in result:
                            block_text = line[1]
                            for kw in target_keywords:
                                if kw in block_text:
                                    found_keywords.add(kw)

                            extracted_dt, raw_match = parse_ocr_time(block_text)
                            if extracted_dt:
                                print(f"     [TIME] 发现时间: {raw_match} -> {extracted_dt}")
                                if is_valid_checkin_time(extracted_dt, active_slot):
                                    found_valid_time = True
                                    ocr_time_str = extracted_dt.strftime("%Y-%m-%d %H:%M")

                        missing_kws = target_keywords - found_keywords
                        print(f"[RESULT] 关键词: {len(found_keywords)}/{len(target_keywords)}, 时间有效: {found_valid_time}")

                        # 判定成功
                        if not missing_kws and found_valid_time:
                            print("\n" + "★"*30)
                            print(f"★ 打卡成功! 系统判定时间: {ocr_time_str}")
                            print("★"*30 + "\n")

                            cv2.putText(frame, "SUCCESS!", (50, 150), cv2.FONT_HERSHEY_SIMPLEX, 2, (0, 255, 0), 4)
                            cv2.putText(frame, f"Time: {ocr_time_str}", (50, 220), cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 0), 2)
                            cv2.imshow('Auto Check-in', frame)

                            enforce_window_restrictions('Auto Check-in')

                            cv2.waitKey(3000)

                            ocr_active = False
                            processed_slots.add(current_slot_key)
                            print(f"[INFO] 本时段 {active_slot['start']} 已标记完成，准备关闭摄像头。")

                # 画面显示更新
                cv2.putText(frame, ui_text, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.7, ui_color, 2)
                cv2.imshow('Auto Check-in', frame)

                enforce_window_restrictions('Auto Check-in')

                key = cv2.waitKey(1) & 0xFF
                if key == ord(' '):
                    start_ocr()
                elif key == ord('q'):
                    print("[INFO] 用户通过 'q' 键退出")
                    break
            
            # ================= 分支 B: 不在时间段 或 已打卡 =================
            else:
                # 如果摄像头开着，就关掉
                if cap is not None:
                    print(f"[INFO] 停止检测 (不在时段或已完成)，关闭摄像头，系统待机中...")
                    cap.release()
                    cap = None
                    cv2.destroyAllWindows()
                
                # 简单休眠，节省 CPU
                time.sleep(1)

    except KeyboardInterrupt:
        print("\n[INFO] 程序被强制停止")
    finally:
        if cap:
            cap.release()
        cv2.destroyAllWindows()
        print("[INFO] 系统退出")

if __name__ == "__main__":
    main()
