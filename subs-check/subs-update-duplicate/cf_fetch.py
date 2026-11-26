#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cf_fetch.py —— 普通 requests 优先，遇到 Cloudflare 挑战自动交给本地 FlareSolverr

用法（替换你代码里的 session.get 即可，返回的是真正的 requests.Response）：

    from cf_fetch import CFSession
    self.session = CFSession()                  # 代替 requests.Session()
    resp = self.session.get(url, timeout=30)    # 用法完全一样
    resp.raise_for_status(); resp.text

FlareSolverr 地址：环境变量 FLARESOLVERR_URL，默认 http://127.0.0.1:8191
(不在本机就 export FLARESOLVERR_URL=http://192.168.x.x:8191)

开关（三档），优先级：构造参数 > 环境变量 FLARESOLVERR_MODE > 默认 auto
    off     完全不用 FlareSolverr，行为和普通 requests.Session 一模一样
    auto    默认。先直连，只有被 CF 挑战拦住才求助 FlareSolverr
    always  不先直连，每个域名第一次就走 FlareSolverr 过盾（之后同域名复用 cookie）
    另外可用 FLARESOLVERR_HOSTS=a.com,b.com 指定“这些域名永远先过盾”，其余仍按当前档位
    例：  CFSession(mode="off")        或   FLARESOLVERR_MODE=always python xxx.py

工作流程：
  1. 先用 requests 直接请求（绝大多数链接走这条，速度不受影响）
  2. 返回 403/503 且内容像 CF 挑战页 -> 请求 FlareSolverr 过盾
  3. 把 FlareSolverr 拿到的 cookie(cf_clearance) + UA 记下来，同一域名后续请求
     直接用 requests + 这组 cookie，不再每次都开浏览器（freeclashnode 那种一个域名
     十几个文件的场景，只会过一次盾）
  4. 如果带 cookie 重放仍被拦（站点绑了 TLS 指纹），就退回用 FlareSolverr 返回的页面文本
"""
import html
import logging
import os
import re
from urllib.parse import urlparse

import requests

log = logging.getLogger("cf_fetch")

FS_URL = os.environ.get("FLARESOLVERR_URL", "http://127.0.0.1:8191").rstrip("/")
FS_TIMEOUT_MS = 60000
MODES = ("off", "auto", "always")
DEFAULT_MODE = os.environ.get("FLARESOLVERR_MODE", "auto").strip().lower()
FORCE_HOSTS = {h.strip() for h in os.environ.get("FLARESOLVERR_HOSTS", "").split(",") if h.strip()}

_CF_MARKERS = ("just a moment", "cf-chl", "challenge-platform", "cf-browser-verification",
               "attention required! | cloudflare", "enable javascript and cookies")


def is_cf_challenge(resp):
    """403/503 + (cf-mitigated 头 或 页面里有挑战特征) 才算挑战。
    注意：530/1016/1033 这类是源站/DNS 出错，过盾也没用，不会走这里。"""
    if resp.status_code not in (403, 429, 503):
        return False
    if resp.headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    head = resp.text[:6000].lower()
    return any(m in head for m in _CF_MARKERS)


_PRE = re.compile(r"<pre[^>]*>(.*)</pre>", re.S | re.I)


def unwrap_browser_text(page):
    """浏览器打开 txt/yaml/json 时会包一层 <html><body><pre>…</pre>，并做 HTML 转义。
    FlareSolverr 返回的就是这个，必须还原，否则节点解析会全部失败。"""
    m = _PRE.search(page)
    return html.unescape(m.group(1)) if m else page


def _make_response(url, status, text, headers=None):
    r = requests.Response()
    r.status_code = status
    r.url = url
    r._content = text.encode("utf-8")
    r.encoding = "utf-8"
    r.headers.update(headers or {})
    return r


class CFSession(requests.Session):
    def __init__(self, flaresolverr_url=None, mode=None, force_hosts=None):
        super().__init__()
        self.fs_url = FS_URL if flaresolverr_url is None else flaresolverr_url.rstrip("/")
        self.mode = (mode or DEFAULT_MODE).lower()
        if self.mode not in MODES:
            raise ValueError(f"mode 必须是 {MODES} 之一，收到 {self.mode!r}")
        if not self.fs_url:                  # 地址为空等价于 off
            self.mode = "off"
        self.force_hosts = set(force_hosts) if force_hosts is not None else set(FORCE_HOSTS)
        self.cf_hosts = {}          # host -> UA（已经过过盾的域名）
        self._fs_dead = False       # FlareSolverr 连不上就本次运行不再尝试

    # ---------- 对外：和 requests.Session.get 一样 ----------
    def get(self, url, **kw):
        host = urlparse(url).netloc
        headers = dict(kw.pop("headers", None) or {})
        if self.mode == "off":
            return super().get(url, headers=headers, **kw)
        if host in self.cf_hosts:                       # 这个域名已经过盾，沿用同一个 UA
            headers["User-Agent"] = self.cf_hosts[host]

        # 该域名是否要“不先直连、直接过盾”
        must_solve = (host not in self.cf_hosts
                      and (self.mode == "always" or host in self.force_hosts))
        resp = None
        if not must_solve:
            resp = super().get(url, headers=headers, **kw)
            if not is_cf_challenge(resp):
                return resp

        if self._fs_dead:
            log.warning("FlareSolverr 不可用，直连: %s", url)
            return resp if resp is not None else super().get(url, headers=headers, **kw)
        log.info("交给 FlareSolverr (%s): %s", "强制" if must_solve else "遇到 CF 挑战", url)
        solved = self._solve(url, kw.get("timeout"))
        if solved is None:                               # 过盾失败 -> 退回直连结果
            return resp if resp is not None else super().get(url, headers=headers, **kw)
        ua = solved["userAgent"]
        for c in solved.get("cookies", []):
            self.cookies.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path", "/"))
        self.cf_hosts[host] = ua
        headers["User-Agent"] = ua

        # 带 cookie 重放，拿到原始字节（比浏览器渲染后的文本可靠）
        retry = super().get(url, headers=headers, **kw)
        if not is_cf_challenge(retry) and retry.status_code < 400:
            return retry
        # 重放失败（TLS 指纹绑定等），退回 FlareSolverr 自己拿到的页面
        text = unwrap_browser_text(solved.get("response", ""))
        return _make_response(url, solved.get("status", 200), text)

    # ---------- FlareSolverr ----------
    def _solve(self, url, timeout=None):
        try:
            r = requests.post(
                f"{self.fs_url}/v1",
                json={"cmd": "request.get", "url": url, "maxTimeout": FS_TIMEOUT_MS},
                timeout=FS_TIMEOUT_MS / 1000 + 15,
            )
            data = r.json()
        except Exception as e:
            self._fs_dead = True
            log.error("连不上 FlareSolverr (%s): %s —— 本次运行不再尝试", self.fs_url, e)
            return None
        if data.get("status") != "ok":
            log.error("FlareSolverr 失败: %s", data.get("message"))
            return None
        return data["solution"]