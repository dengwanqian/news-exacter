import datetime
import json
from random import random
from openai import OpenAI
import requests
from requests.compat import urlencode
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.common.exceptions import InvalidSessionIdException, WebDriverException
from webdriver_manager.chrome import ChromeDriverManager
from bs4 import BeautifulSoup
from gne_local import GeneralNewsExtractor
import undetected_chromedriver as uc
import time
import re

import os
import subprocess
from pathlib import Path
from dotenv import load_dotenv
from logger import info, debug, error, warning
from logger import info, debug, error, warning

class NewsExtractor:
    def __init__(self, timeout=30):
        self.timeout = timeout
        self.driver = self.init_driver()
        self.ictdedu_driver = None  # ictdedu.cn专用driver（需非headless模式绕过WAF）
        self.extractor = GeneralNewsExtractor()

        # 加载环境变量
        load_dotenv()

        # 获取API密钥
        self.api_key = os.getenv("WENXIN_API_KEY")
        self.secret_key = os.getenv("WENXIN_SECRET_KEY")
        self.ark_api_key = os.getenv("ARK_API_KEY")
        self.wexin_cookies = os.getenv("wechat_cookie").split("; ")
        for cookie in self.wexin_cookies:
            name, value = cookie.split("=",1)
            print(name + "=" + value)
        self.wexin_params = os.getenv("wechat_querystring").split("?")[1].split("&")
        pass

        
    
    def init_driver(self):
        chrome_options = Options()
        chrome_options.add_argument("--headless")
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--disable-gpu")
        
        # 添加反检测措施
        chrome_options.add_argument("--disable-blink-features=AutomationControlled")
        chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
        chrome_options.add_experimental_option("useAutomationExtension", False)
        
        # 解析可用的chromedriver：优先复用缓存中能实际执行且主版本匹配的driver
        # Smart App Control会拦截新下载、尚未积累云信誉的chromedriver（[WinError 4551]）
        driver_path = self._resolve_chromedriver()
        info(f"使用ChromeDriver: {driver_path}", "selenium")
        service = Service(driver_path)
        driver = webdriver.Chrome(service=service, options=chrome_options)
        
        # 进一步反检测
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
            "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        })
        
        driver.set_page_load_timeout(self.timeout)
        driver.implicitly_wait(10)
        return driver

    def _probe_driver(self, driver_path, expected_major):
        """执行 chromedriver --version，验证 driver 是否可执行且主版本匹配

        Smart App Control 会拦截新下载、尚未积累云信誉的 chromedriver，
        此时启动进程会抛出 [WinError 4551] 应用程序控制策略已阻止此文件。
        """
        if not os.path.exists(driver_path):
            return False
        try:
            result = subprocess.run(
                [driver_path, "--version"],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=0x08000000,  # CREATE_NO_WINDOW，避免弹出控制台窗口
            )
            match = re.search(r"ChromeDriver\s+(\d+)\.", result.stdout or "")
            if result.returncode != 0 or not match:
                warning(f"ChromeDriver 无法正常执行: {driver_path}", "selenium")
                return False
            major = int(match.group(1))
            if expected_major and major != expected_major:
                warning(f"ChromeDriver 版本不匹配，跳过: {driver_path} (主版本 {major} != Chrome {expected_major})", "selenium")
                return False
            return True
        except OSError as e:
            warning(f"ChromeDriver 被系统策略拦截，无法执行: {driver_path} ({e})", "selenium")
            return False
        except Exception as e:
            warning(f"ChromeDriver 检测失败: {driver_path} ({e})", "selenium")
            return False

    @staticmethod
    def _iter_cached_chromedrivers():
        """按版本从新到旧枚举 webdriver-manager 缓存中的 chromedriver.exe"""
        cache_root = Path.home() / ".wdm" / "drivers" / "chromedriver"

        def version_key(exe):
            try:
                return tuple(int(part) for part in exe.parent.parent.name.split("."))
            except ValueError:
                return ()

        try:
            return sorted(cache_root.rglob("chromedriver.exe"), key=version_key, reverse=True)
        except OSError:
            return []

    def _resolve_chromedriver(self):
        """选择可用的 chromedriver

        直接使用 ChromeDriverManager().install() 返回的最新版，在启用 Smart App Control
        的机器上会因新下载的 driver 尚未积累云信誉而被拦截（[WinError 4551]），
        因此优先在缓存中挑选主版本匹配且能实际执行的 driver。
        """
        chrome_major = self._get_chrome_major_version()

        for exe in self._iter_cached_chromedrivers():
            if self._probe_driver(str(exe), chrome_major):
                info(f"复用缓存中的 ChromeDriver: {exe}", "selenium")
                return str(exe)

        # 缓存中没有可用版本时，让 webdriver-manager 下载最新版并验证
        try:
            downloaded = ChromeDriverManager().install()
            if self._probe_driver(downloaded, chrome_major):
                info(f"使用 webdriver-manager 下载的 ChromeDriver: {downloaded}", "selenium")
                return downloaded
        except Exception as e:
            warning(f"webdriver-manager 获取 ChromeDriver 失败: {e}", "selenium")

        # 最后尝试项目目录下的本地 driver
        local_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chromedriver.exe")
        if self._probe_driver(local_path, chrome_major):
            info(f"使用项目目录下的本地 ChromeDriver: {local_path}", "selenium")
            return local_path

        raise RuntimeError(
            "没有找到可用的 ChromeDriver：缓存和项目目录中的 driver 均无法执行或与 Chrome "
            f"{chrome_major} 主版本不匹配。若日志提示“应用程序控制策略已阻止此文件”，"
            "说明 Windows Smart App Control 拦截了 chromedriver，可在“Windows 安全中心 → "
            "应用和浏览器控制 → 智能应用控制”中关闭后重试，或将与 Chrome 主版本一致的 "
            "chromedriver.exe 手动放入项目目录。"
        )

    def _get_chrome_major_version(self):
        """自动检测本机Chrome浏览器主版本号"""
        try:
            # Windows: 从注册表获取Chrome版本
            import winreg
            for path in [
                r"SOFTWARE\Google\Chrome\BLBeacon",
                r"SOFTWARE\WOW6432Node\Google\Chrome\BLBeacon",
            ]:
                try:
                    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path)
                    version, _ = winreg.QueryValueEx(key, "version")
                    winreg.CloseKey(key)
                    major = int(version.split(".")[0])
                    info(f"检测到本机Chrome版本: {version} (主版本: {major})", "selenium")
                    return major
                except (FileNotFoundError, OSError):
                    continue
            # 备用方案: 直接运行chrome --version
            for chrome_path in [
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            ]:
                if os.path.exists(chrome_path):
                    result = subprocess.run([chrome_path, "--version"], capture_output=True, text=True, timeout=5)
                    # 输出格式: "Google Chrome 151.0.7922.137"
                    version_str = result.stdout.strip().split()[-1]
                    major = int(version_str.split(".")[0])
                    info(f"检测到本机Chrome版本: {version_str} (主版本: {major})", "selenium")
                    return major
        except Exception as e:
            warning(f"自动检测Chrome版本失败: {e}", "selenium")
        return None

    def _init_ictdedu_driver(self):
        """初始化ictdedu.cn专用driver，使用undetected_chromedriver非headless模式绕过瑞数WAF"""
        try:
            options = uc.ChromeOptions()
            options.add_argument('--no-sandbox')
            options.add_argument('--disable-dev-shm-usage')
            # 不指定本地chromedriver路径，让uc自动管理driver
            # uc需要打补丁修改chromedriver二进制文件，本地文件可能因权限问题无法写入
            # 自动检测本机Chrome版本，确保下载匹配的ChromeDriver
            chrome_major = self._get_chrome_major_version()
            uc_kwargs = {"options": options}
            if chrome_major:
                uc_kwargs["version_main"] = chrome_major
            driver = uc.Chrome(**uc_kwargs)
            driver.set_page_load_timeout(self.timeout)
            info("ictdedu.cn专用WebDriver初始化完成", "selenium")
            return driver
        except Exception as e:
            error(f"ictdedu.cn专用WebDriver初始化失败: {e}", "selenium")
            if "4551" in str(e) or "应用程序控制策略" in str(e):
                error("undetected_chromedriver 需要修改 driver 二进制文件，修改后的文件会被 Smart App Control "
                      "拦截，导致该来源无法抓取；其他来源不受影响。如需抓取该来源，请先关闭 Smart App Control。", "selenium")
            return None

    def _ensure_ictdedu_driver(self):
        """确保ictdedu专用driver可用"""
        if self.ictdedu_driver is None:
            self.ictdedu_driver = self._init_ictdedu_driver()
        else:
            try:
                self.ictdedu_driver.title
            except Exception:
                self._close_ictdedu_driver()
                self.ictdedu_driver = self._init_ictdedu_driver()
        return self.ictdedu_driver

    def get_article_links(self, fakeid="Mzg4MTAwMzgxNw==", begin=0,count=5,url="https://mp.weixin.qq.com/cgi-bin/appmsgpublish"):
        #url = "https://mp.weixin.qq.com/cgi-bin/appmsgpublish"
        params = {}
        for param in self.wexin_params:
            name, value = param.split("=",1)
            params[name] = value

        params["fakeid"] = fakeid
        params["begin"] = begin
        params["count"] = count
        '''
        params = {
            "sub":"list",
            "search_field":"null",
            "begin": begin,
            "count": count,
            "query":"",
            "fakeid":fakeid,
            "type":"101_1",
            "free_publish_type":"1",
            "sub_action":"list_ex",
            "fingerprint":" ",
            "token":"747986180",
            "lang":"zh_CN",
            "f":"json",
            "ajax":"1"
        }
        '''
        # 将参数编码为查询字符串
        query_string = urlencode(params)

        # 拼接完整 URL
        full_url = f"{url}?{query_string}"
        # 或使用 urljoin（更安全，处理基础 URL 末尾是否有 / 的情况）
        # full_url = urljoin(base_url, f"?{query_string}")

        driver = self.driver

        driver.get(url)
        driver.implicitly_wait(2)
        
        '''
        # 设置cookie
        driver.add_cookie({"name": "appmsglist_action_3698171553", "value": "card"})
        driver.add_cookie({"name": "ua_id", "value": "gGciSNABsRG3YVjYAAAAAP3VzldzkVQpLuyW5trVEZU="})
        driver.add_cookie({"name": "wxuin", "value": "72840348896290"})
        driver.add_cookie({"name": "mm_lang", "value": "zh_CN"})
        driver.add_cookie({"name": "cert", "value": "etdJX8xT3oYOdzfDjW5AoMu3Nqu7zHaI"})
        driver.add_cookie({"name": "rand_info", "value": "CAESIHhReagY2zVfisxyfJ+5THLdltUd8GV+J8ttkaAzduRE"})
        driver.add_cookie({"name": "slave_bizuin", "value": "3698171553"})
        driver.add_cookie({"name": "data_bizuin", "value": "3698171553"})
        driver.add_cookie({"name": "bizuin", "value": "3698171553"})
        driver.add_cookie({"name": "data_ticket", "value": "BquUuCVDR438aB0N+ADA+GXzj+oKQM9ESmsdjolt2GvN8WGFJovX4BGLxvXyp1Wv"}) 
        driver.add_cookie({"name": "slave_user", "value": "gh_1b1c72a05bb7"})
        driver.add_cookie({"name": "xid", "value": "ce227841f747029bc23ebc19fa0ec802"}) 
        driver.add_cookie({"name": "_clsk", "value": "x90bsd|1773104838504|3|1|mp.weixin.qq.com/weheat-agent/payload/record"})
        driver.add_cookie({"name": "_clck", "value": "3698171553|1|g48|0"})

        #driver.add_cookie({"name": "pass_ticket", "value": "0_1f8c7e4d2c0e8e3f2b4a3e3c4a4d5b4"})
        #driver.add_cookie({"name": "rewardsn", "value": ""})
        driver.add_cookie({"name": "wxtokenkey", "value": "777"})
        #driver.add_cookie({"name": "wxuinkey", "value": "777"})

        driver.add_cookie({"name": "slave_sid", "value": "ZXk1UnRBTnRaeFYwMkN0RzZLOV9nXzhZM0FaWGxrWUpyNmVNd0N2X2sxME5wdEpWQUFJMmZmUHNnZGJnQXRLenZsblpFcGltN1FpV1lTaktNVWRHWlh1dkpTUVl5eWJ1TEQzNHBqYml6OEo1YzFORFdKUWYyYWd2YzVaSXBnRHBSWGd1VmxBaDJ5ZVpkOUhR"})
        '''
        for cookie in self.wexin_cookies:
            name, value = cookie.split("=",1)
            print('add cookie:'+ name+'='+value)
            driver.add_cookie({"name": name, "value": value})

        driver.get(full_url)

 
        # 等待页面加载完成
        driver.implicitly_wait(5)

        # 获取页面源码
        page_source = driver.page_source

        soup = BeautifulSoup(page_source, "html.parser")
                
        # pre标签
        moe_list_pre = soup.find("pre")
        if moe_list_pre:
                page_source = moe_list_pre.text
        
        data_json = json.loads(page_source)
        if data_json["base_resp"] and data_json["base_resp"]["err_msg"] == 'invalid session':
            error("invalid session, 请手工登录微信公众号平台,获取相关参数并更新.env中的wechat_cookie和wechat_querystring")
            #exit()
            return []
        elif data_json["base_resp"] and data_json["base_resp"]["err_msg"] == 'invalid args':
            error(f"获取发布列表失败: {data_json['base_resp']['err_msg']}")
            return []
        elif data_json["base_resp"] and data_json["base_resp"]["err_msg"] == 'freq control':
            error(f"获取发布列表失败: {data_json['base_resp']['err_msg']}")
            pass
        
        
        publish_list = json.loads(data_json["publish_page"])["publish_list"]
        links = []
        for publish_item in publish_list:
            publish_info=json.loads(publish_item["publish_info"])
            #print(publish_info)
            
            for i in range(len(publish_info["appmsgex"])):
                one_item = publish_info["appmsgex"][i]
                title,link, update_time = one_item["title"],one_item["link"],one_item["update_time"]
                #将日期由长整型转换为日期时间对象
                pub_time=datetime.datetime.fromtimestamp(int(update_time))
                links.append(link)

        return links

    def _ensure_driver(self):
        """检查 driver 是否可用，如果不可用则重新初始化"""
        try:
            # 尝试执行一个简单命令来验证 session 是否有效
            if self.driver:
                self.driver.title
                return True
        except (InvalidSessionIdException, WebDriverException):
            warning("WebDriver 会话已失效，正在重新初始化...", "selenium")
        
        # 如果 driver 不存在或 session 无效，重新初始化
        try:
            if self.driver:
                try:
                    self.driver.quit()
                except Exception:
                    pass
        except Exception:
            pass
        
        self.driver = self.init_driver()
        info("WebDriver 重新初始化完成", "selenium")
        return True

    @staticmethod
    def _is_blank_page(page_source):
        """判断渲染结果是否为空壳页面（被反爬拦截或加载未完成时body没有内容）

        需要同时满足“几乎没有可见文字”和“body内没有实际元素”两个条件，
        避免把正常但简短的页面误判为空白。
        """
        if not page_source:
            return True
        body_match = re.search(r"<body[^>]*>(.*?)</body>", page_source, re.S | re.I)
        inner_html = body_match.group(1) if body_match else page_source
        # 脚本和样式里的文字不是可见内容，先剔除
        inner_html = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", "", inner_html, flags=re.S | re.I)
        visible_text = re.sub(r"<[^>]*>", "", inner_html)
        element_count = len(re.findall(r"<[a-zA-Z][^>]*>", inner_html))
        return len(visible_text.strip()) < 20 and element_count == 0

    # 这些来源是服务端渲染的纯静态页面，且会被 Chrome 的 HTTPS-First 拦掉（见 _fetch_static_page 说明），
    # 因此不走浏览器，直接 HTTP 抓取
    STATIC_FETCH_HOSTS = ("www.moe.gov.cn",)

    def _fetch_static_page(self, url):
        """不启动浏览器，直接用HTTP请求获取静态页面源码

        教育部官网的https端会用302把访问者跳回http，而Chrome在导航阶段就把http升级成https，
        随后把这条“不安全重定向”拦截掉（net::ERR_BLOCKED_BY_CLIENT），渲染结果只剩空壳页面，
        所以这类页面绕过浏览器抓取。
        """
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9"
        }
        max_retries = 2
        for attempt in range(max_retries):
            try:
                debug(f"正在静态获取页面: {url} (尝试 {attempt + 1}/{max_retries})", "http")
                response = requests.get(url, headers=headers, timeout=20)
                if response.status_code == 200:
                    # 响应头没声明charset时requests按ISO-8859-1解码，中文会变乱码，这里按页面自身的UTF-8处理
                    if "charset" not in response.headers.get("Content-Type", "").lower():
                        response.encoding = "utf-8"
                    return response.text
                warning(f"静态获取返回状态码 {response.status_code}: {url} (尝试 {attempt + 1}/{max_retries})", "http")
            except requests.RequestException as e:
                error(f"静态获取失败 {url}: {e} (尝试 {attempt + 1}/{max_retries})", "http")
            if attempt < max_retries - 1:
                time.sleep(3)
        return None

    def get_rendered_page(self, url):
        # 静态来源优先走HTTP直连，避免被Chrome的不安全重定向拦截后只剩空壳页面
        if any(host in url for host in self.STATIC_FETCH_HOSTS):
            page_source = self._fetch_static_page(url)
            if page_source and not self._is_blank_page(page_source):
                return page_source
            warning(f"静态获取未拿到有效页面，回退浏览器渲染: {url}", "http")

        max_retries = 2
        for attempt in range(max_retries):
            try:
                # 确保 driver 可用
                self._ensure_driver()
                
                debug(f"正在获取页面: {url} (尝试 {attempt + 1}/{max_retries})")
                self.driver.get(url)
                
                # 针对ictdedu.cn使用专用driver（绕过瑞数WAF）
                if "www.ictdedu.cn" in url:
                    driver = self._ensure_ictdedu_driver()
                    if not driver:
                        error("ictdedu.cn专用driver不可用", "selenium")
                        return None
                    debug(f"使用ictdedu专用driver获取页面: {url}")
                    driver.get(url)
                    time.sleep(15)
                    for i in range(1):
                        driver.execute_script("window.scrollBy(0, 1000);")
                        time.sleep(4)
                    #with open("ictdedu_page.html", "w", encoding="utf-8") as f:
                        #f.write(driver.page_source)
                    return driver.page_source
                # 针对今日头条增加更长的等待时间
                elif "toutiao.com" in url:
                    time.sleep(15)  # 更长的等待时间
                    for i in range(1):
                        self.driver.execute_script("window.scrollBy(0, 1000);")
                        time.sleep(4)
                else:
                    time.sleep(10)  # 普通网站的等待时间
                
                page_source = self.driver.page_source
                # 空壳页面交给下游只会解析出0条链接，这里直接重试，最后一次仍为空则返回None让调用方跳过
                if self._is_blank_page(page_source):
                    warning(f"页面渲染为空，可能未加载完成或被拦截: {url} (尝试 {attempt + 1}/{max_retries})", "selenium")
                    if attempt == max_retries - 1:
                        return None
                    time.sleep(3)
                    continue
                return page_source
            except InvalidSessionIdException:
                error(f"WebDriver 会话失效，尝试重新连接... (尝试 {attempt + 1}/{max_retries})", "selenium")
                # 强制重置 driver，下次循环会重新初始化
                self.driver = None
                if attempt == max_retries - 1:
                    return None
                time.sleep(2)
            except WebDriverException as e:
                error(f"WebDriver 异常 {url}: {e}", "selenium")
                # 如果是会话相关错误，尝试重置
                if "session" in str(e).lower() or "no such window" in str(e).lower():
                    self.driver = None
                    if attempt == max_retries - 1:
                        return None
                    time.sleep(2)
                else:
                    return None
            except Exception as e:
                import traceback
                traceback.print_exc()
                error(f"获取渲染页面失败 {url}: {e}")
                error(traceback.format_exc())
                return None
    
    def extract_news_links(self, page_source, base_url):
        info(f"开始提取链接: {base_url}")
        

        links = []
        
        # 1. 针对教育部网站的特殊处理 - 只提取class="moe-list"的div下的链接
        if "moe.gov.cn" in base_url:
            info("教育部网站特殊处理", "extract")
            soup = BeautifulSoup(page_source, "html.parser")
            
            # 查找class="moe-list"的div标签
            moe_list_div = soup.find("div", class_="moe-list")
            
            if moe_list_div:

                # 提取该div下所有a标签的href属性
                a_tags = moe_list_div.find_all("a", href=True)

                
                for a_tag in a_tags:
                    href = a_tag["href"]
                    if href and href not in ["#", "javascript:"]:
                        
                        # 构建完整URL - 在教育部网站条件块内部处理所有相对路径
                        full_url = self.make_full_url(base_url, href)                        
                        links.append(full_url)
                
                if links:
                    # 去重
                    unique_links = list(set(links))
                    info(f"教育部网站提取到 {len(unique_links)} 条链接", "extract")
                    #return unique_links
                    return links
            else:
                warning("未找到class='moe-list'的div标签", "extract")
                return []
        
        # 2. 针对今日头条网站的特殊处理
        elif "toutiao.com" in base_url:
            info("今日头条网站特殊处理", "extract")

            soup = BeautifulSoup(page_source, "html.parser")
            
            # 1. 尝试查找class="main-l"的div标签
            main_l_div = soup.find("div", class_="main-l")
            
            if main_l_div:

                
                # 提取该div下所有a标签的href属性
                a_tags = main_l_div.find_all("a", href=True)
                
                for a_tag in a_tags:
                    href = a_tag["href"]
                    if href and href not in ["#", "javascript:"]:
                        
                        # 构建完整URL
                        full_url = self.make_full_url(base_url, href)
                        
                        links.append(full_url)
                
                if links:
                    # 去重
                    unique_links = list(set(links))
                    info(f"今日头条网站提取到 {len(unique_links)} 条链接", "extract")
                    return unique_links
            else:
                warning("未找到class='main-l'的div标签", "extract")
                return []

        
        # 3. 针对www.ictdedu.cn/news/网站的特殊处理 
        elif "www.ictdedu.cn/news/" in base_url:
            info("www.ictdedu.cn/news/网站特殊处理", "extract")
            soup = BeautifulSoup(page_source, "html.parser")

            # 提取新闻列表区域 <div class="list"> 下 <ul class="media"> 中的链接
            list_div = soup.find("div", class_="list")
            if list_div:
                media_ul = list_div.find("ul", class_="media")
                if media_ul:
                    a_tags = media_ul.find_all("a", href=True)
                    for a_tag in a_tags:
                        href = a_tag["href"]
                        if href and href.startswith("http") and ".shtml" in href:
                            links.append(href)
                            if len(links) >= 20:
                                break
                        
                    if links:
                        unique_links = list(set(links))
                        info(f"www.ictdedu.cn提取到 {len(unique_links)} 条链接", "extract")
                        return unique_links
                else:
                    warning("未找到class='media'的ul标签", "extract")
            else:
                warning("未找到class='list'的div标签", "extract")
            return []

        
        # 4. 针对ai-bot.cn网站的特殊处理 - 只提取class="news-item"的div下的前10条链接
        elif "ai-bot.cn" in base_url:
            info("ai-bot.cn网站特殊处理", "extract")
            soup = BeautifulSoup(page_source, "html.parser")
            
            # 查找所有class="news-item"的div标签
            news_divs = soup.find_all("div", class_="news-list")
            
            if news_divs:
                
                # 只处理前10个news-item
                processed_count = 0
                max_items = 10
                
                for news_div in news_divs:
                    if processed_count >= max_items:
                        break
                    
                    # 提取该div下所有a标签的href属性
                    a_tags = news_div.find_all("a", href=True)
                    
                    for a_tag in a_tags:
                        href = a_tag["href"]
                        if href and href not in ["#", "javascript:"]:
                            
                            # 构建完整URL
                            full_url = self.make_full_url(base_url, href)
                            links.append(full_url)
                            print(full_url)
                            processed_count += 1
                            if processed_count >= max_items:
                                break
                    
                    
                
                if links:
                    # 去重并只返回前10条
                    unique_links = list(set(links))[:10]
                    info(f"ai-bot.cn网站提取到 {len(unique_links)} 条链接", "extract")
                    return unique_links
            else:
                warning("未找到class='news-list'的div标签", "extract")
                return []
        
        # 5. 针对beijing.gov.cn网站的特殊处理 - 只提取class="listBox"的div下的链接
        elif "beijing.gov.cn" in base_url:
            info("beijing.gov.cn网站特殊处理", "extract")
            soup = BeautifulSoup(page_source, "html.parser")
            

            # 查找class="listBox"的div标签
            listbox_ul = soup.find("ul", class_="list")
            
            if listbox_ul:
                
                # 提取该div下所有a标签的href属性
                a_tags = listbox_ul.find_all("a", href=True)

                for a_tag in a_tags:
                    href = a_tag["href"]
                    if href and href not in ["#", "javascript:"]:
                        
                        # 构建完整URL
                        if href.startswith("http"):
                            full_url = href
                        else:
                            # 确保base_url格式正确
                            if base_url.endswith("/index.html"):
                                base_url = base_url[:-11]
                            
                            # 确保base_url以/结尾
                            if not base_url.endswith("/"):
                                base_url += "/"
                            
                            # 处理各种相对路径
                            if href.startswith("/"):
                                # 根相对路径
                                full_url = base_url.split("://")[0] + "://" + base_url.split("://")[1].split("/")[0] + href
                            elif href.startswith("../"):
                                # 父目录相对路径
                                full_url = base_url + href
                            elif href.startswith("./"):
                                # 当前目录相对路径
                                full_url = base_url + href[2:]
                            else:
                                # 直接以文件名开头的相对路径
                                full_url = base_url + href
                        
                        links.append(full_url)
                
                if links:
                    # 去重
                    unique_links = list(set(links))
                    info(f"beijing.gov.cn网站提取到 {len(unique_links)} 条链接", "extract")
                    return unique_links
            else:
                warning("未找到class='listBox'的div标签", "extract")
                return []
        elif "news.bfsu.edu.cn" in base_url:
            info("北京外国语大学网站特殊处理", "extract")
            soup = BeautifulSoup(page_source, "html.parser")
            
            # 查找class="listBox"的div标签
            listbox_div = soup.find("div", class_="page-list")
            
            if listbox_div:
                
                # 提取该div下所有a标签的href属性
                a_tags = listbox_div.find_all("a", href=True)

                for a_tag in a_tags:
                    href = a_tag["href"]
                    if href and href not in ["#", "javascript:"]:
                        
                        # 构建完整URL
                        full_url = self.make_full_url(base_url, href)
                        links.append(full_url)
                        if len(links) > 10:
                            break
                
                if links:
                    # 去重
                    unique_links = list(set(links))
                    info(f"北京外国语大学网站提取到 {len(unique_links)} 条链接", "extract")                
                    return unique_links
            else:                
                warning("未找到class='page-list'的div标签", "extract")
                return []
        
        elif "itc.bfsu.edu.cn" in base_url:
            info("北京外国语大学-信息中心网站特殊处理", "extract")
            soup = BeautifulSoup(page_source, "html.parser")
            
            # 查找class="listBox"的div标签
            listbox_ul = soup.find("ul", class_="m-listb2")
            
            if listbox_ul:
                
                # 提取该div下所有a标签的href属性
                a_tags = listbox_ul.find_all("a", href=True)

                for a_tag in a_tags:
                    href = a_tag["href"]
                    if href and href not in ["#", "javascript:"]:
                        
                        # 构建完整URL
                        full_url = self.make_full_url(base_url, href)
 
                        links.append(full_url) 
                        if len(links) > 5:
                            break
                
                if links:
                    # 去重
                    unique_links = list(set(links))
                    info(f"北京外国语大学-信息中心网站提取到 {len(unique_links)} 条链接", "extract")                
                    return unique_links
            else:
                warning("未找到class='m-listb2'的ul标签", "extract")
                return None  
        elif "edudigital123.com/article/" in base_url:
            '''
            info("智教说资讯网站特殊处理", "extract")
            soup = BeautifulSoup(page_source, "html.parser")
            
            # 查找class="listBox"的div标签
            listbox_div = soup.find("div", class_="newlistbox")
            if listbox_div:
                a_tags = listbox_div.find_all("a", href=True)
                href = None
                for a_tag in a_tags:
                        if  a_tag.text and "动态周报"  in a_tag.text:
                            href = a_tag["href"]
                            break
                if not href:
                    warning("未找到包含'动态周报'的链接", "extract")
                    return None
   
                # 构建完整URL
                source_url = self.make_full_url(base_url, href)

                page_source = self.get_rendered_page(source_url)
                if not page_source:
                    return None
                
                info("智教说资讯网站特殊处理:"+source_url, "extract")
                soup = BeautifulSoup(page_source, "html.parser")
            
                # 查找class="textBox"的div标签
                located_tag = soup.find("div", class_="textbox")
            
                if located_tag:
                    # 提取该div下所有a标签的href属性
                    a_tags = located_tag.find_all("a", href=True)
                
                    for a_tag in a_tags:
                        grandparent=a_tag.parent.parent
                        if not (grandparent and grandparent.find_previous_sibling("h3")):
                            continue
                        content_str=grandparent.find_previous_sibling("h3").text.strip() if grandparent else ""
                        if not content_str or content_str not in ["系统上线与功能迭代","行业会议","工作推进","工作成果","工作总结"]:
                            continue

                        target_strong=a_tag.find_previous_sibling("strong")
                        author = target_strong.text.strip() if target_strong else ""
                        if "大学" not in author:
                            continue
                        href = a_tag["href"]
                        if href and href not in ["#", "javascript:"]:
                        
                            # 构建完整URL
                            full_url = self.make_full_url(base_url, href)

                            links.append({"url":full_url,"author":author}) 
                            if len(links) > 50:
                                break
                
                    if links:
                        info(f"智教说资讯网站提取到 {len(links)} 条链接", "extract")                
                        return links
            else:
                warning("未找到class='newlistbox'的div标签", "extract")
                return None        
            '''

            info("智教说资讯网站链接处理", "extract")
            soup = BeautifulSoup(page_source, "html.parser")
            
            # 查找class="listBox"的div标签
            listbox_div = soup.find("div", class_="newlistbox")

            if listbox_div:
                # 提取该div下所有a标签的href属性
                a_tags = listbox_div.find_all("a", href=True)

                for a_tag in a_tags:
                    href = a_tag["href"]
                    if href and href not in ["#", "javascript:"] :
                        if "/article" not in href:
                            continue
                        # 构建完整URL
                        full_url = self.make_full_url(base_url, href)
 
                        links.append(full_url) 
                        if len(links) > 50:
                            break
                
                if links:
                    # 去重
                    unique_links = list(set(links))
                    info(f"智教说资讯网站提取到 {len(unique_links)} 条链接", "extract")                
                    return unique_links
            else:
                warning("未找到class='newlistbox'的div标签", "extract")
                return None  
        elif "www.edu.cn" in base_url:
            info("中国教育和科研计算机网特殊处理", "extract")
            soup = BeautifulSoup(page_source, "html.parser")
            
            # 查找class="moe-list"的ul标签
            section2_div = soup.find("div", class_="section2")
            
            if section2_div:
                # 提取该ul下所有a标签的href属性
                a_tags = section2_div.find_all("a", href=True)
                
                for a_tag in a_tags:
                    href = a_tag["href"]
                    if href and href not in ["#", "javascript:"]:
                        
                        # 构建完整URL
                        full_url = self.make_full_url(base_url, href)

                        links.append(full_url) 
                        if len(links) > 50:
                            break
                
                if links:
                    # 去重
                    unique_links = list(set(links))
                    info(f"教育科研网提取到 {len(unique_links)} 条链接", "extract")                
                    return unique_links
            else:
                warning("未找到class='moe-list'的ul标签", "extract")
                return None
        #  通用链接提取逻辑（适用于其他网站或教育部网站未找到moe-list的情况）
        href_pattern = re.compile(r'href=["\'](.*?)["\']')
        all_hrefs = href_pattern.findall(page_source)
        debug(f"使用正则提取到 {len(all_hrefs)} 个href属性", "extract")

        
        for href in all_hrefs:
            if not href or href in ["#", "javascript:"]:
                continue
                
            # 构建完整URL
            full_url = self.make_full_url(base_url, href)            
            links.append(full_url)
        
        # 3. 过滤重复链接
        unique_links = list(set(links))
        debug(f"去重后链接数量: {len(unique_links)}", "extract")
        
        # 4. 通用新闻链接过滤
        news_links = []
        for link in unique_links:
            link_lower = link.lower()
            
            # 排除明显不是新闻的链接
            if any(exclude in link_lower for exclude in ["javascript:", "mailto:", ".css", ".js", ".png", ".jpg", ".gif", ".pdf", ".doc", ".xls"]):
                continue
                
            # 包含新闻相关关键词的链接
            if any(keyword in link_lower for keyword in ["news", "article", "content", "info", "detail"]):
                news_links.append(link)
                debug(f"添加新闻链接: {link}", "extract")
            # 包含日期模式的链接
            elif re.search(r'\d{4}/\d{1,2}/\d{1,2}', link_lower):
                news_links.append(link)
                debug(f"添加日期链接: {link}", "extract")
            # 较长的链接（可能是新闻详情页）
            elif len(link) > 80 and ".html" in link_lower:
                news_links.append(link)
                debug(f"添加长链接: {link}", "extract")
        
        info(f"最终提取到 {len(news_links)} 条新闻链接", "extract")

        return news_links if news_links else unique_links[:20]  # 至少返回一些链接
    
    def _format_publish_time(self, publish_time):
        """将发布时间统一格式化为 'YYYY年M月D日 HH:MM' 格式"""
        if not publish_time:
            return ""
        formats = [
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d",
            "%Y年%m月%d日 %H:%M:%S",
            "%Y年%m月%d日 %H:%M",
            "%Y年%m月%d日",
            "%Y/%m/%d %H:%M:%S",
            "%Y/%m/%d %H:%M",
            "%Y/%m/%d",
            "%Y-%m-%dT%H:%M:%S",
        ]
        for fmt in formats:
            try:
                dt = datetime.datetime.strptime(publish_time.strip(), fmt)
                return dt.strftime("%Y-%m-%d %H:%M")
            except ValueError:
                continue
        # 兜底：用正则提取日期时间数字
        match = re.search(r'(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})[日\sT]*(\d{1,2}):(\d{2})', publish_time)
        if match:
            year, month, day, hour, minute = match.groups()
            return f"{year}年{int(month)}月{int(day)}日 {hour.zfill(2)}:{minute}"
        return publish_time

    def extract_news_content(self, page_source, url):
        try:
            # 修复 GNE 库的误匹配问题：body class 中的 comment_feature 包含 comment 子串
            # 导致 normalize_node 误删整个 body 节点（list index out of range）
            page_source = page_source.replace('comment_feature', 'cmt_feature')
            
            result = self.extractor.extract(page_source, noise_node_list=["//div[@class='comment']", "//div[@class='advertisement']"])
            
            publish_time = result.get("publish_time", "")
            if publish_time:
                publish_time = self._format_publish_time(publish_time)
            

            # 确保所有必要字段都存在
            news_data = {
                "title": result.get("title", ""),
                "author": result.get("author", ""),
                "publish_time": publish_time,
                "source": result.get("source", ""),
                "content": result.get("content", ""),
                "url": url
            }
            #进行作者、来源等属性优化处理
            if news_data["author"]:
                value=news_data["author"]
                #如果value包含教育、报、政府、官网等字样
                if value and any(keyword in value for keyword in ["教育", "报", "政府", "官网","新闻","大学"]):
                    news_data["author"] = "source:" + value    
                if value.startswith("点击"):
                    news_data["author"] = ""
                if news_data["url"].startswith("https://edudigital123.com/article"):
                    news_data["author"] = ""
            if news_data["url"].startswith("https://www.ictdedu.cn/news") and news_data["title"]:
                news_data["title"]=news_data["title"].split("—中国教育")[0].strip()
            elif news_data["url"].startswith("https://www.edu.cn") and news_data["title"]:
                news_data["title"]=news_data["title"].split("—中国教育")[0].strip()
            if news_data["source"] and not news_data["author"]:
                news_data["author"] = "source:" + news_data["source"]
                news_data["source"] = ""
            return news_data
        except Exception as e:
            import traceback
            error(f"提取新闻内容失败 {url}: {e}")
            error(traceback.format_exc())
            return None

    def summarize_content(self, content):
        """生成新闻内容摘要，使用doubao-seed-2-0-pro-260215"""
        if not content:
            return ""
        
        # 加载环境变量（把API Key存.env，不要硬编码）
        load_dotenv()
        api_key = os.getenv('ARK_API_KEY')

        # 初始化客户端（兼容OpenAI格式）
        client = OpenAI(
            api_key=api_key,
            base_url="https://ark.cn-beijing.volces.com/api/v3"
        )
        # 移除HTML标签
        soup = BeautifulSoup(content, "html.parser")
        article = soup.get_text()
        
        # 如果内容太短，直接返回
        if len(article) < 200:
            return article
        
        # 使用百度豆包摘要API，带限流重试
        max_retries = 3
        for attempt in range(max_retries):
            try:
                response = client.chat.completions.create(
                    model="doubao-seed-2-0-pro-260215",  # 模型ID，可在方舟控制台查看
                    messages=[
                        {"role": "system", "content": "你是一个专业的文本摘要助手，用简洁、通顺的中文生成文章摘要，保留核心信息和关键结论，控制在150字左右。"},
                        {"role": "user", "content": f"请为下面的文章生成摘要：\n{article}。不要生成多余内容如字数统计等。"}
                    ],
                    temperature=0.2,  # 越低越稳定、越贴近原文
                    max_tokens=200    # 摘要长度上限
                )
                break  # 成功则跳出重试循环
            except Exception as e:
                if attempt < max_retries - 1:
                    wait_time = 5 * (2 ** attempt)  # 5s, 10s, 20s
                    warning(f"摘要API请求受限({e})，{wait_time}秒后重试({attempt+1}/{max_retries})", "summary")
                    time.sleep(wait_time)
                else:
                    error(f"摘要API重试{max_retries}次仍失败: {e}", "summary")
                    return ""
        
        # 输出结果
        summary = response.choices[0].message.content
        if summary:
            print(f"生成摘要：{summary}")
            return summary
        else:
            return ""

    def _close_ictdedu_driver(self):
        """安全关闭ictdedu专用driver，直接杀进程避免__del__报错"""
        if self.ictdedu_driver is None:
            return
        try:
            # 直接杀掉浏览器进程
            service = getattr(self.ictdedu_driver, 'service', None)
            if service:
                proc = getattr(service, 'process', None)
                if proc:
                    proc.kill()
        except Exception:
            pass
        try:
            # 杀掉浏览器进程
            browser_pid = getattr(self.ictdedu_driver, 'browser_pid', None)
            if browser_pid:
                import signal
                os.kill(browser_pid, signal.SIGTERM)
        except Exception:
            pass
        try:
            # 用空函数替换quit，阻止__del__再次调用原始quit导致OSError
            self.ictdedu_driver.quit = lambda: None
        except Exception:
            pass
        self.ictdedu_driver = None

    def close(self):
        # 关闭ictdedu专用driver
        self._close_ictdedu_driver()
        # 关闭主driver
        if self.driver:
            try:
                self.driver.quit()
            except (InvalidSessionIdException, WebDriverException):
                # 会话已经失效，忽略关闭错误
                pass
            except Exception as e:
                warning(f"关闭 WebDriver 时出错: {e}", "selenium")
            finally:
                self.driver = None
    
    def classify_content(self, title, content):
        """使用百度智能云NLP分类API对内容进行分类"""
        if not title and not content:
            return "教育信息化", "其他"
        
        try:
            # 检查API密钥是否设置
            if not hasattr(self, 'api_key') or not self.api_key:
                raise ValueError("API密钥未设置")
            
            # 使用百度智能云NLP分类API
            API_KEY = self.api_key
            SECRET_KEY = self.secret_key
        
            # 获取 access token
            debug("正在获取access_token...", "classification")
            auth_url = f"https://aip.baidubce.com/oauth/2.0/token?grant_type=client_credentials&client_id={API_KEY}&client_secret={SECRET_KEY}"
            response = requests.get(auth_url, timeout=10)
            
            # 强制设置响应编码为UTF-8
            response.encoding = 'utf-8'
            
            if response.status_code != 200:
                raise Exception(f"获取access_token失败，状态码: {response.status_code}, 响应: {response.text}")
                
            # 手动解析JSON，确保编码正确
            import json
            auth_result = json.loads(response.text)
            if "error" in auth_result:
                raise Exception(f"获取access_token失败: {auth_result['error']}")
                
            access_token = auth_result.get("access_token")

            if not access_token:
                raise ValueError("获取access_token失败")
            
            info("获取access_token成功", "classification")

            # 调用百度智能云NLP分类API - 文本分类
            debug("正在调用百度智能云NLP分类API...", "classification")
            url = "https://aip.baidubce.com/rpc/2.0/nlp/v1/topic"
            
            # 设置请求头
            headers = {
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json; charset=utf-8",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            }

            #params = {"access_token": access_token}
            params = {"access_token": access_token,
                      "charset": "UTF-8"}
            
            # 准备请求参数，根据官方文档要求
            payload = {
                "title": title[:50],  # 标题限制500字
                "content": content[:500]  # 内容限制2000字
            }

            
            
            # 发送请求，使用json参数自动处理编码，带限流重试
            max_retries = 3
            for attempt in range(max_retries):
                response = requests.post(url, headers=headers, params=params, json=payload, timeout=15)
                if response.status_code == 200:
                    break
                elif response.status_code == 429 and attempt < max_retries - 1:
                    wait_time = 5 * (2 ** attempt)  # 5s, 10s, 20s
                    warning(f"分类API限流(429)，{wait_time}秒后重试({attempt+1}/{max_retries})", "classification")
                    time.sleep(wait_time)
                else:
                    break
            
            # 根据检测到的编码解码
            try:
                response_text = response.content.decode('utf-8')
            except:
                # 如果解码失败，尝试使用utf-8
                response_text = response.content.decode('utf-8', errors='replace')
            
            if response.status_code != 200:
                raise Exception(f"API调用失败，状态码: {response.status_code}, 响应: {response_text}")
            
            # 手动解析JSON，确保编码正确
            result = json.loads(response_text)
            debug(f"百度智能云NLP分类API返回结果: {result}", "classification")

            
            if "error_code" in result:
                raise Exception(f"百度智能云NLP分类API返回错误: {result['error_msg']} (错误码: {result['error_code']})")
                
            # 解析分类结果
            main_category = "教育信息化"
            subcategories = []
            
            if "item" in result:
                item = result["item"]
                if "lv1_tag_list" in item:
                    # 一级分类
                    for tag in item["lv1_tag_list"]:
                        if "tag" in tag:
                            # 确保字符串编码正确
                            tag_name = tag["tag"]
                            if isinstance(tag_name, bytes):
                                tag_name = tag_name.decode('utf-8')
                            main_category = tag_name
                            break
                
                if "lv2_tag_list" in item:
                    # 二级分类
                    for tag in item["lv2_tag_list"]:
                        if "tag" in tag:
                            # 确保字符串编码正确
                            tag_name = tag["tag"]
                            if isinstance(tag_name, bytes):
                                tag_name = tag_name.decode('utf-8')
                            subcategories.append(tag_name)
                
                if "lv3_tag_list" in item:
                    # 三级分类
                    for tag in item["lv3_tag_list"]:
                        if "tag" in tag:
                            # 确保字符串编码正确
                            tag_name = tag["tag"]
                            if isinstance(tag_name, bytes):
                                tag_name = tag_name.decode('utf-8')
                            subcategories.append(tag_name)
            
            # 处理子分类
            subcategory_str = ", ".join(subcategories) if subcategories else ""
            
            # 确保最终结果是正确编码的字符串
            main_category = str(main_category)
            subcategory_str = str(subcategory_str)
            
            
            info(f"分类结果 - 主分类: {main_category}, 子分类: {subcategory_str}", "classification")
            return main_category, subcategory_str
            
        except Exception as e:
            error(f"百度智能云NLP分类API调用失败: {e}", "classification")
            # 回退到默认分类
            return "其他", "其他"

    def make_full_url(self, base_url, href):
        full_url = ""
        if href.startswith("http"):
            full_url = href
        else:
                            # 确保base_url格式正确
                            if base_url.endswith("/index.html"):
                                base_url = base_url[:-11]
                            elif base_url.endswith("/index.htm"):
                                base_url = base_url[:-10]
                            elif base_url.endswith("/index_1.htm"):
                                base_url = base_url[:-12]
                            elif base_url.endswith("/index_1.html"):
                                base_url = base_url[:-13]
                            elif base_url.endswith("/index.shtml"):
                                base_url = base_url[:-12]
                            elif base_url.endswith("/index_1.shtml"): 
                                    base_url = base_url[:-14]
                            
                            # 确保base_url以/结尾
                            if not base_url.endswith("/"):
                                base_url += "/"
                            
                            # 处理各种相对路径
                            if href.startswith("/"):
                                # 根相对路径
                                full_url = base_url.split("://")[0] + "://" + base_url.split("://")[1].split("/")[0] + href
                            elif href.startswith("../"):
                                # 父目录相对路径
                                full_url = base_url + href
                            elif href.startswith("./"):
                                # 当前目录相对路径
                                full_url = base_url + href[2:]
                            else:
                                # 直接以文件名开头的相对路径
                                full_url = base_url + href

        return full_url