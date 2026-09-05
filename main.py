import uiautomator2 as u2
import time
import random
import traceback
import os
import requests
from datetime import datetime


def prevent_suspend():
    """Windows 防止锁屏后进程休眠"""
    try:
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
        print("【电源防护】✅ 已启用防进程挂起")
    except Exception as e:
        print(f"【电源防护】⚠️ 开启失败（仅Windows有效）：{e}")


# ===================== 【配置区，自行修改】 =====================
DEVICE_ID = "192.168.0.107:36935"
CLOCK_APP_PACKAGE = "uni.app.UNI8010A2F"
ENABLE_RANDOM_DELAY = True
START_HOUR, START_MIN = 20, 00
END_HOUR, END_MIN = 21, 00
MAX_RANDOM_SECONDS = 1800
LOCK_PASSWORD = "1234"
WECHAT_IME = "com.tencent.wetype/.plugin.hld.WxHldService"
# 固定坐标【来源于截图】
FIRST_CLICK_X, FIRST_CLICK_Y = 496, 1055  # 圆形打卡按钮
UPDATE_CLOCK_X, UPDATE_CLOCK_Y = 246, 1056 # 更新打卡时间兜底坐标
MAX_WAIT_POPUP = 120    # 最大等待弹窗总时长（秒）
POLL_INTERVAL = 0.1    # 轮询扫描间隔（秒）
POPUP_DELAY_AFTER_CLICK = 1.0  # 点击后先等待1s再开始监测
# =================================================================

# 读取环境变量 ServerChan密钥
SCKEY = os.getenv("SERVERCHAN_API_KEY", "")


def server_chan_send(title: str, desp: str):
    """Server酱消息推送"""
    if not SCKEY:
        print("【通知模块】未配置 SERVERCHAN_API_KEY，跳过推送")
        return
    try:
        url = f"https://sctapi.ftqq.com/{SCKEY}.send"
        resp = requests.post(url, data={"title": title, "desp": desp}, timeout=10)
        print(f"【通知模块】推送结果：{resp.text}")
    except Exception as e:
        print(f"【通知模块】推送异常：{str(e)}")


def wait_until_2030_and_random_delay():
    print("【定时延时模块】=== 开启时段随机延时功能 ===")
    start_h, start_m = START_HOUR, START_MIN
    end_h, end_m = END_HOUR, END_MIN

    while True:
        now = datetime.now()
        current_h = now.hour
        current_m = now.minute
        if (current_h > start_h) or (current_h == start_h and current_m >= start_m):
            print(f"【定时延时模块】到达目标时段，当前时间：{now.strftime('%H:%M:%S')}")
            break
        print(f"【定时延时模块】未到{start_h}:{start_m}，当前{now.strftime('%H:%M:%S')}，60秒后重新检测...")
        time.sleep(60)

    time_end = datetime(now.year, now.month, now.day, end_h, end_m)
    remain_sec = int((time_end - now).total_seconds())
    if remain_sec <= 0:
        msg = "【定时延时模块】已过21:00，今日停止打卡"
        print(msg)
        server_chan_send("打卡任务终止", msg)
        exit(0)

    rand_sec = random.randint(0, min(remain_sec, MAX_RANDOM_SECONDS))
    print(f"【定时延时模块】随机等待 {rand_sec} 秒后执行打卡")
    time.sleep(rand_sec)
    print("【定时延时模块】随机延时结束")


def try_close_popup(d: u2.Device, wait_sec=1.5):
    """关闭弹窗"""
    keywords = ["关闭", "取消", "稍后", "同意", "确定"]
    for kw in keywords:
        try:
            d.xpath(f'//*[contains(@text,"{kw}")]').click(timeout=1)
            print(f"【弹窗处理】点击「{kw}」关闭弹窗")
            time.sleep(wait_sec)
            return True
        except Exception:
            continue
    return False


def unlock_screen(d: u2.Device, max_retry=2):
    """屏幕解锁"""
    width, height = d.window_size()
    for attempt in range(max_retry + 1):
        try:
            print(f"\n【解锁模块】第{attempt+1}次尝试解锁")
            d.swipe(width*0.5, height*0.92, width*0.5, height*0.28, steps=50)
            time.sleep(3.0)

            for num in LOCK_PASSWORD:
                d.xpath(f'//*[@text="{num}"]').click(timeout=2)
                time.sleep(0.4)

            time.sleep(1.2)
            try:
                d.xpath('//*[contains(@text,"确定") or contains(@text,"确认")]').click(timeout=2)
            except Exception:
                d.press("enter")
            time.sleep(3.0)
            print("【解锁模块】✅ 解锁成功\n")
            return
        except Exception as e:
            print(f"【解锁模块】失败: {str(e)}")
            if attempt >= max_retry:
                raise Exception("解锁多次失败，终止任务")
            time.sleep(1.5)


def set_wechat_input_method(d: u2.Device):
    """切换微信输入法"""
    try:
        d.shell(f"settings put secure default_input_method {WECHAT_IME}")
        print("【输入法切换】✅ 切换微信输入法成功")
    except Exception as e:
        print(f"【输入法切换】❌ 失败：{str(e)}")


def polling_wait_success_popup(d: u2.Device, max_wait, interval):
    """
    循环轮询监测打卡成功弹窗（实时监测）
    :param d: 设备对象
    :param max_wait: 最大总等待秒数
    :param interval: 每次扫描间隔
    :return: True=捕获成功弹窗 / False=超时未找到
    """
    print(f"【打卡结果】开始循环监测打卡弹窗，最长等待{max_wait}秒，扫描间隔{interval}s")
    start_time = time.time()
    success_xpath = '//*[contains(@text,"成功")]'
    while True:
        # 判断是否超时
        if time.time() - start_time >= max_wait:
            print(f"【打卡结果】⚠️ 监测超时{max_wait}s，未捕获【成功】弹窗！")
            return False
        # 检测弹窗
        elem = d.xpath(success_xpath)
        if elem.wait(timeout=0.2):
            print("【打卡结果】✅ 实时监测捕获到【成功】弹窗！打卡完成")
            return True
        time.sleep(interval)


def run_clock_task():
    d = None
    original_screen_timeout = ""
    task_desc = ""
    success_flag = False
    try:
        print("【主流程】正在连接手机设备...")
        d = u2.connect(DEVICE_ID)
        d.settings["operation_delay"] = (0.4, 0.4)

        # 保存熄屏设置，临时常亮
        shell_res = d.shell("settings get system screen_off_timeout")
        original_screen_timeout = shell_res.output.strip()
        d.shell("settings put system screen_off_timeout 2147483647")
        d.screen_on()
        print(f"【锁屏控制】原始熄屏时长：{original_screen_timeout} ms，屏幕常亮生效")

        unlock_screen(d)

        # 启动打卡APP
        print(f"【步骤1】启动APP {CLOCK_APP_PACKAGE}")
        d.app_start(CLOCK_APP_PACKAGE, stop=True)
        time.sleep(3)
        for _ in range(3):
            try_close_popup(d)
            time.sleep(1)

        print("【步骤2】等待页面加载15秒")
        time.sleep(15)

        # 进入考勤页面
        print("【步骤3】点击考勤按钮")
        d.xpath('//*[contains(@text,"考勤")]').click(timeout=3)
        time.sleep(3)

        # =====================【核心逻辑：优先检测 更新打卡时间】=====================
        print("【步骤4】开始检测【更新打卡时间】文本")
        time.sleep(2)
        update_xpath = '//*[@text="更新打卡时间"]'
        update_elem = d.xpath(update_xpath)

        click_executed = False
        if update_elem.wait(timeout=4):
            print("【步骤4】✅识别到【更新打卡时间】控件")
            info = update_elem.info
            bounds = info["bounds"]
            x = (bounds["left"] + bounds["right"]) // 2
            y = (bounds["top"] + bounds["bottom"]) // 2
            print(f"【步骤4】控件中心点 x={x}, y={y}，执行坐标点击")
            d.click(x, y)
            click_executed = True
        else:
            print("【步骤4】❌xpath未找到【更新打卡时间】，准备首次打卡")
            # 校验打卡区域
            if d.xpath('//*[contains(@text,"已进入考勤范围")]').wait(timeout=5):
                print("【步骤5】页面正常，执行首次打卡按钮坐标点击")
                d.click(FIRST_CLICK_X, FIRST_CLICK_Y)
                print(f"【步骤5】✅打卡按钮坐标 x={FIRST_CLICK_X},y={FIRST_CLICK_Y}")
                click_executed = True
            else:
                raise Exception("页面不存在【已进入考勤范围】，不在打卡区域，终止！")

        if click_executed:
            # 点击后短暂等待，启动循环实时监测弹窗
            time.sleep(POPUP_DELAY_AFTER_CLICK)
            popup_ok = polling_wait_success_popup(d, MAX_WAIT_POPUP, POLL_INTERVAL)
            if popup_ok:
                task_desc = "✅自动化打卡执行成功，实时监测捕获打卡成功弹窗"
            else:
                task_desc = "⚠️已执行打卡点击操作，但监测超时未捕获成功弹窗，请手动核对打卡记录"
        else:
            raise Exception("未执行任何打卡点击操作")

        print("【主流程】✅ 打卡操作执行完成！")
        set_wechat_input_method(d)
        success_flag = True

    except Exception as err:
        err_info = traceback.format_exc()
        print("\n!!!!!!!!!!【脚本发生致命异常】!!!!!!!!!!")
        print(err_info)
        task_desc = f"❌脚本异常崩溃：\n{str(err)}"
        if d:
            set_wechat_input_method(d)
    finally:
        # 恢复手机熄屏设置
        if d is not None and original_screen_timeout:
            print(f"\n【锁屏控制】恢复原始熄屏时长：{original_screen_timeout} ms")
            d.shell(f"settings put system screen_off_timeout {original_screen_timeout}")
            d.screen_off()
            print("【锁屏控制】屏幕熄灭，流程结束")

        server_chan_send("✅打卡任务成功" if success_flag else "❌打卡任务失败", task_desc)


if __name__ == "__main__":
    prevent_suspend()
    print("========================================")
    print("打卡自动化脚本启动")
    print("========================================")
    if ENABLE_RANDOM_DELAY:
        wait_until_2030_and_random_delay()
    else:
        print("【定时延时模块】时段随机延时功能已关闭，直接执行打卡")

    run_clock_task()