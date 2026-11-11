"""Live gate components shared by HTML ingestion and browser page-state readers."""
import json

# grab_page._gate_assets and x_page_state.STATE_JS share these markers and liveness rules.
# Only orchestration components count; generic captcha widgets and jsd/main.js do not.
ASSETS = ('/cdn-cgi/challenge-platform/h/', '_cf_chl_opt', 'captcha-delivery.com/captcha')
ATTRS = (('script', 'src'), ('iframe', 'src'), ('link', 'href'),
         ('form', 'action'), ('img', 'src'))
EXEC_TYPES = ('', 'text/javascript', 'application/javascript', 'module',
              'text/ecmascript', 'application/ecmascript', 'text/jscript')


def live(node) -> bool:
    return node.find_parent('template') is None and (
        node.name != 'script' or str(node.get('type') or '').strip().lower() in EXEC_TYPES)


def has_assets(soup) -> bool:
    for tag, attr in ATTRS:
        for node in soup.find_all(tag):
            value = str(node.get(attr) or '').lower()
            if live(node) and any(marker in value for marker in ASSETS):
                return True
    return any(not node.has_attr('src') and live(node)
               and any(marker in (node.string or '').lower() for marker in ASSETS)
               for node in soup.find_all('script'))


ASSETS_JS = r'''(() => {
  const live = node => !node.closest('template') && (node.localName !== 'script'
    || __EXEC_TYPES__.includes((node.getAttribute('type') || '').trim().toLowerCase()));
  const matches = value => __ASSETS__.some(marker => (value || '').toLowerCase().includes(marker));
  return __ATTRS__.some(([tag, attr]) =>
    [...document.querySelectorAll(`${tag}[${attr}]`)].some(node =>
      live(node) && matches(node.getAttribute(attr))))
    || [...document.querySelectorAll('script')].some(node =>
      !node.hasAttribute('src') && live(node) && matches(node.textContent));
})()'''.replace('__EXEC_TYPES__', json.dumps(EXEC_TYPES)).replace(
    '__ASSETS__', json.dumps(ASSETS)).replace('__ATTRS__', json.dumps(ATTRS))


# ── 这一次响应自己的身份(关卡响应头)─────────────────────────────────────────
# 这一档问的是「对方这一次有没有把请求拦下来」,不是「这段文字在说什么」。它住在传输层
# (`fetching.request` 一拿到响应就问,认出来抛 `Gated`),不许放到格式分派的下游:响应
# 身份与正文格式无关,放在分派之后会被 Markdown / 专用原文那两条路绕过去。
#: 关卡决策响应头:出现即意味着这一次请求被拦下或被要求过关。
HEADERS = ('cf-mitigated',        # Cloudflare 只在真 mitigate 了这一次请求时才发
           'cf-chl-bypass',       # Cloudflare 关卡页自己带的
           'x-amzn-waf-action',   # AWS WAF 的 Challenge / CAPTCHA 动作
           'x-sucuri-block')      # Sucuri 只在拦下来时才发
#: 这句话两处用(`grab_page.verdict` 的 ①、`fetching.request` 认出关卡时),口径只有一份,
#: 所以表和话都住在这个文件里。
SAY_REPLY = '对方这一次把请求拦在了一道验证上（响应自己带着关卡标记）'


def response_reason(headers: dict | None) -> str:
    """这一次响应自己说它是一道关卡吗 —— 是就返回那半句话,否则空串。

    判据只有响应头,状态码一个都不算:没有关卡头的 429 是限流、503 是对方不可用,它们的
    话术在 `fetching.request`,说成「要过一道验证」会把人指错方向。
    「CDN 在场」的证据(`cf-ray`、`server: cloudflare`、`x-datadome: protected`)**不许进
    这张表**:正常文章的响应上也常态出现。只收「对方这次真的拦了才会发」的那几个。
    页面上的字不算。键按大小写不敏感比;值只要求非空,不枚举取值(新值没进表就会漏放)。
    """
    low = {str(k).lower(): str(v or '') for k, v in (headers or {}).items()}
    return SAY_REPLY if any(low.get(name, '').strip() for name in HEADERS) else ''
