# -*- coding: utf-8 -*-
"""
打卡自动化脚本 V2（浏览器版）
流程：
1. 打开打卡链接
2. 输入账号密码并登录
3. 点击底部TabBar【工作台】切换页面
4. 等待【考勤】菜单图标（attendance.svg）出现并点击
5. 点击【更新打卡时间】，读取打卡时间线中的时间，与点击时刻对比（精确到分钟）
6. Server酱推送结果通知
"""
import time
import random
import traceback
import os
import requests
from datetime import datetime, timedelta

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException


def prevent_suspend():
    """Windows 防止锁屏后进程休眠"""
    try:
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
        print("【电源防护】✅ 已启用防进程挂起")
    except Exception as e:
        print(f"【电源防护】⚠️ 开启失败（仅Windows有效）：{e}")


# ===================== 【配置区，自行修改】 =====================
TARGET_URL = "https://oa-app.soimt.cn:30080/"   # 打卡系统链接
ACCOUNT = "wangke"                     # 账号
PASSWORD = "pass@1234"                   # 密码

# 登录页元素选择器（留空则自动探测）
ACCOUNT_INPUT_SELECTOR = ""   # 如 "#username" / "input[placeholder*='账号']"
PASSWORD_INPUT_SELECTOR = ""  # 默认自动找 input[type=password]

HEADLESS = True              # 是否无头模式（不显示浏览器窗口）
PAGE_TIMEOUT = 30             # 页面加载/元素等待超时（秒）
LOGIN_WAIT_TIMEOUT = 60       # 登录后等待考勤图标出现的超时（秒）

ENABLE_RANDOM_DELAY = True    # 是否启用时段随机延时
START_HOUR, START_MIN = 20, 00
END_HOUR, END_MIN = 21, 00
MAX_RANDOM_SECONDS = 1800

MAX_REFRESH_RETRY = 3         # 某步等待卡住后最多刷新重试次数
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

    now = datetime.now()
    time_end = datetime(now.year, now.month, now.day, end_h, end_m)
    remain_sec = int((time_end - now).total_seconds())
    if remain_sec <= 0:
        msg = f"【定时延时模块】已过{end_h}:{end_m:02d}，今日停止打卡"
        print(msg)
        server_chan_send("打卡任务终止", msg)
        exit(0)

    rand_sec = random.randint(0, min(remain_sec, MAX_RANDOM_SECONDS))
    print(f"【定时延时模块】随机等待 {rand_sec} 秒后执行打卡")
    time.sleep(rand_sec)
    print("【定时延时模块】随机延时结束")


def create_driver():
    """创建Chrome浏览器驱动（Selenium Manager 自动管理 chromedriver）"""
    opts = Options()
    if HEADLESS:
        opts.add_argument("--headless=new")
    opts.add_argument("--start-maximized")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    driver = webdriver.Chrome(options=opts)
    driver.set_page_load_timeout(PAGE_TIMEOUT)
    # 隐藏 webdriver 特征，降低被反爬识别概率
    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"},
    )
    return driver


def js_click(driver, element):
    """uni-app 自定义元素原生点击可能不触发事件，提供 JS 点击兜底"""
    try:
        element.click()
    except Exception:
        driver.execute_script("arguments[0].click();", element)


def open_page(driver):
    """【步骤1】打开打卡链接"""
    print(f"【步骤1】打开打卡链接：{TARGET_URL}")
    driver.get(TARGET_URL)
    time.sleep(3)


def _submit_login(driver):
    """【步骤2】在登录页输入账号密码并提交登录（调用前需已处于登录页）"""
    wait = WebDriverWait(driver, PAGE_TIMEOUT)

    # 定位密码框
    if PASSWORD_INPUT_SELECTOR:
        pwd_input = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, PASSWORD_INPUT_SELECTOR)))
    else:
        pwd_input = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "input[type='password']")))
    print("【步骤2】已定位密码输入框")

    # 定位账号框
    if ACCOUNT_INPUT_SELECTOR:
        acc_input = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, ACCOUNT_INPUT_SELECTOR)))
    else:
        # 自动探测：取页面上第一个可见的非密码文本输入框
        acc_input = None
        for inp in driver.find_elements(By.CSS_SELECTOR, "input"):
            if inp == pwd_input:
                continue
            input_type = (inp.get_attribute("type") or "text").lower()
            if input_type in ("text", "tel", "number", "email") and inp.is_displayed():
                acc_input = inp
                break
        if acc_input is None:
            raise Exception("未找到账号输入框，请配置 ACCOUNT_INPUT_SELECTOR")
    print("【步骤2】已定位账号输入框")

    # 输入账号密码
    acc_input.click()
    acc_input.clear()
    acc_input.send_keys(ACCOUNT)
    time.sleep(0.5)
    pwd_input.click()
    pwd_input.clear()
    pwd_input.send_keys(PASSWORD)
    print("【步骤2】✅ 账号密码输入完成")
    time.sleep(1)

    # 提交登录：优先找登录按钮，找不到则在密码框回车
    login_btn = None
    # 1. 按样式定位 uni-button（登录按钮：class="btn btn-primary"，文本 Submit）
    for css in ["uni-button.btn.btn-primary", ".btn.btn-primary", "uni-button.btn"]:
        try:
            for c in driver.find_elements(By.CSS_SELECTOR, css):
                if c.is_displayed():
                    login_btn = c
                    break
        except Exception:
            continue
        if login_btn:
            break
    # 2. 按文本定位兜底（Submit/登录/登入）
    if login_btn is None:
        xp = ("//*[contains(text(),'Submit') or contains(text(),'登 录') "
              "or contains(text(),'登录') or contains(text(),'登入')]"
              "/ancestor-or-self::*[contains(@class,'btn')][1] | "
              "//uni-button[contains(@class,'btn')] | //button")
        try:
            for c in driver.find_elements(By.XPATH, xp):
                if c.is_displayed():
                    login_btn = c
                    break
        except Exception:
            pass

    if login_btn:
        print(f"【步骤2】点击登录按钮：{(login_btn.text or '').strip()}")
        js_click(driver, login_btn)
    else:
        print("【步骤2】未找到登录按钮，密码框回车提交")
        pwd_input.send_keys(Keys.ENTER)


def do_login(driver):
    """打开链接并输入账号密码登录"""
    open_page(driver)
    _submit_login(driver)


# 考勤菜单图标定位选择器（对文件名敏感，页面改版需同步更新）
ATTENDANCE_ICON_CSS = "uni-image.menu-icon-img img[src*='attendance.svg']"


def _has_attendance_icon(driver):
    """当前页面是否已出现考勤图标（即已处于工作台页面）"""
    try:
        driver.find_element(By.CSS_SELECTOR, ATTENDANCE_ICON_CSS)
        return True
    except NoSuchElementException:
        return False


def dump_page_state(driver, tag):
    """【调试】卡住时保存截图、当前URL、关键HTML片段，便于排查定位失效原因"""
    try:
        base = os.path.dirname(os.path.abspath(__file__))
        shot = os.path.join(base, f"debug_{tag}_{datetime.now().strftime('%H%M%S')}.png")
        driver.save_screenshot(shot)
        print(f"【调试】截图已保存：{shot}")
    except Exception as e:
        print(f"【调试】截图失败：{e}")
    try:
        print(f"【调试】当前URL：{driver.current_url}")
    except Exception as e:
        print(f"【调试】获取URL失败：{e}")
    try:
        html = driver.page_source
        for kw in ("uni-tabbar", "menu-icon", "attendance", "工作台", "考勤"):
            idx = html.find(kw)
            if idx >= 0:
                print(f"【调试】页面含[{kw}]片段：...{html[max(0, idx - 200):idx + 400]}...")
    except Exception as e:
        print(f"【调试】获取页面源码失败：{e}")


# ===================== 【刷新恢复机制】 =====================
def is_login_page(driver):
    """判断当前是否处于未登录状态（页面存在密码输入框）"""
    try:
        driver.find_element(By.CSS_SELECTOR, "input[type='password']")
        return True
    except NoSuchElementException:
        return False


def safe_refresh(driver):
    """刷新页面；刷新失败（页面加载超时等）则重新打开链接"""
    try:
        driver.refresh()
    except Exception:
        print("【刷新恢复】refresh 异常，改为重新打开链接")
        driver.get(TARGET_URL)
    time.sleep(3)


def refresh_and_relogin(driver, step_desc):
    """卡住后返回首页；若回到未登录页则重新登录
    注意：SPA 的 driver.refresh() 会保留当前 hash 路由（可能停留在无TabBar的页面），
    因此这里优先用 driver.get(TARGET_URL) 强制回到首页。
    """
    print(f"【刷新恢复】{step_desc}卡住，返回首页...")
    try:
        driver.get(TARGET_URL)
    except Exception:
        print("【刷新恢复】打开首页异常，改用 refresh")
        try:
            driver.refresh()
        except Exception:
            print("【刷新恢复】refresh 也失败，忽略")
    time.sleep(3)
    if is_login_page(driver):
        print("【刷新恢复】当前为未登录页面，重新执行登录...")
        _submit_login(driver)
    else:
        print("【刷新恢复】仍为登录状态，继续流程")
# =========================================================


def switch_to_workbench(driver):
    """步骤2.5：登录后点击底部 TabBar【工作台】切换页面"""
    # 若当前页面已出现考勤图标，说明已在工作台页面，无需切换
    if _has_attendance_icon(driver):
        print("【步骤2.5】考勤图标已在当前页面，无需切换工作台")
        return

    print("【步骤2.5】等待底部TabBar【工作台】图标出现...")
    for attempt in range(MAX_REFRESH_RETRY + 1):
        try:
            wait = WebDriverWait(driver, PAGE_TIMEOUT)
            tab_icon = wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, ".uni-tabbar__icon.uni-tabbar__icon__diff img[src*='gongzuotai.png']"))
            )
            # 优先点击整个 tabbar 项（点击区域更大），找不到则点击图标容器
            try:
                click_target = tab_icon.find_element(By.XPATH, "ancestor::*[contains(@class,'uni-tabbar__item')][1]")
            except NoSuchElementException:
                try:
                    click_target = tab_icon.find_element(By.XPATH, "ancestor::*[contains(@class,'uni-tabbar__icon')][1]")
                except NoSuchElementException:
                    click_target = tab_icon
            print("【步骤2.5】✅ 工作台图标已出现，执行点击切换页面")
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", click_target)
            time.sleep(0.5)
            js_click(driver, click_target)
            print("【步骤2.5】等待工作台页面加载...")
            time.sleep(3)
            # 点击后快速确认考勤图标是否出现（15秒内），区分“切换失败”与“图标定位失效”
            try:
                WebDriverWait(driver, 15).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, ATTENDANCE_ICON_CSS))
                )
                print("【步骤2.5】✅ 已切换到工作台页面（考勤图标出现）")
            except TimeoutException:
                print("【步骤2.5】⚠️ 点击后15秒内考勤图标未出现，可能切换失败或图标定位失效")
                dump_page_state(driver, "after_click_workbench")
            return
        except TimeoutException:
            dump_page_state(driver, f"workbench_timeout_{attempt}")
            if attempt >= MAX_REFRESH_RETRY:
                raise
            refresh_and_relogin(driver, "【步骤2.5】等待工作台图标")


def wait_and_click_attendance(driver):
    """步骤3：等待考勤菜单图标出现并点击"""
    print(f"【步骤3】等待考勤菜单图标出现（最长{LOGIN_WAIT_TIMEOUT}秒）...")
    for attempt in range(MAX_REFRESH_RETRY + 1):
        try:
            wait = WebDriverWait(driver, LOGIN_WAIT_TIMEOUT)
            # 考勤图标内部的 img 指向 attendance.svg，以此精确定位
            icon_img = wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, ATTENDANCE_ICON_CSS))
            )
            # 点击最外层 .menu-icon 容器
            try:
                menu_icon = icon_img.find_element(By.XPATH, "ancestor::uni-view[contains(@class,'menu-icon')][1]")
            except NoSuchElementException:
                menu_icon = icon_img
            print("【步骤3】✅ 考勤图标已出现，执行点击")
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", menu_icon)
            time.sleep(0.5)
            js_click(driver, menu_icon)
            print("【步骤3】等待考勤页面加载...")
            time.sleep(5)
            return
        except TimeoutException:
            dump_page_state(driver, f"attendance_timeout_{attempt}")
            if attempt >= MAX_REFRESH_RETRY:
                raise
            refresh_and_relogin(driver, "【步骤3】等待考勤图标")
            # 刷新后（无论是否重新登录）都重新切换到工作台页
            switch_to_workbench(driver)


def ensure_attendance_page(driver):
    """刷新恢复：刷新页面，若回到未登录则重新登录，最后重新进入考勤页面"""
    safe_refresh(driver)
    if is_login_page(driver):
        print("【刷新恢复】当前为未登录状态，重新执行登录...")
        _submit_login(driver)
    switch_to_workbench(driver)
    wait_and_click_attendance(driver)


def click_update_timer_and_verify(driver):
    """
    步骤4：点击【更新打卡时间】，读取打卡时间与点击时刻对比（精确到分钟）
    :return: (是否成功, 描述信息)
    """
    print("【步骤4】开始查找【更新打卡时间】...")
    update_elem = None
    for attempt in range(MAX_REFRESH_RETRY + 1):
        try:
            wait = WebDriverWait(driver, PAGE_TIMEOUT)

            # 优先按 class 定位，找不到再按文本定位
            try:
                update_elem = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "uni-view.update-timer")))
                print("【步骤4】通过 .update-timer 定位成功")
            except TimeoutException:
                update_elem = wait.until(
                    EC.presence_of_element_located((By.XPATH, "//*[contains(text(),'更新打卡时间')]"))
                )
                print("【步骤4】通过文本【更新打卡时间】定位成功")
            break
        except TimeoutException:
            if attempt >= MAX_REFRESH_RETRY:
                raise
            ensure_attendance_page(driver)

    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", update_elem)
    time.sleep(0.5)

    # 记录点击时刻并点击
    click_time = datetime.now()
    print(f"【步骤4】点击【更新打卡时间】，点击时刻：{click_time.strftime('%Y-%m-%d %H:%M:%S')}")
    js_click(driver, update_elem)
    time.sleep(3)

    # 读取打卡时间线时间（可能有旧数据，轮询直到刷新为点击后的时间）
    print("【步骤4】读取打卡时间线时间...")
    read_time = None
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            elems = driver.find_elements(By.CSS_SELECTOR, "uni-text.timeline-info-time")
            for e in elems:
                text = (e.text or "").strip()
                if not text:
                    continue
                try:
                    t = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    continue
                # 页面时间已刷新到点击时刻之后（或同刻），取最新一条
                if t >= click_time - timedelta(seconds=2):
                    if read_time is None or t > read_time:
                        read_time = t
        except Exception:
            pass
        if read_time:
            break
        time.sleep(1)

    if read_time is None:
        return False, "⚠️未能读取到有效的打卡时间线时间（.timeline-info-time）"

    # 对比：精确到分钟；容忍点击瞬间跨分钟边界（差值<=60秒且页面时间不早于点击时刻）
    diff_sec = (read_time - click_time).total_seconds()
    click_min_str = click_time.strftime("%Y-%m-%d %H:%M")
    read_min_str = read_time.strftime("%Y-%m-%d %H:%M")
    matched = (click_min_str == read_min_str) or (0 <= diff_sec <= 60)

    if matched:
        desc = (
            f"✅打卡时间校验通过\n\n"
            f"- 点击【更新打卡时间】时刻：{click_time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"- 页面记录打卡时间：{read_time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"- 分钟级对比：一致"
        )
        return True, desc
    else:
        desc = (
            f"⚠️打卡时间校验不一致，请手动核对打卡记录\n\n"
            f"- 点击【更新打卡时间】时刻：{click_time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"- 页面记录打卡时间：{read_time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"- 分钟级对比：不一致"
        )
        return False, desc


def run_clock_task():
    driver = None
    task_desc = ""
    success_flag = False
    try:
        print("【主流程】正在启动浏览器...")
        driver = create_driver()

        do_login(driver)
        switch_to_workbench(driver)
        wait_and_click_attendance(driver)
        ok, desc = click_update_timer_and_verify(driver)
        success_flag = ok
        task_desc = desc

        print("【主流程】✅ 浏览器打卡流程执行完成！")

    except Exception as err:
        err_info = traceback.format_exc()
        print("\n!!!!!!!!!!【脚本发生致命异常】!!!!!!!!!!")
        print(err_info)
        task_desc = f"❌脚本异常崩溃：\n{str(err)}"
    finally:
        if driver is not None:
            try:
                driver.quit()
                print("【主流程】浏览器已关闭")
            except Exception:
                pass
        server_chan_send("✅打卡任务成功" if success_flag else "❌打卡任务失败", task_desc)


if __name__ == "__main__":
    prevent_suspend()
    print("========================================")
    print("打卡自动化脚本 V2（浏览器版）启动")
    print("========================================")
    if ENABLE_RANDOM_DELAY:
        wait_until_2030_and_random_delay()
    else:
        print("【定时延时模块】时段随机延时功能已关闭，直接执行打卡")

    run_clock_task()
