import requests
import random
import nodriver as uc
from nodriver.core import util as nodriver_util
import globals
import asyncio
import ctypes
import os
import platform
import psutil
import logging
from DefaultConstants import Settings as Settings

baseSettings = Settings()

logger = logging.getLogger(__name__)
logger.setLevel(baseSettings.SASSBOT_LOG_LEVEL)

def KillUnconncetedBrowsers():
    PROCNAMES = ["google-chrome",
                "chromium",
                "chromium-browser",
                "chrome",
                "google-chrome-stable"]
    numBrowserProcesses = 0
    for proc in psutil.process_iter():
        # check whether the process name matches
        if proc.name() in PROCNAMES:
            numBrowserProcesses = numBrowserProcesses + 1
            try:
                proc.terminate()
            except Exception as e:
                proc.kill()
                logger.warning(e)
    if numBrowserProcesses > 0:
        logger.debug(f"Tried to kill {numBrowserProcesses} browser processes.")

def getUserAgent():
        userAgent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 Edg/127.0.2651.105"
        try:
            page = requests.get('https://jnrbsn.github.io/user-agents/user-agents.json')
            userAgentsJson = page.json()
            userAgent = random.choice(userAgentsJson)
            page.close()
        except Exception:
            logger.warning("Trouble getting user agent from jnrbsn's github. Using default")
        return userAgent

def LogProcessMemory(stage, browser=None, checkName=None):
    try:
        process = psutil.Process()
        children = process.children(recursive=True)
        childRss = 0
        browserRss = 0
        for child in children:
            try:
                rss = child.memory_info().rss
                childRss += rss
                if browser and child.pid == getattr(browser, "_process_pid", None):
                    browserRss = rss
            except psutil.Error:
                continue
        ownRss = process.memory_info().rss
        logger.debug(
            "process memory platform=%s stage=%s python_rss_mib=%.1f child_count=%d "
            "child_rss_mib=%.1f browser_pid=%s browser_rss_mib=%.1f",
            checkName or "unknown",
            stage,
            ownRss / (1024 * 1024),
            len(children),
            childRss / (1024 * 1024),
            getattr(browser, "_process_pid", None),
            browserRss / (1024 * 1024),
        )
    except psutil.Error:
        logger.debug("could not collect process memory platform=%s stage=%s", checkName or "unknown", stage, exc_info=True)

async def GetBrowser(proxy="", checkName=None):
    while globals.browserOpen:
        await asyncio.sleep(2 * baseSettings.NODRIVER_WAIT_MULTIPLIER)
    registered_before = {id(browser) for browser in nodriver_util.get_registered_instances()}
    try:
        globals.browserOpen = True
        await asyncio.sleep(1 * baseSettings.NODRIVER_WAIT_MULTIPLIER)
        toSandbox = not IsRoot()
        toHeadless = False if platform.system() == "Linux" else True
        dataDir = "/ndTemp" if platform.system() == "Linux" else None
        if proxy:
            browser = await uc.start(sandbox=toSandbox,
                                headless=toHeadless,
                                browser_args=[f'--proxy-server={proxy}','--mute-audio','--disable-3d-apis','--disable-dev-shm-usage','--disable-gpu'],
                                retries = baseSettings.NODRIVER_BROWSER_CONNECT_RETRIES,
                                user_data_dir=dataDir
                                )
        else:
            browser = await uc.start(sandbox=toSandbox,
                                headless=toHeadless,
                                browser_args=['--mute-audio','--disable-3d-apis','--disable-dev-shm-usage','--disable-gpu'],
                                retries = baseSettings.NODRIVER_BROWSER_CONNECT_RETRIES,
                                user_data_dir=dataDir
                                )
        LogProcessMemory("browser_started", browser, checkName)
        return browser
    except Exception as e:
        logger.warning(f"error creating browser in GetBrowser: {e}")
        registered_instances = nodriver_util.get_registered_instances()
        for browser in tuple(registered_instances):
            if id(browser) not in registered_before:
                registered_instances.discard(browser)
        await asyncio.sleep(1 *  baseSettings.NODRIVER_WAIT_MULTIPLIER)
        KillUnconncetedBrowsers()
        await asyncio.sleep(1 *  baseSettings.NODRIVER_WAIT_MULTIPLIER)
        globals.browserOpen = False

# Taken from https://github.com/ultrafunkamsterdam/nodriver/blob/1bb6003c7f0db4d3ec05fdf3fc8c8e0804260103/nodriver/core/config.py#L240
def IsRoot():
    """
    helper function to determine if user trying to launch chrome
    under linux as root, which needs some alternative handling
    :return:
    :rtype:
    """

    try:
        return os.getuid() == 0
    except AttributeError:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0

async def _CloseNDBrowserConnection(connection, checkName=None):
    if connection is None:
        return
    listener = getattr(connection, "listener", None)
    if listener is not None and listener.running:
        listener.cancel()
    try:
        await asyncio.wait_for(
            connection.aclose(),
            timeout=1 * baseSettings.NODRIVER_WAIT_MULTIPLIER,
        )
    except Exception:
        logger.warning(
            "could not close %s browser websocket",
            checkName or "unknown",
            exc_info=True,
        )
    if listener is not None and listener.task is not None:
        try:
            await asyncio.wait_for(
                asyncio.gather(listener.task, return_exceptions=True),
                timeout=1 * baseSettings.NODRIVER_WAIT_MULTIPLIER,
            )
        except Exception:
            logger.warning(
                "could not finish %s browser websocket listener",
                checkName or "unknown",
                exc_info=True,
            )
    if getattr(connection, "closed", False):
        connection.websocket = None
        connection.listener = None


async def CloseNDBrowser(browser, page=None, checkName=None):
    browser_connections = []
    if browser is not None:
        browser_connections.extend(getattr(browser, "targets", []))
        browser_connections.append(getattr(browser, "connection", None))
    if page is not None:
        browser_connections.append(page)
    unique_connections = []
    seen_connections = set()
    for connection in browser_connections:
        if connection is not None and id(connection) not in seen_connections:
            unique_connections.append(connection)
            seen_connections.add(id(connection))

    try:
        if page is not None:
            try:
                await page.close()
            except Exception:
                logger.debug("could not close browser page", exc_info=True)
        if browser is not None:
            LogProcessMemory("browser_closing", browser, checkName)
            for connection in unique_connections:
                await _CloseNDBrowserConnection(connection, checkName)
            try:
                browser.stop()
            except Exception:
                logger.warning("could not stop browser", exc_info=True)
            if hasattr(browser, "targets"):
                browser.targets.clear()
            await asyncio.sleep(1 * baseSettings.NODRIVER_WAIT_MULTIPLIER)
        if browser is not None and platform.system() == "Linux":
            try:
                KillUnconncetedBrowsers()
            except Exception:
                logger.warning("could not clean up remaining browser processes", exc_info=True)
    finally:
        if browser is not None:
            try:
                nodriver_util.get_registered_instances().discard(browser)
            except Exception:
                logger.warning("could not unregister stopped browser", exc_info=True)
        globals.browserOpen = False
        LogProcessMemory("browser_closed", checkName=checkName)
