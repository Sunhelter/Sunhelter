// ==UserScript==
// @name         切换文档语言至简体中文
// @namespace    https://github.com/Sunhelter/LearningFile/blob/master/UserScript/Chang.en-us.to.zh-CN.js
// @version      1.0.0
// @description  自动将 Microsoft Learn / MDN 的英文、繁中或日文文档切换为简体中文（含 404 与防死循环检测）
// @author       Sunhelter
// @license      MIT
// @run-at       document-start
// @match        *://docs.microsoft.com/*
// @match        *://learn.microsoft.com/*
// @match        *://support.microsoft.com/*
// @match        *://azure.microsoft.com/*
// @match        *://developer.mozilla.org/*
// @exclude      *://learn.microsoft.com/*/answers/*
// @grant        none
// ==/UserScript==

(async () => {
    'use strict';

    // 需要自动转换的源语言前缀（不区分大小写）
    const SOURCE_LOCALES = ['en-us', 'en-gb', 'zh-tw', 'zh-hk', 'zh-mo', 'ja-jp'];
    // 按域名指定规范的目标语言段，未列出的默认使用 /zh-cn
    const SITE_LOCALE_MAP = {
        'developer.mozilla.org': '/zh-CN',
    };
    const PROBE_TIMEOUT_MS = 2500;
    const REDIRECT_COOLDOWN_MS = 5000;

    const { origin, hostname, pathname, search, hash } = window.location;
    const langPrefixRe = new RegExp(`^\\/(${SOURCE_LOCALES.join('|')})(?=\\/|$)`, 'i');

    if (!langPrefixRe.test(pathname)) return;

    const targetLocale = SITE_LOCALE_MAP[hostname] || '/zh-cn';
    const targetPath = pathname.replace(langPrefixRe, targetLocale);

    // 安全的 sessionStorage 包装，防止受限环境抛异常
    const getStore = (key) => {
        try { return sessionStorage.getItem(key); } catch { return null; }
    };
    const setStore = (key, val) => {
        try { sessionStorage.setItem(key, val); } catch { /* ignore */ }
    };

    // 1. 来源页就是同一篇中文文档：说明用户手动切回外文，或服务端无翻译回跳，直接放行
    if (document.referrer) {
        try {
            const ref = new URL(document.referrer);
            if (ref.hostname === hostname && ref.pathname.toLowerCase() === targetPath.toLowerCase()) {
                return;
            }
        } catch {
            // 忽略非法 referrer
        }
    }

    // 2. 本会话内已探测确认无中文页，直接跳过
    const skipKey = `__zh_skip_${hostname}${targetPath.toLowerCase()}`;
    if (getStore(skipKey) === '1') return;

    // 3. 冷却防循环：短时间内同一路径不重复跳转
    const guardKey = `__zh_redirect_${hostname}${pathname.toLowerCase()}`;
    if (Date.now() - Number(getStore(guardKey) || 0) < REDIRECT_COOLDOWN_MS) return;

    // 4. 异步探测目标中文页是否真实存在且未被服务端重定向回外文
    const probeTarget = async (url) => {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), PROBE_TIMEOUT_MS);

        try {
            let res = await fetch(url, {
                method: 'HEAD',
                credentials: 'same-origin',
                redirect: 'follow',
                signal: controller.signal,
            });

            // 兼容不支持 HEAD 的页面，降级为 GET 并立刻取消 body 下载
            if (res.status === 405) {
                res = await fetch(url, {
                    method: 'GET',
                    credentials: 'same-origin',
                    redirect: 'follow',
                    signal: controller.signal,
                });
                res.body?.cancel?.().catch(() => {});
            }

            if (!res.ok) return false;

            const finalPath = new URL(res.url).pathname.toLowerCase();
            const expectedPrefix = targetLocale.toLowerCase();
            return finalPath === expectedPrefix || finalPath.startsWith(`${expectedPrefix}/`);
        } catch {
            // 超时或网络异常时不打断当前阅读
            return null;
        } finally {
            clearTimeout(timer);
        }
    };

    const available = await probeTarget(`${origin}${targetPath}${search}`);

    if (available === true) {
        setStore(guardKey, String(Date.now()));
        window.location.replace(`${targetPath}${search}${hash}`);
    } else if (available === false) {
        setStore(skipKey, '1');
    }
})();
