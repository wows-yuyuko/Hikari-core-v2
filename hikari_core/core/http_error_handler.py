"""统一的 yuyuko HTTP 请求异常处理装饰器。

将所有重复的 try/except (TimeoutError/ConnectTimeout → PoolTimeout → Exception)
模式集中到一处，通过装饰器参数区分不同的 recreate_client 函数。
"""

import json
import inspect
import traceback
from asyncio.exceptions import TimeoutError
from functools import wraps
from typing import Any, Callable, List, Optional, Union

from httpx import ConnectTimeout, PoolTimeout
from loguru import logger

from .http_client import (
    recreate_client_default,
    recreate_client_wg,
    recreate_client_yuyuko,
)
from .model import Hikari_Model

# 字符串名 → recreate 函数的映射
_RECREATE_REGISTRY: dict[str, Callable] = {
    "yuyuko": recreate_client_yuyuko,
    "default": recreate_client_default,
    "wg": recreate_client_wg,
}


def _get_hikari(func: Callable, args: tuple, kwargs: dict) -> Optional[Hikari_Model]:
    """从函数参数中提取 Hikari_Model 实例。"""
    # 最快路径：第一个位置参数
    if args and isinstance(args[0], Hikari_Model):
        return args[0]
    # 命名参数
    if "hikari" in kwargs and isinstance(kwargs["hikari"], Hikari_Model):
        return kwargs["hikari"]
    # 兜底：签名检查
    try:
        sig = inspect.signature(func)
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        for value in bound.arguments.values():
            if isinstance(value, Hikari_Model):
                return value
    except (TypeError, ValueError):
        pass
    return None


def handle_yuyuko_errors(
    recreate_func: Union[str, Callable, List[Union[str, Callable]]] = "yuyuko",
    timeout_message: str = "请求超时了，请过会儿再尝试哦~",
    pool_timeout_message: str = "连接池异常，请尝试重新查询~",
    exception_message: str = "wuwuwu出了点问题，请联系麻麻解决",
    include_exception: bool = True,
) -> Callable:
    """为 yuyuko HTTP 请求函数添加统一的异常处理。

    用法::

        @handle_yuyuko_errors()
        async def get_ShipInfo(hikari: Hikari_Model) -> Hikari_Model:
            ...

        @handle_yuyuko_errors(recreate_func="default")
        async def get_help(hikari: Hikari_Model) -> Hikari_Model:
            ...

        @handle_yuyuko_errors(recreate_func=["default", "wg"])
        async def get_latest_info(server, account_id):
            ...

    Args:
        recreate_func: 发生 PoolTimeout 时要重建的客户端连接池。
            可传字符串 ``"yuyuko"`` / ``"default"`` / ``"wg"``，
            一个可调用对象，或它们的列表（重建多个客户端）。
        timeout_message: TimeoutError / ConnectTimeout 时的错误消息。
        pool_timeout_message: PoolTimeout 时的错误消息。
        exception_message: 其他异常时的错误消息前缀。
        include_exception: 是否在消息后追加异常信息。

    Returns:
        装饰后的异步函数。
    """
    # 统一为列表
    raw: list = [recreate_func] if not isinstance(recreate_func, list) else recreate_func
    recreate_funcs: list[Callable] = []
    for item in raw:
        if isinstance(item, str):
            fn = _RECREATE_REGISTRY.get(item)
            if fn is None:
                raise ValueError(
                    f"未知的客户端 '{item}'，可选: {list(_RECREATE_REGISTRY)}"
                )
            recreate_funcs.append(fn)
        elif callable(item):
            recreate_funcs.append(item)
        else:
            raise TypeError(f"recreate_func 须为 str 或 callable，收到 {type(item)}")

    def decorator(func: Callable) -> Callable:
        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await func(*args, **kwargs)
            except (TimeoutError, ConnectTimeout):
                logger.warning(traceback.format_exc())
                hikari = _get_hikari(func, args, kwargs)
                if hikari is not None:
                    return hikari.error(timeout_message)
                raise
            except PoolTimeout:
                for recreate in recreate_funcs:
                    await recreate()
                logger.info("连接池已重新创建")
                hikari = _get_hikari(func, args, kwargs)
                if hikari is not None:
                    return hikari.error(pool_timeout_message)
                raise
            except Exception as e:
                logger.error(traceback.format_exc())
                hikari = _get_hikari(func, args, kwargs)
                if hikari is not None:
                    msg = (
                        f"{exception_message}\n{e}"
                        if include_exception
                        else exception_message
                    )
                    return hikari.error(msg)
                raise

        return wrapper

    return decorator


def _response_text(resp) -> str:
    """取响应正文（容错：bytes / str / 没有 content 的桩对象）。"""
    raw = getattr(resp, 'content', None)
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode('utf-8', errors='replace')
    if raw is not None:
        return str(raw)
    return str(getattr(resp, 'text', '') or '')


def parse_response(resp) -> dict:
    """把响应体解析成 dict（替代裸 json.loads），保证 code / message 可读。

    - 非 JSON / 非对象（网关错误页、空响应）→ 用 HTTP 状态 + 正文片段构造错误结构；
    - 对象缺 code（如 Spring @Validated 400 的 status/error/path）→ 用 HTTP 状态补齐；
    - 对象缺 message → 依次退到 error / detail / 正文片段。
    """
    status = getattr(resp, 'status_code', None)
    text = _response_text(resp)
    try:
        data = json.loads(text)
    except Exception:
        data = None
    if not isinstance(data, dict):
        return {
            'code': status if isinstance(status, int) else 0,
            'message': f'非 JSON 响应(HTTP {status}): {text[:200]}',
            'data': None,
        }
    if 'code' not in data:
        data['code'] = status if isinstance(status, int) else 0
    if not data.get('message'):
        data['message'] = str(data.get('error') or data.get('detail') or f'HTTP {status} 响应无 message: {text[:200]}')
    data.setdefault('data', None)
    return data


def fail_response(hikari: Hikari_Model, resp, result: dict, url: str = '') -> Hikari_Model:
    """非成功响应统一收口：打 error 日志（URL / HTTP / code / message / 正文）并返回 failed。"""
    status = getattr(resp, 'status_code', None)
    message = str(result.get('message') or f'HTTP {status} 请求失败')
    logger.error(
        f'yuyuko 请求失败 url={url} http={status} code={result.get("code")} '
        f'message={message} body={_response_text(resp)[:500]}'
    )
    return hikari.failed(message)
