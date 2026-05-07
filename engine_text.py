import asyncio
import os
import random
import subprocess
import time
from playwright.async_api import async_playwright
from playwright_stealth import Stealth

class NektoTextEngine:
    def __init__(self, log_callback, chat_callback=None, status_callback=None, ready_callback=None, ind_status_callback=None, typing_callback=None):
        self.log = log_callback
        self.chat_ui = chat_callback
        self.status_ui = status_callback
        self.ready_ui = ready_callback
        self.ind_status_ui = ind_status_callback
        self.typing_ui = typing_callback
        self.vm_hide_callback = None
        self.vm_about_dismiss_callback = None

        self.playwright = None
        self.context_1 = None
        self.context_2 = None
        self.page_1 = None
        self.page_2 = None
        
        self.relay_task_1 = None
        self.relay_task_2 = None
        self.monitor_task_1 = None
        self.monitor_task_2 = None

        self.echo_filter_1 =[]
        self.echo_filter_2 =[]
        
        self.f1 = None
        self.f2 = None
        self.current_mode = None
        self.current_url = None
        
        self.state_1 = "WAITING"
        self.state_2 = "WAITING"
        self._session_active = False      # Guard: prevents double connect()

        # 1.4: asyncio.Event per window — set when CONNECTED, cleared on reset
        # NOTE: created lazily in first async call to avoid loop-attachment issues
        self._connected_event_1: asyncio.Event | None = None
        self._connected_event_2: asyncio.Event | None = None

        # 2.7: Cache last applied filters per window — skip _set_filters if unchanged
        self._last_filters_1: tuple | None = None
        self._last_filters_2: tuple | None = None

        # 2.9: Background watchdog task
        self.watchdog_task: asyncio.Task | None = None

    @staticmethod
    def _norm_msg(s):
        if s is None:
            return ""
        return " ".join(str(s).split()).strip()

    async def _cancel_relays(self):
        to_wait = []
        for task in[self.relay_task_1, self.relay_task_2, self.monitor_task_1, self.monitor_task_2]:
            if task and not task.done():
                task.cancel()
                to_wait.append(task)
                
        self.relay_task_1 = None
        self.relay_task_2 = None
        self.monitor_task_1 = None
        self.monitor_task_2 = None
        
        if to_wait:
            await asyncio.gather(*to_wait, return_exceptions=True)

    def _get_page(self, target_id):
        """Helper: get page by target_id (avoids 8x repetition of page_1 if ... else page_2)."""
        return self.page_1 if target_id == 1 else self.page_2

    def _get_filter(self, target_id):
        """Helper: get echo filter by target_id."""
        return self.echo_filter_1 if target_id == 1 else self.echo_filter_2

    def _restart_relay(self, target_id):
        """Cancel and recreate relay task for one side. Safe mid-session."""
        if target_id == 1:
            if self.relay_task_1 and not self.relay_task_1.done():
                self.relay_task_1.cancel()
            self.relay_task_1 = asyncio.create_task(
                self.chat_relay(self.page_1, self.page_2, sender_id=1))
        else:
            if self.relay_task_2 and not self.relay_task_2.done():
                self.relay_task_2.cancel()
            self.relay_task_2 = asyncio.create_task(
                self.chat_relay(self.page_2, self.page_1, sender_id=2))

    def _get_connected_event(self, target_id) -> asyncio.Event:
        """Lazily create asyncio.Event inside running loop (1.4)."""
        if target_id == 1:
            if self._connected_event_1 is None:
                self._connected_event_1 = asyncio.Event()
            return self._connected_event_1
        else:
            if self._connected_event_2 is None:
                self._connected_event_2 = asyncio.Event()
            return self._connected_event_2

    def update_ind_status(self, sender_id, status):
        if sender_id == 1:
            if self.state_1 != status:
                self.state_1 = status
                if self.ind_status_ui: self.ind_status_ui(1, status)
                # 1.4: Signal waiters
                ev = self._get_connected_event(1)
                if status == "CONNECTED":
                    ev.set()
                else:
                    ev.clear()
        elif sender_id == 2:
            if self.state_2 != status:
                self.state_2 = status
                if self.ind_status_ui: self.ind_status_ui(2, status)
                ev = self._get_connected_event(2)
                if status == "CONNECTED":
                    ev.set()
                else:
                    ev.clear()

    async def init_browsers(self):
        if self.context_1 is not None and self.page_1 is not None:
            try:
                if self.page_1.is_closed() or self.page_2.is_closed():
                    self.log("[!] Окна были закрыты. Перезапуск...")
                    try:
                        await self.context_1.close()
                        await self.context_2.close()
                    except Exception:
                        pass
                    self.context_1 = None
                    self.context_2 = None
                    self.page_1 = None
                    self.page_2 = None
            except Exception:
                self.context_1 = None
                self.context_2 = None

        if self.context_1 is not None:
            self.log("[!] Браузеры уже запущены.")
            return

        self.log("Инициализация профилей (Chrome + Edge)...")
        try:
            self.playwright = await async_playwright().start()

            os.makedirs("nekto_profile_1", exist_ok=True)
            os.makedirs("nekto_profile_2", exist_ok=True)

            # Только технически необходимые флаги.
            # --disable-blink-features=AutomationControlled убран намеренно:
            # playwright-stealth патчит это через JS без Chrome-баннера "неподдерживаемый флаг".
            browser_args = [
                "--use-fake-ui-for-media-stream",
                "--autoplay-policy=no-user-gesture-required",
                "--disable-features=AsyncDns,PrivateNetworkAccessSendPreflights",
                "--lang=ru-RU,ru",
            ]

            # Все дефолтные аргументы Playwright, которые детектируются как бот
            stealth_ignore = [
                "--enable-automation",
                "--no-sandbox",
                "--disable-setuid-sandbox",
            ]

            try:
                self.context_1 = await self.playwright.chromium.launch_persistent_context(
                    user_data_dir="nekto_profile_1",
                    channel="chrome",
                    headless=False,
                    args=browser_args,
                    ignore_default_args=stealth_ignore,
                    locale="ru-RU",
                    viewport={"width": 1280, "height": 800},
                )
            except Exception:
                self.log("[WARN] Chrome не найден. Запускаю чистый Chromium...", "#FFCC00")
                self.context_1 = await self.playwright.chromium.launch_persistent_context(
                    user_data_dir="nekto_profile_1",
                    headless=False,
                    args=browser_args,
                    ignore_default_args=stealth_ignore,
                    locale="ru-RU",
                    viewport={"width": 1280, "height": 800},
                )

            try:
                self.context_2 = await self.playwright.chromium.launch_persistent_context(
                    user_data_dir="nekto_profile_2",
                    channel="msedge",
                    headless=False,
                    args=browser_args,
                    ignore_default_args=stealth_ignore,
                    locale="ru-RU",
                    viewport={"width": 1280, "height": 800},
                )
            except Exception:
                self.log("[WARN] Edge не найден. Запускаю чистый Chromium...", "#FFCC00")
                self.context_2 = await self.playwright.chromium.launch_persistent_context(
                    user_data_dir="nekto_profile_2",
                    headless=False,
                    args=browser_args,
                    ignore_default_args=stealth_ignore,
                    locale="ru-RU",
                    viewport={"width": 1280, "height": 800},
                )

            await Stealth().apply_stealth_async(self.context_1)
            await Stealth().apply_stealth_async(self.context_2)

            self.page_1 = self.context_1.pages[0] if self.context_1.pages else await self.context_1.new_page()
            self.page_2 = self.context_2.pages[0] if self.context_2.pages else await self.context_2.new_page()

            # Все хуки оборачиваем в проверку главного фрейма.
            # add_init_script запускается ВО ВСЕХ фреймах включая iframe reCAPTCHA.
            # reCAPTCHA проверяет нативность document.createElement и mediaDevices —
            # если видит перезапись, прячет себя через html{display:none}.
            # Проверка window===window.top гарантирует что хуки работают
            # только в главном фрейме некто, но не внутри iframe Google.
            hook_js = """
            if (window === window.top) {
                const origEnumerate = navigator.mediaDevices.enumerateDevices.bind(navigator.mediaDevices);
                navigator.mediaDevices.enumerateDevices = async function() {
                    const devices = await origEnumerate();
                    const micLabel = localStorage.getItem('targetMicLabel') || "";
                    const spkLabel = localStorage.getItem('targetSpkLabel') || "";
                    
                    let filtered = [];
                    let micFound = devices.some(d => d.kind === 'audioinput' && d.label.includes(micLabel));
                    let spkFound = devices.some(d => d.kind === 'audiooutput' && d.label.includes(spkLabel));

                    for (let d of devices) {
                        if (d.kind === 'audioinput' && micLabel && micFound && !d.label.includes(micLabel)) continue;
                        if (d.kind === 'audiooutput' && spkLabel && spkFound && !d.label.includes(spkLabel)) continue;
                        filtered.push(d);
                    }
                    return filtered;
                };

                const origGUM = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
                navigator.mediaDevices.getUserMedia = async function(constraints) {
                    const micLabel = localStorage.getItem('targetMicLabel') || "";
                    if (constraints && constraints.audio && micLabel !== "") {
                        try {
                            const devices = await origEnumerate();
                            const targetMic = devices.find(d => d.kind === 'audioinput' && d.label.includes(micLabel));
                            if (targetMic) {
                                if (typeof constraints.audio === 'boolean') constraints.audio = {};
                                constraints.audio.deviceId = { exact: targetMic.deviceId };
                            }
                        } catch (e) {}
                    }
                    return origGUM(constraints);
                };

                window.overrideSink = async (el) => {
                    const spkLabel = localStorage.getItem('targetSpkLabel') || "";
                    if (!el.setSinkId || spkLabel === "") return;
                    try {
                        const devices = await origEnumerate();
                        const targetSpk = devices.find(d => d.kind === 'audiooutput' && d.label.includes(spkLabel));
                        if (targetSpk && el.sinkId !== targetSpk.deviceId) {
                            await el.setSinkId(targetSpk.deviceId);
                        }
                    } catch (e) {}
                };

                const origCreateElement = document.createElement.bind(document);
                document.createElement = function(tagName, options) {
                    const el = origCreateElement(tagName, options);
                    if (tagName.toLowerCase() === 'audio' || tagName.toLowerCase() === 'video') {
                        setTimeout(() => window.overrideSink(el), 100);
                    }
                    return el;
                };

                const origPlay = HTMLAudioElement.prototype.play;
                HTMLAudioElement.prototype.play = function() {
                    if (this.src && (this.src.includes('connect.mp3') || this.src.includes('.webm') || this.src.includes('.mp3'))) {
                        this.volume = 0;
                        this.muted = true;
                        return Promise.resolve();
                    }
                    return origPlay.apply(this, arguments);
                };

                window.addEventListener('DOMContentLoaded', () => {
                    const style = document.createElement('style');
                    style.innerHTML = "body > span, body > br, body > div:not([class]):not([id]) { position: absolute !important; top: -9999px !important; opacity: 0 !important; pointer-events: none !important; }";
                    document.head.appendChild(style);

                    const observer = new MutationObserver(muts => {
                        muts.forEach(m => m.addedNodes.forEach(n => {
                            if (n.tagName === 'AUDIO' || n.tagName === 'VIDEO') window.overrideSink(n);
                            if (n.querySelectorAll) n.querySelectorAll('audio, video').forEach(el => window.overrideSink(el));
                        }));
                    });
                    observer.observe(document.body, {childList: true, subtree: true});
                    document.querySelectorAll('audio, video').forEach(el => window.overrideSink(el));
                });
            } // end if window === window.top
            """
            await self.page_1.add_init_script(hook_js)
            await self.page_2.add_init_script(hook_js)

            async def block_media(route):
                try:
                    await route.abort()
                except Exception: pass

            for ext in ["**/*.mp3", "**/*.webm", "**/*.wav", "**/*.ogg"]:
                await self.page_1.route(ext, block_media)
                await self.page_2.route(ext, block_media)

            await self.page_1.goto("https://nekto.me/", wait_until="domcontentloaded", timeout=60000)
            await self.page_2.goto("https://nekto.me/", wait_until="domcontentloaded", timeout=60000)

            self.log("[+] ПРОФИЛИ ОТКРЫТЫ. Пройди капчи если есть.", "#00FF00")
            self.log("[!] ВНИМАНИЕ: Настрой VoiceMeeter перед звонком.", "#FFCC00")
            self.log(" Готово! Жми START AUDIO SEARCH.", "#FFCC00")
            if self.ready_ui: self.ready_ui()

            # 2.9: Start browser watchdog
            if self.watchdog_task is None or self.watchdog_task.done():
                self.watchdog_task = asyncio.create_task(self._browser_watchdog())

        except Exception as e:
            self.log(f"[ERROR] Ошибка инициализации: {e}", "#FF0000")

    async def _browser_watchdog(self):
        """2.9: Periodically check that pages are alive. Alert if they crash."""
        await asyncio.sleep(15)  # Grace period after init
        while True:
            try:
                if self.page_1 and self.page_1.is_closed():
                    self.log("[!!] ОКНО 1 закрыто неожиданно! Перезапустите профили (OPEN TWO BROWSER).", "#FF0000")
                    if self._session_active:
                        self._session_active = False
                        if self.status_ui: self.status_ui("NO CALL", "#FF0000")
                if self.page_2 and self.page_2.is_closed():
                    self.log("[!!] ОКНО 2 закрыто неожиданно! Перезапустите профили (OPEN TWO BROWSER).", "#FF0000")
                    if self._session_active:
                        self._session_active = False
                        if self.status_ui: self.status_ui("NO CALL", "#FF0000")
            except Exception:
                pass
            await asyncio.sleep(10)



    def launch_voicemeeter(self):
        try:
            output = subprocess.check_output('tasklist', shell=True).decode('cp866', errors='ignore').lower()
            if 'voicemeeter' in output:
                self.log("[SYS] VoiceMeeter уже работает. Скрываю нативное окно…", "#FFCC00")
                if self.vm_about_dismiss_callback:
                    try: self.vm_about_dismiss_callback()
                    except Exception: pass
                    time.sleep(0.2)
                if self.vm_hide_callback:
                    for _ in range(8):
                        try: self.vm_hide_callback()
                        except Exception: pass
                        time.sleep(0.09)
                return True
        except Exception: pass
            
        paths =[
            r"C:\Program Files (x86)\VB\Voicemeeter\voicemeeter8x64.exe",
            r"C:\Program Files (x86)\VB\Voicemeeter\voicemeeter8.exe",
            r"D:\Program Files (x86)\VB\Voicemeeter\voicemeeter8x64.exe"
        ]
        
        for path in paths:
            if os.path.exists(path):
                self.log("[SYS] Запускаю VoiceMeeter в скрытом режиме...")
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = subprocess.SW_HIDE
                subprocess.Popen([path], startupinfo=startupinfo, creationflags=subprocess.CREATE_NO_WINDOW)
                if self.vm_about_dismiss_callback:
                    time.sleep(1.5)
                    try: self.vm_about_dismiss_callback()
                    except Exception: pass
                    time.sleep(0.45)
                    try: self.vm_about_dismiss_callback()
                    except Exception: pass
                return True
                
        self.log("[WARN] VoiceMeeter Potato не найден на компьютере!", "#FFCC00")
        return False

    async def status_monitor_task(self, page, sender_id, mode):
        _last_login_warn: float = 0.0
        while True:
            if page.is_closed():
                break
            try:
                # 2.10: Detect ban/unexpected redirect
                try:
                    url = page.url
                    if url and "nekto.me" not in url and "about:blank" not in url:
                        self.log(f"[!] ОКНО {sender_id}: Неожиданный редирект! → {url}", "#FF4444")
                except Exception:
                    pass

                # 2.6: Detect login wall or captcha blocking the session
                try:
                    import time as _time
                    now_t = _time.time()
                    if now_t - _last_login_warn > 30:
                        has_wall = await page.evaluate("""
                            () => {
                                let cap = document.querySelector('.g-recaptcha,[data-sitekey]');
                                let wall = document.querySelector('.recaptcha-checkbox');
                                return !!(cap || wall);
                            }
                        """)
                        if has_wall:
                            _last_login_warn = now_t
                            self.log(f"[!] ОКНО {sender_id}: Обнаружена КАПЧА — пройди вручную!", "#FF4444")
                except Exception:
                    pass

                if mode == "MODE_VC":
                    js = """() => {
                        let status = "WAITING";
                        if (document.querySelector('p.callScreen__time')?.offsetParent) {
                            status = "CONNECTED";
                        } else if (document.querySelector('p.callScreen__finishText')?.offsetParent) {
                            status = "DISCONNECTED";
                        } else {
                            let cancel = document.querySelector('button.callScreen__cancelCallBtn') || document.querySelector('button.btn.danger2');
                            let searchLoader = document.querySelector('div.search_loader_inner');
                            let searchText = document.querySelector('div.search_text');
                            let stopScan = document.querySelector('button.stop-scan-button');
                            
                            if ((cancel && cancel.offsetParent) || 
                                (searchLoader && searchLoader.offsetParent) || 
                                (searchText && searchText.offsetParent) || 
                                (stopScan && stopScan.offsetParent)) {
                                status = "SEARCHING...";
                            }
                        }
                        return { status: status, typing: false };
                    }"""
                else:
                    js = """() => {
                        let status = "WAITING";
                        if (document.querySelector('.talk_over_text')?.offsetParent) status = "DISCONNECTED";
                        else if (document.querySelector('.swal2-popup')?.offsetParent) status = "DISCONNECTED";
                        else {
                            let editor = document.querySelector('.emojionearea-editor') || document.querySelector('textarea');
                            let closeBtn = document.querySelector('.close_dialog_btn');
                            if ((editor && editor.offsetParent) || (closeBtn && closeBtn.offsetParent)) {
                                status = "CONNECTED";
                            } else {
                                let stopBtn = document.querySelector('.search_btn.stop');
                                if (!stopBtn) {
                                    let btns = document.querySelectorAll('button');
                                    for (let b of btns) if (b.innerText.includes("Остановить поиск")) { stopBtn = b; break; }
                                }
                                if (stopBtn && stopBtn.offsetParent) status = "SEARCHING...";
                            }
                        }
                        
                        let typing = false;
                        let typeEl = document.querySelector('.window_chat_dialog_write.nst') || document.querySelector('.typing-indicator');
                        if (typeEl && typeEl.offsetParent && typeEl.innerText.includes('печатает')) typing = true;
                        
                        return { status, typing };
                    }"""
                
                res = await page.evaluate(js)
                if res:
                    self.update_ind_status(sender_id, res["status"])
                    if res["typing"] and self.typing_ui:
                        self.typing_ui(sender_id)
            except Exception:
                pass
            await asyncio.sleep(0.4)

    async def _human_click(self, page, locator):
        try:
            # Обязательно скроллим к элементу, иначе mouse.click промажет
            await locator.scroll_into_view_if_needed(timeout=1000)
            await asyncio.sleep(0.1)
            
            box = await locator.bounding_box()
            if box:
                x = box['x'] + box['width'] / 2
                y = box['y'] + box['height'] / 2
                await page.mouse.move(x, y, steps=5)
                await asyncio.sleep(0.1)
                await page.mouse.click(x, y)
                # Даем время на обработку клика сайтом
                await asyncio.sleep(0.2)
            else:
                await locator.click(force=True)
        except Exception:
            try:
                # Жесткий фолбэк, если мышь перехвачена или элемент скрыт
                await locator.click(force=True)
            except Exception:
                try:
                    # Ультимативный фолбэк через прямой доступ к DOM (JS)
                    await locator.evaluate("el => el.click()")
                except Exception:
                    pass

    async def _click_start(self, page):
        await asyncio.sleep(0.5)
        selectors =[
            "button#searchCompanyBtn",                   
            "button.scan-button",                        
            "button.callScreen__findBtn",                
            "button:has-text('Начать разговор')",        
            "button:has-text('Начать поиск собеседника')", 
            "button.talk_over_button"
        ]
        # 1. Пытаемся найти локаторами Playwright
        for sel in selectors:
            try:
                btn = page.locator(sel).first
                if await btn.count() > 0 and await btn.is_visible(timeout=500):
                    await self._human_click(page, btn)
                    return True
            except Exception: pass
            
        # 2. Ультимативный доступ к DOM (JS Execution)
        try:
            clicked = await page.evaluate("""() => {
                let btns = [
                    document.querySelector('button#searchCompanyBtn'),
                    document.querySelector('button.scan-button'),
                    document.querySelector('button.callScreen__findBtn'),
                    document.querySelector('button.talk_over_button')
                ];
                for (let b of btns) {
                    if (b && b.offsetParent !== null) {
                        b.click();
                        return true;
                    }
                }
                let allBtns = document.querySelectorAll('button');
                for (let b of allBtns) {
                    if (b.innerText.includes('Начать разговор') || b.innerText.includes('Начать поиск')) {
                        if (b.offsetParent !== null) {
                            b.click();
                            return true;
                        }
                    }
                }
                return false;
            }""")
            if clicked:
                return True
        except Exception: pass

        return False

    def _window_seeks_female_partner(self, window_idx):
        if not self.f1 or not self.f2:
            return False
        g = self.f1.get("gender") if window_idx == 1 else self.f2.get("gender")
        return g == "F"

    async def _click_start_retry(self, page, retries=3):
        for _ in range(retries):
            if await self._click_start(page):
                return True
            await asyncio.sleep(0.35)
        return False

    async def _wait_for_partner(self, sender_id, timeout=150):
        """1.4: Event-based wait — zero CPU spin, wakes instantly on CONNECTED."""
        ev = self._get_connected_event(sender_id)
        ev.clear()  # Reset in case it was set from a previous session
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            self.log(f"[WARN] Окно {sender_id}: таймаут ожидания партнёра ({timeout}с)", "#FFCC00")
            return False

    async def _set_filters(self, page, mode, self_f, target_f):
        is_audio = mode in ["MODE_VC"]

        try:
            if is_audio:
                self_g = self_f.get("gender", "M")
                target_g = target_f.get("gender", "M")
                self_age = self_f.get("age", "<17")
                target_age = target_f.get("age", "<17")

                g_self_txt = {"M": "Мужской", "F": "Женский", "NE": "Некто"}.get(self_g, "Мужской")
                g_targ_txt = {"M": "Мужской", "F": "Женский", "NE": "Не важно"}.get(target_g, "Не важно")
                age_self_txt = {"<17": "до 17 лет", "18-24": "от 18 до 24 лет", "25-32": "от 25 до 32 лет", ">33": "старше 33 лет"}.get(self_age, "до 17 лет")
                age_targ_txt = {"<17": "до 17 лет", "18-24": "от 18 до 24 лет", "25-32": "от 25 до 32 лет", ">33": "старше 33 лет"}.get(target_age, "до 17 лет")
                
                self_gender_btn = page.locator(f"div:has(> label:has-text('Ваш пол:')) button:has-text('{g_self_txt}')").first
                if await self_gender_btn.count() > 0 and not await self_gender_btn.evaluate("el => el.classList.contains('checked')"):
                    await self._human_click(page, self_gender_btn)

                self_age_btn = page.locator(f"div:has(> label:has-text('Ваш возраст:')) button:has-text('{age_self_txt}')").first
                if await self_age_btn.count() > 0 and not await self_age_btn.evaluate("el => el.classList.contains('checked')"):
                    await self._human_click(page, self_age_btn)

                targ_gender_btn = page.locator(f"div:has(> label:has-text('Пол собеседника:')) button:has-text('{g_targ_txt}')").first
                if await targ_gender_btn.count() > 0 and not await targ_gender_btn.evaluate("el => el.classList.contains('checked')"):
                    await self._human_click(page, targ_gender_btn)

                targ_age_container = page.locator("div:has(> label:has-text('Возраст собеседника:'))")
                all_targ_ages =["до 17 лет", "от 18 до 24 лет", "от 25 до 32 лет", "старше 33 лет"]
                for age_str in all_targ_ages:
                    btn = targ_age_container.locator(f"button:has-text('{age_str}')").first
                    if await btn.count() > 0:
                        is_checked = await btn.evaluate("el => el.classList.contains('checked')")
                        if (age_str == age_targ_txt) and not is_checked:
                            await self._human_click(page, btn)
                        elif (age_str != age_targ_txt) and is_checked:
                            await self._human_click(page, btn)
            else:
                async def exact_click(text, index, must_be_checked):
                    try:
                        btn = page.locator(f"button:text-is('{text}')").nth(index)
                        if await btn.count() > 0:
                            is_checked = await btn.evaluate("el => el.classList.contains('active') || el.classList.contains('checked')")
                            if must_be_checked and not is_checked:
                                await self._human_click(page, btn)
                            elif not must_be_checked and is_checked:
                                await self._human_click(page, btn)
                    except:
                        pass

                topic = self_f.get("topic", "talk")
                topic_txt = {"talk": "Общение", "flirt": "Флирт 18+", "role": "Ролка"}.get(topic, "Общение")
                await exact_click(topic_txt, 0, True)
                await asyncio.sleep(0.3)

                self_g = self_f.get("gender", "M")
                target_g = target_f.get("gender", "M")
                g_self_txt = {"M": "М", "F": "Ж", "NE": "Некто"}.get(self_g, "М")
                g_targ_txt = {"M": "М", "F": "Ж", "NE": "Не важно"}.get(target_g, "Не важно")
                await exact_click(g_self_txt, 0, True)
                targ_idx = 1 if g_targ_txt in ["М", "Ж"] else 0
                await exact_click(g_targ_txt, targ_idx, True)

                if topic == "role":
                    r_self = self_f.get("role", "search")
                    role_self_txt = "Ищу сюжет" if r_self == "search" else "Предлагаю сюжет"
                    await exact_click(role_self_txt, 0, True)
                else:
                    self_age, target_age = self_f.get("age"), target_f.get("age")
                    if topic == "flirt":
                        age_self_txt = {"18-25": "от 18 до 25 лет", "26-35": "от 26 до 35 лет", ">36": "старше 36 лет"}.get(self_age, "от 18 до 25 лет")
                        age_targ_txt = {"18-25": "от 18 до 25 лет", "26-35": "от 26 до 35 лет", ">36": "старше 36 лет"}.get(target_age, "от 18 до 25 лет")
                        ages_list =["от 18 до 25 лет", "от 26 до 35 лет", "старше 36 лет"]
                    else:
                        age_self_txt = {"<17": "до 17 лет", "18-21": "от 18 до 21 года", "22-25": "от 22 до 25 лет", "26-35": "от 26 до 35 лет", ">36": "старше 36 лет"}.get(self_age, "от 18 до 21 года")
                        age_targ_txt = {"<17": "до 17 лет", "18-21": "от 18 до 21 года", "22-25": "от 22 до 25 лет", "26-35": "от 26 до 35 лет", ">36": "старше 36 лет"}.get(target_age, "от 18 до 21 года")
                        ages_list =["до 17 лет", "от 18 до 21 года", "от 22 до 25 лет", "от 26 до 35 лет", "старше 36 лет"]

                    await exact_click(age_self_txt, 0, True)
                    for age_str in ages_list:
                        await exact_click(age_str, 1, must_be_checked=(age_str == age_targ_txt))

        except Exception as e:
            self.log(f"[WARN] Ошибка установки фильтров: {e}", "#FFCC00")

    async def _set_filters_cached(self, page_num, mode, self_f, target_f):
        """2.7: Only call _set_filters if filters actually changed since last apply."""
        cache_key = (mode, repr(self_f), repr(target_f))
        if page_num == 1:
            if self._last_filters_1 == cache_key:
                return
            await self._set_filters(self.page_1, mode, self_f, target_f)
            self._last_filters_1 = cache_key
        else:
            if self._last_filters_2 == cache_key:
                return
            await self._set_filters(self.page_2, mode, self_f, target_f)
            self._last_filters_2 = cache_key

    async def _start_search(self):
        """Start search on both pages using gender-priority strategy.
        Automatically restarts relay tasks when MODE_CHAT."""
        w1_female_first = self._window_seeks_female_partner(1)
        w2_female_first = self._window_seeks_female_partner(2)

        if w1_female_first and not w2_female_first:
            self.log("⏳ Окно 1 ищет ЖЕНЩИНУ. Запускаем первым и ждем...", "#FFCC00")
            await self._click_start_retry(self.page_1)
            await self._wait_for_partner(1)
            self.log("⚡ Цель 1 поймана! Запускаем Окно 2...", "#00FF00")
            await asyncio.sleep(0.4)
            await self._click_start_retry(self.page_2)
            asyncio.create_task(self._wait_for_partner(2))

        elif w2_female_first and not w1_female_first:
            self.log("⏳ Окно 2 ищет ЖЕНЩИНУ. Запускаем первым и ждем...", "#FFCC00")
            await self._click_start_retry(self.page_2)
            await self._wait_for_partner(2)
            self.log("⚡ Цель 2 поймана! Запускаем Окно 1...", "#00FF00")
            await asyncio.sleep(0.4)
            await self._click_start_retry(self.page_1)
            asyncio.create_task(self._wait_for_partner(1))

        else:
            self.log("⚡ Синхронный запуск обоих окон...", "#FFCC00")
            await self._click_start_retry(self.page_1)
            await asyncio.sleep(0.2)
            await self._click_start_retry(self.page_2)
            asyncio.create_task(self._wait_for_partner(1))
            asyncio.create_task(self._wait_for_partner(2))

        if self.current_mode == "MODE_CHAT":
            self.log("Запуск перехватчиков сообщений...", "#00FF00")
            self._restart_relay(1)
            self._restart_relay(2)

    async def connect(self, mode, f1, f2, mic1="", spk1="", mic2="", spk2=""):
        if not self.context_1 or not self.page_1 or not self.page_2 or self.page_1.is_closed() or self.page_2.is_closed():
            self.log("[-] ОШИБКА: Сначала открой браузеры (OPEN TWO BROWSER)!")
            return

        # 2.2: Guard against double-connect (e.g. clicking START twice)
        if self._session_active:
            self.log("[!] Сессия уже запущена — сначала нажми END.", "#FFCC00")
            return

        self._session_active = True
        self.f1 = f1
        self.f2 = f2
        self.current_mode = mode

        self.log("Сброс сессий и кросс-роутинг...")
        if self.status_ui: self.status_ui("CONNECTING...", "#FFCC00")

        self.update_ind_status(1, "WAITING")
        self.update_ind_status(2, "WAITING")

        await self._cancel_relays()
        self.echo_filter_1.clear()
        self.echo_filter_2.clear()

        try:
            if mode == "MODE_VC":
                self.launch_voicemeeter()
                url = "https://nekto.me/audiochat#/"
            else:
                url = "https://nekto.me/chat#/"

            self.current_url = url

            await self.page_1.goto(url, wait_until="domcontentloaded")
            await self.page_2.goto(url, wait_until="domcontentloaded")
            # 1.2: wait_for_load_state instead of blind sleep(2)
            try:
                await self.page_1.wait_for_load_state("networkidle", timeout=5000)
                await self.page_2.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass  # Timeout OK — page may have live sockets

            # 2.3: Monitors created AFTER page load, not before
            self.monitor_task_1 = asyncio.create_task(self.status_monitor_task(self.page_1, 1, mode))
            self.monitor_task_2 = asyncio.create_task(self.status_monitor_task(self.page_2, 2, mode))

            self.log("Настройка Окна 1 (Приманка для Юзера 1)...")
            await self._set_filters_cached(1, mode, self.f2, self.f1)
            self.log("Настройка Окна 2 (Приманка для Юзера 2)...")
            await self._set_filters_cached(2, mode, self.f1, self.f2)

            self.log("[+] ПОИСК И РОУТИНГ АКТИВНЫ.")
            # 1.1: _start_search() replaces 30 duplicated lines
            await self._start_search()

        except Exception as e:
            self.log(f"[ERROR] Ошибка соединения: {e}")
            if self.status_ui: self.status_ui("NO CALL", "#FF0000")
            self._session_active = False

    async def _send_msg_to_page(self, page, text):
        try:
            editor = page.locator('div.emojionearea-editor').first
            if await editor.is_visible(timeout=1000):
                await editor.click()
                await editor.evaluate("el => { el.innerHTML = ''; }")
                try:
                    await editor.press_sequentially(text, delay=0)
                except Exception:
                    await page.keyboard.type(text, delay=0)
                await asyncio.sleep(0.08)
                await page.keyboard.press("Enter")
                await asyncio.sleep(0.12)
            else:
                fallback = page.get_by_placeholder("Введите сообщение...").first
                if await fallback.is_visible(timeout=1000):
                    await fallback.fill(text)
                    await fallback.press("Enter")
                    await asyncio.sleep(0.12)
        except Exception:
            pass

    async def _delayed_send(self, page_to, msg, delay):
        await asyncio.sleep(delay)
        if not page_to.is_closed():
            await self._send_msg_to_page(page_to, msg)

    async def chat_relay(self, page_from, page_to, sender_id):
        # 2.11: Also capture stickers/images that have no text
        js_extractor = r"""(startIndex) => {
            let nodes = document.querySelectorAll('.window_chat_dialog_text, .dialog-message');
            let out = [];
            for (let i = startIndex; i < nodes.length; i++) {
                let text = (nodes[i].innerText || '').replace(/\s+/g, ' ').trim();
                if (!text) {
                    let img = nodes[i].querySelector('img[src], .sticker, [class*="sticker"], [class*="emoji-big"]');
                    if (img) text = '[\u{1F5BC}\uFE0F СТИКЕР]';
                }
                out.push(text);
            }
            return { messages: out, total: nodes.length };
        }"""

        try:
            res = await page_from.evaluate(js_extractor, 0)
            last_msg_count = res.get("total", 0)
        except Exception:
            last_msg_count = 0

        while True:
            if page_from.is_closed() or page_to.is_closed():
                break
            try:
                res = await page_from.evaluate(js_extractor, last_msg_count)
                new_msgs = res.get("messages", [])
                current_len = res.get("total", last_msg_count)
                
                if current_len < last_msg_count:
                    last_msg_count = current_len
                    continue

                if new_msgs:
                    last_msg_count = current_len
                    
                    my_filter = self.echo_filter_1 if sender_id == 1 else self.echo_filter_2
                    target_filter = self.echo_filter_2 if sender_id == 1 else self.echo_filter_1

                    for msg in new_msgs:
                        if not msg:
                            continue

                        # 2.4: Normalize BEFORE echo check to avoid false misses
                        norm_msg = self._norm_msg(msg)
                        now = time.time()
                        my_filter[:] = [(t, ts) for t, ts in my_filter if now - ts < 12.0]

                        is_echo = False
                        for i, (t, ts) in enumerate(my_filter):
                            if t == norm_msg:
                                my_filter.pop(i)
                                is_echo = True
                                break

                        if is_echo:
                            continue

                        if self.chat_ui:
                            self.chat_ui(sender_id, msg)

                        # 2.4: Store normalized form in target filter
                        target_filter.append((norm_msg, time.time()))

                        # Stickers — log but don't forward (no text to relay)
                        if msg.startswith('[\U0001f5bc'):
                            self.log(f"[Окно {sender_id}] Стикер получен (не пересылается)", "#888888")
                            continue

                        # 2.5: Minimum 1.5s + jitter — realistic human read/retype time
                        delay = max(1.5, min(len(msg) * 0.06, 4.0)) + random.uniform(0.3, 1.0)
                        asyncio.create_task(self._delayed_send(page_to, msg, delay))

            except Exception:
                pass
            await asyncio.sleep(0.2)

    async def next_target(self):
        if not self.page_1 or not self.page_2 or self.page_1.is_closed() or self.page_2.is_closed():
            self.log("[-] ОШИБКА: Окна закрыты, перезапустите профили!")
            return

        self.log("[>>] Перезапуск сессии...", "#00FF00")
        if self.status_ui: self.status_ui("CONNECTING...", "#FFCC00")

        # 2.3: Cancel BEFORE touching pages so monitors don't fire during goto()
        await self._cancel_relays()
        self.echo_filter_1.clear()
        self.echo_filter_2.clear()

        try:
            if self.current_url:
                # 2.8: Properly close current call before navigating away
                await self._stop_page_call(self.page_1)
                await self._stop_page_call(self.page_2)
                await self.page_1.goto(self.current_url, wait_until="domcontentloaded")
                await self.page_2.goto(self.current_url, wait_until="domcontentloaded")
                # 1.2: networkidle instead of sleep(2)
                try:
                    await self.page_1.wait_for_load_state("networkidle", timeout=5000)
                    await self.page_2.wait_for_load_state("networkidle", timeout=5000)
                except Exception:
                    pass
        except Exception as e:
            self.log(f"[WARN] Ошибка навигации при пропуске: {e}", "#FFCC00")

        # 2.3: Monitors created AFTER goto, not before
        self.monitor_task_1 = asyncio.create_task(self.status_monitor_task(self.page_1, 1, self.current_mode))
        self.monitor_task_2 = asyncio.create_task(self.status_monitor_task(self.page_2, 2, self.current_mode))

        try:
            if self.current_mode:
                await self._set_filters_cached(1, self.current_mode, self.f2, self.f1)
                await self._set_filters_cached(2, self.current_mode, self.f1, self.f2)
        except Exception as e:
            self.log(f"[WARN] Ошибка фильтров: {e}", "#FFCC00")

        # 1.1: _start_search() replaces duplicated gender-strategy block
        await self._start_search()

    async def _stop_page_call(self, page):
        try:
            if self.current_mode == "MODE_VC":
                btn_end = page.locator("button.callScreen__cancelCallBtn, button.btn.danger2, button.stop-scan-button").first
                if await btn_end.is_visible(timeout=500):
                    await self._human_click(page, btn_end)
            else:
                btn_stop = page.locator("button:has-text('Остановить поиск')").first
                if await btn_stop.is_visible(timeout=400):
                    await self._human_click(page, btn_stop)
                
                btn_end = page.locator(".close_dialog_btn, button:has-text('Завершить')").first
                if await btn_end.is_visible(timeout=800):
                    await self._human_click(page, btn_end)

            # Универсальная проверка для обоих режимов: всплывающее окно подтверждения
            confirm_btn = page.locator(".swal2-container.swal2-shown button.swal2-confirm").first
            if await confirm_btn.is_visible(timeout=2500):
                await asyncio.sleep(1.0) 
                try:
                    box = await confirm_btn.bounding_box()
                    if box:
                        x = box['x'] + box['width'] / 2
                        y = box['y'] + box['height'] / 2
                        await page.mouse.click(x, y)
                except Exception:
                    pass
        except Exception:
            pass

    async def end_call(self):
        self.log("[!!] Сброс вызова (END)...", "#FF0000")
        self._session_active = False  # Release session guard
        await self._cancel_relays()
        self.update_ind_status(1, "DISCONNECTED")
        self.update_ind_status(2, "DISCONNECTED")
        if self.status_ui: self.status_ui("NO CALL", "#FF0000")
            
        for p in [self.page_1, self.page_2]:
            if p:
                await self._stop_page_call(p)

    async def stop_target_single(self, target_id):
        self.log(f"[!!] Сброс вызова (Юзер {target_id})...", "#FF0000")
        page = self.page_1 if target_id == 1 else self.page_2
        if not page or page.is_closed(): return
        
        self.update_ind_status(target_id, "DISCONNECTED")
        await self._stop_page_call(page)

    async def next_target_single(self, target_id):
        self.log(f"[>>] Скип и поиск нового (Юзер {target_id})...", "#00FF00")
        page = self._get_page(target_id)
        if not page or page.is_closed(): return

        await self.stop_target_single(target_id)
        await asyncio.sleep(0.8)

        self._get_filter(target_id).clear()

        await self._click_start_retry(page)
        asyncio.create_task(self._wait_for_partner(target_id))

        # 2.1: Relay task for this side may have died — always restart it
        if self.current_mode == "MODE_CHAT":
            self._restart_relay(target_id)

    async def send_direct(self, target_id, text):
        # 2.12: Don't send to disconnected/searching windows — message would be lost
        state = self.state_1 if target_id == 1 else self.state_2
        if state != "CONNECTED":
            self.log(f"[WARN] Юзер {target_id} не подключён (state={state}). Сообщение отброшено.", "#FFCC00")
            return

        page = self._get_page(target_id)
        filt = self._get_filter(target_id)
        filt.append((self._norm_msg(text), time.time()))
        try:
            await self._send_msg_to_page(page, text)
            self.log(f"[ADMIN -> Юзер {target_id}]: {text}", "#ff3333")
            if self.chat_ui:
                self.chat_ui(f"ADMIN_TO_{target_id}", text)
        except Exception as e:
            self.log(f"[ERROR] Не удалось отправить Юзеру {target_id}: {e}", "#FF0000")