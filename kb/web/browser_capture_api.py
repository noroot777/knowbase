from __future__ import annotations

import hmac
import io
import zipfile
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from kb import browser_capture as capture, pipeline

router = APIRouter()
ROOT = Path(__file__).resolve().parents[2]


def local(request: Request) -> None:
    if (request.client is None or request.client.host not in ('127.0.0.1', '::1')
            or request.url.hostname not in ('127.0.0.1', 'localhost', '::1')):
        raise HTTPException(403, '浏览器补抓只允许本机回环地址访问')


def app_access(request: Request) -> None:
    local(request)
    origin = request.headers.get('origin')
    expected = f'{request.url.scheme}://{request.url.netloc}'
    if ((origin and origin != expected)
            or request.headers.get('sec-fetch-site', 'none') not in ('none', 'same-origin')):
        raise HTTPException(403, '请从本机知识库页面操作，拒绝站外请求')


def extension_access(request: Request) -> None:
    local(request)
    supplied = request.headers.get('authorization', '')
    if not supplied.startswith('Bearer ') or not supplied[7:].isascii() or not hmac.compare_digest(
            supplied[7:], capture.pairing_key()):
        raise HTTPException(401, '尚未配对或配对密钥不正确，请在知识库采集页重新复制密钥')
    origin = request.headers.get('origin', '')
    if origin and not origin.startswith('chrome-extension://'):
        raise HTTPException(403, '此端点仅供已配对的浏览器扩展使用')


def invoke(action, *args):
    try:
        return action(*args)
    except LookupError as error:
        raise HTTPException(404, str(error)) from None
    except ValueError as error:
        raise HTTPException(409, str(error)) from None


EXTENSION_DIR = ROOT / 'kb/static/browser-extension/knowbase-capture'


@router.get('/api/browser-capture/setup', dependencies=[Depends(app_access)])
def setup():
    """装扩展这一步只要知道一件事:装哪个目录。

    给的是仓库里那个目录的绝对路径(「加载已解压的扩展程序」直接指到它,改完代码点一次
    「重新加载」就生效);ZIP 留给「浏览器不在这台机器上」的情形。

    这里不回答「配过没有」:服务端只知道密钥存在、有人拿着密钥来过,不知道此刻这个浏览器的
    配对状态;那一问由扩展自己在页面上回答(`present.js`)。
    """
    return {'extension_dir': str(EXTENSION_DIR)}


@router.get('/api/browser-capture/extension.zip', dependencies=[Depends(app_access)])
def extension_download():
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as bundle:
        for name in ('manifest.json', 'popup.html', 'popup.css', 'popup.js', 'api.js',
                     'extract.js', 'present.js', 'x_capture.js', 'x_article_read.js', 'README.md'):
            bundle.write(EXTENSION_DIR / name,
                         'knowbase-capture/' + name)
    return Response(archive.getvalue(), media_type='application/zip',
                    headers={'Content-Disposition': 'attachment; filename="knowbase-capture.zip"'})


@router.get('/api/browser-capture/pairing', dependencies=[Depends(app_access)])
def pairing(request: Request):
    if request.headers.get('sec-fetch-site') != 'same-origin':
        raise HTTPException(403, '请在知识库的采集抽屉里主动显示配对密钥')
    return Response(content='{"key":"' + capture.pairing_key() + '"}',
                    media_type='application/json', headers={'Cache-Control': 'no-store'})


@router.get('/api/browser-capture/target/{key}', dependencies=[Depends(app_access)])
def capture_target(key: str):
    return invoke(capture.item_state, key)


class IntentRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    key: str = Field(min_length=1, max_length=100)
    page_url: str = Field(min_length=1, max_length=4096)


@router.post('/api/browser-capture/intents', dependencies=[Depends(app_access)])
def create_intent(body: IntentRequest):
    return invoke(capture.create, body.key, body.page_url)


@router.get('/api/browser-capture/intents/{identity}', dependencies=[Depends(app_access)])
def intent_status(identity: str):
    return invoke(capture.get, identity)


@router.delete('/api/browser-capture/intents/{identity}', dependencies=[Depends(app_access)])
def cancel_intent(identity: str):
    return invoke(capture.cancel, identity)


#: 这颗按钮只跑这两段,页面、确认框和下面那句回执必须跟这份清单一致。
#:
#: `extract`(条目化提取)不在里面:它的队列(`kb.extract.pending_docs`)没有来源参数、按全库
#: 取数,一颗开在某一篇文章页上的按钮不该买下全库那一轮模型调用。`export` 认 `crawl_filter`
#: (只有这一类来源),`index` 是整个 vault 的增量比对、不调模型。要提取到同步中心的起跑弹窗
#: 里勾(见 `docs/decisions/sync-entry.md`);这一篇的 `extract_stale=1` 还在,下一轮同步会重提。
CONTINUE_STAGES = ('export', 'index')


@router.post('/api/browser-capture/intents/{identity}/continue', dependencies=[Depends(app_access)])
def continue_processing(identity: str):
    intent = invoke(capture.saved, identity)
    if not intent:
        raise HTTPException(409, '正文尚未补入，不能启动导出与索引')
    reasons: list[str] = []
    run = pipeline.start_pipeline(list(CONTINUE_STAGES),
                                  crawl_filter={'channel': intent['kind']}, refused=reasons)
    if not run:
        raise HTTPException(409, reasons[0] if reasons else '管道正忙，正文已保留，请稍后再执行')
    # 这一句会原样显示在页面的 `#run-note` 上,所以只说「起了哪两段、钱花在哪」;
    # 完整的射程说明在页面那块警告里,别在这里再抄一遍。
    return {'run': run, 'detail': '已启动导出与索引：本篇使用已补正文；同类来源其他待办会一起导出，'
                                  '可能联网补抓并调用翻译模型；索引会检查全库。'
                                  '条目化提取不在这一步，等下一轮同步。结果以同步中心为准'}


@router.get('/api/browser-capture/pending', dependencies=[Depends(extension_access)])
def extension_pending():
    return {'intents': capture.pending()}


class HereRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    url: str = Field(min_length=1, max_length=4096)
    #: 人点过「这一页就是这一篇」之后带回来的待办 id(`/here/adopt` 交回的)。不是可选的优化:
    #: 丢掉它,下一问只能在同页的几个待办里代选,选错就是把这一页的正文写进另一篇
    #: (见 `capture.here`)。
    intent_id: str = Field(default='', max_length=100)
    #: 标签的标题。只拿来在「这一页不在库里」时找像它的候选(`browser_capture_alike`),不参与
    #: 准入。超长就截,不拒:长度不由我们定,拒成 422 会让扩展连「能做什么」都问不出来。
    title: str = ''

    @field_validator('title', mode='before')
    @classmethod
    def _clip_title(cls, value):
        return value[:1000] if isinstance(value, str) else value


@router.post('/api/browser-capture/here', dependencies=[Depends(extension_access)])
def here(body: HereRequest):
    """扩展打开时问一次:我站着这一页,此刻能做什么(见 `capture.here`)。

    POST 而不是 GET:正文还欠着的那一档会顺手把待办建好(`create` 幂等,同一(条目, 页面)上
    已有 pending 就复用)。带上 `intent_id` 就是「我已经点过要哪一篇了」:这一问到 `precheck` /
    `upload` 之间那个身份要一路不掉,中途重选可能把正文写进另一篇,不可恢复。
    """
    return invoke(capture.here, body.url, body.intent_id, body.title)


@router.post('/api/browser-capture/here/adopt', dependencies=[Depends(extension_access)])
def adopt_here(body: IntentRequest):
    """「等着的那个待办指着另一个地址,而我正站的这一页就是那一篇」。

    和采集抽屉里那颗「改用这个地址」是同一个动作、同一个 `create`(旧待办由服务端顶掉)。
    这不是放行:改用要人点,正文照旧要过 `_admit_*` 全套。交回的那个待办是「他选了哪一篇」的
    身份凭证,调用方必须接住。
    """
    return invoke(capture.create, body.key, body.page_url)


#: 传输上限,不是判据:「正文够不够」只有 `capture._admit_body` 一份。留宽一截,
#: 越界时回的才是那句能照着做的中文,而不是 pydantic 的英文校验话。
_TRANSPORT_BODY = capture.MAX_BODY * 2
_METHOD_PATTERN = '^(' + '|'.join(capture.METHODS) + ')$'


class PrecheckRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    intent_id: str = Field(min_length=1, max_length=100)
    page_url: str = Field(min_length=1, max_length=4096)
    body: str = Field(default='', max_length=_TRANSPORT_BODY)
    method: str = Field(pattern=_METHOD_PATTERN)


@router.post('/api/browser-capture/precheck', dependencies=[Depends(extension_access)])
def precheck(body: PrecheckRequest):
    """扩展在读页之前和渲染预览之前各问一次:这一页、这一份正文写得了吗。

    判据与 `upload` 同一组(`capture._admit_*`),这里只是不落库;扩展自己不许再判网址、长度或
    条目版本。
    """
    return invoke(capture.precheck, body.intent_id, body.page_url, body.body, body.method)


class UploadRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    intent_id: str = Field(min_length=1, max_length=100)
    page_url: str = Field(min_length=1, max_length=4096)
    title: str = Field(max_length=1000)
    body: str = Field(min_length=1, max_length=_TRANSPORT_BODY)
    method: str = Field(pattern=_METHOD_PATTERN)


@router.post('/api/browser-capture/upload', dependencies=[Depends(extension_access)])
def upload(body: UploadRequest):
    """把读到的正文写回原条目。

    准入全在 `capture.save` 里判:正文够不够(`_admit_body`)、是不是指定的那一页
    (`_admit_page`)、条目还是绑定的那一版吗(`_admit_item`),连同 UPDATE 自己 WHERE 里的 CAS。
    不收「人已核对」这类由扩展自己签的证词(取舍见 `docs/decisions/browser-capture.md`)。
    """
    return invoke(capture.save, body.intent_id, body.page_url, body.title, body.body, body.method)
