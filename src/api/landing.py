"""根路径静态提示页。

避免浏览器直接访问后端端口时落入通用 404 JSON，用免鉴权、零数据库依赖、
零外链的轻量 HTML 告知用户后端已就绪，并引导使用客户端连接。
"""

from __future__ import annotations

import html
import json

from src.i18n.catalog import translate_for_display
from src.i18n.locale import DEFAULT_LANGUAGE, current_language
from src.service.system.status_service import resolve_backend_version

LANDING_HEADERS: dict[str, str] = {
    "X-Robots-Tag": "noindex, nofollow",
    "Cache-Control": "no-store",
}

_WIKI_BASE_URL = "https://tinypinglite.github.io/sakuramedia"

# 极简内联 SVG favicon，同时阻止浏览器额外发起 /favicon.ico 404 请求。
_FAVICON_DATA_URI = (
    "data:image/svg+xml,"
    "%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E"
    "%3Crect width='64' height='64' rx='16' fill='%236B2D2A'/%3E"
    "%3Cg fill='%23F7ECEB' transform='translate(32 32)'%3E"
    "%3Cellipse rx='5.2' ry='11.5' transform='rotate(0) translate(0 -12)'/%3E"
    "%3Cellipse rx='5.2' ry='11.5' transform='rotate(72) translate(0 -12)'/%3E"
    "%3Cellipse rx='5.2' ry='11.5' transform='rotate(144) translate(0 -12)'/%3E"
    "%3Cellipse rx='5.2' ry='11.5' transform='rotate(216) translate(0 -12)'/%3E"
    "%3Cellipse rx='5.2' ry='11.5' transform='rotate(288) translate(0 -12)'/%3E"
    "%3Ccircle r='3.6' fill='%23E9A29B'/%3E"
    "%3C/g%3E%3C/svg%3E"
)


def _text(catalog_key: str, *, locale: str) -> str:
    value = translate_for_display(catalog_key, locale=locale) or catalog_key
    return html.escape(value)


def _wiki_links(locale: str) -> tuple[str, str]:
    prefix = f"{_WIKI_BASE_URL}/zh-CN" if locale == DEFAULT_LANGUAGE else _WIKI_BASE_URL
    return f"{prefix}/download", f"{prefix}/guide/quick-start"


def render_landing_html() -> str:
    locale = current_language()
    download_url, quick_start_url = _wiki_links(locale)
    version = html.escape(resolve_backend_version())

    page_title = _text("landing.page_title", locale=locale)
    status_running = _text("landing.status_running", locale=locale)
    heading = _text("landing.heading", locale=locale)
    description = _text("landing.description", locale=locale)
    server_url_label = _text("landing.server_url_label", locale=locale)
    copy_label = _text("landing.copy", locale=locale)
    download_label = _text("landing.download_client", locale=locale)
    quick_start_label = _text("landing.quick_start", locale=locale)
    platforms_hint = _text("landing.platforms_hint", locale=locale)

    js_copy = json.dumps(
        translate_for_display("landing.copy", locale=locale) or "Copy",
        ensure_ascii=False,
    )
    js_copied = json.dumps(
        translate_for_display("landing.copied", locale=locale) or "Copied",
        ensure_ascii=False,
    )
    js_copy_failed = json.dumps(
        translate_for_display("landing.copy_failed", locale=locale) or "Copy manually",
        ensure_ascii=False,
    )

    return f"""<!DOCTYPE html>
<html lang="{html.escape(locale)}">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="robots" content="noindex, nofollow" />
  <meta name="color-scheme" content="light dark" />
  <title>{page_title}</title>
  <link rel="icon" type="image/svg+xml" href="{_FAVICON_DATA_URI}" />
  <style>
    :root {{
      --bg: #faf7f5;
      --card: #ffffff;
      --surface: #f4eeea;
      --border: #e6dcd7;
      --text: #1f1a18;
      --muted: #6c605b;
      --accent: #6b2d2a;
      --accent-hover: #572320;
      --accent-fg: #ffffff;
      --status-bg: #e9f6ee;
      --status-fg: #1d6b42;
      --status-dot: #22a05b;
      --shadow: 0 12px 36px rgba(31, 26, 24, 0.07);
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #141211;
        --card: #1d1918;
        --surface: #262120;
        --border: #362e2c;
        --text: #ece6e4;
        --muted: #a69994;
        --accent: #e9a29b;
        --accent-hover: #f0b5af;
        --accent-fg: #3b1310;
        --status-bg: rgba(45, 184, 110, 0.14);
        --status-fg: #7de0a8;
        --status-dot: #3cd07d;
        --shadow: 0 16px 44px rgba(0, 0, 0, 0.38);
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px 16px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
        "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      -webkit-font-smoothing: antialiased;
    }}
    .card {{
      width: 100%;
      max-width: 480px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 18px;
      padding: 28px;
      box-shadow: var(--shadow);
    }}
    .header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 20px;
    }}
    .brand {{
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 600;
      font-size: 16px;
      letter-spacing: -0.01em;
    }}
    .brand-icon {{
      width: 32px;
      height: 32px;
      border-radius: 9px;
      flex-shrink: 0;
    }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 5px 11px;
      border-radius: 999px;
      background: var(--status-bg);
      color: var(--status-fg);
      font-size: 12px;
      font-weight: 500;
      white-space: nowrap;
    }}
    .dot {{
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--status-dot);
    }}
    h1 {{
      margin: 0 0 10px;
      font-size: 20px;
      line-height: 1.35;
      font-weight: 600;
    }}
    .desc {{
      margin: 0 0 22px;
      font-size: 14px;
      line-height: 1.65;
      color: var(--muted);
    }}
    .url-block {{
      margin-bottom: 20px;
    }}
    .url-label {{
      display: block;
      margin-bottom: 8px;
      font-size: 12px;
      font-weight: 500;
      color: var(--muted);
    }}
    .url-row {{
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 6px 6px 6px 12px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 11px;
    }}
    .url-value {{
      flex: 1;
      min-width: 0;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 13px;
      color: var(--text);
      user-select: all;
    }}
    .copy-btn {{
      flex-shrink: 0;
      border: 1px solid var(--border);
      background: var(--card);
      color: var(--text);
      border-radius: 8px;
      padding: 7px 12px;
      font-size: 12px;
      font-weight: 500;
      cursor: pointer;
      transition: border-color 0.15s ease, opacity 0.15s ease;
    }}
    .copy-btn:hover {{
      border-color: var(--accent);
    }}
    .actions {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
    }}
    .btn {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      padding: 11px 14px;
      border-radius: 10px;
      font-size: 14px;
      font-weight: 500;
      text-decoration: none;
      transition: background-color 0.15s ease, border-color 0.15s ease;
    }}
    .btn-primary {{
      background: var(--accent);
      color: var(--accent-fg);
    }}
    .btn-primary:hover {{
      background: var(--accent-hover);
    }}
    .btn-secondary {{
      background: transparent;
      color: var(--text);
      border: 1px solid var(--border);
    }}
    .btn-secondary:hover {{
      border-color: var(--accent);
    }}
    .footer {{
      margin-top: 20px;
      padding-top: 14px;
      border-top: 1px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      font-size: 12px;
      color: var(--muted);
    }}
    .version {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      white-space: nowrap;
    }}
    @media (max-width: 440px) {{
      .card {{ padding: 22px 18px; }}
      .header {{ flex-wrap: wrap; }}
      .actions {{ grid-template-columns: 1fr; }}
      .footer {{ flex-direction: column; align-items: flex-start; gap: 6px; }}
    }}
  </style>
</head>
<body>
  <main class="card">
    <div class="header">
      <div class="brand">
        <img class="brand-icon" src="{_FAVICON_DATA_URI}" alt="" width="32" height="32" />
        <span>SakuraMedia</span>
      </div>
      <span class="badge"><span class="dot" aria-hidden="true"></span>{status_running}</span>
    </div>

    <h1>{heading}</h1>
    <p class="desc">{description}</p>

    <div class="url-block">
      <span class="url-label">{server_url_label}</span>
      <div class="url-row">
        <code id="server-url" class="url-value">http://&lt;host&gt;:38000</code>
        <button id="copy-btn" class="copy-btn" type="button">{copy_label}</button>
      </div>
    </div>

    <div class="actions">
      <a class="btn btn-primary" href="{download_url}" target="_blank" rel="noopener noreferrer">{download_label}</a>
      <a class="btn btn-secondary" href="{quick_start_url}" target="_blank" rel="noopener noreferrer">{quick_start_label}</a>
    </div>

    <div class="footer">
      <span>{platforms_hint}</span>
      <span class="version">{version}</span>
    </div>
  </main>

  <script>
    (function () {{
      var urlEl = document.getElementById("server-url");
      var btn = document.getElementById("copy-btn");
      var origin = window.location.origin;
      if (origin && origin !== "null") {{
        urlEl.textContent = origin;
      }}
      var defaultLabel = {js_copy};
      var copiedLabel = {js_copied};
      var failedLabel = {js_copy_failed};
      var resetTimer = null;

      function setButtonLabel(label) {{
        btn.textContent = label;
        clearTimeout(resetTimer);
        resetTimer = setTimeout(function () {{
          btn.textContent = defaultLabel;
        }}, 2000);
      }}

      function fallbackCopy(text) {{
        var area = document.createElement("textarea");
        area.value = text;
        area.setAttribute("readonly", "");
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.select();
        var ok = false;
        try {{
          ok = document.execCommand("copy");
        }} catch (e) {{
          ok = false;
        }}
        document.body.removeChild(area);
        return ok;
      }}

      btn.addEventListener("click", function () {{
        var text = urlEl.textContent || "";
        if (navigator.clipboard && window.isSecureContext) {{
          navigator.clipboard.writeText(text).then(
            function () {{ setButtonLabel(copiedLabel); }},
            function () {{ setButtonLabel(fallbackCopy(text) ? copiedLabel : failedLabel); }}
          );
          return;
        }}
        setButtonLabel(fallbackCopy(text) ? copiedLabel : failedLabel);
      }});
    }})();
  </script>
</body>
</html>
"""
