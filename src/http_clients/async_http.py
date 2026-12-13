# -*- coding: utf-8 -*-
import asyncio
import httpx
from typing import Dict, Any
from .. import utils

OptionalStr = str | None
OptionalDict = Dict[str, Any] | None


async def async_req(
        url: str,
        proxy_addr: OptionalStr = None,
        headers: OptionalDict = None,
        data: dict | bytes | None = None,
        json_data: dict | list | None = None,
        timeout: int = 20,
        redirect_url: bool = False,
        return_cookies: bool = False,
        include_cookies: bool = False,
        abroad: bool = False,
        content_conding: str = 'utf-8',
        verify: bool = False,
        http2: bool = True
) -> OptionalDict | OptionalStr | tuple:
    if headers is None:
        headers = {}
    try:
        proxy_addr = utils.handle_proxy_addr(proxy_addr)
        client_kwargs: Dict[str, Any] = {
            "proxy": proxy_addr,
            "timeout": timeout,
            "verify": verify,
            "http2": http2,
        }
        if proxy_addr:
            client_kwargs["trust_env"] = False
        hard_timeout = max(float(timeout) + 3.0, 5.0)

        async def _do_request():
            async with httpx.AsyncClient(**client_kwargs) as client:
                if data or json_data:
                    return await client.post(url, data=data, json=json_data, headers=headers)
                return await client.get(url, headers=headers, follow_redirects=True)

        response = await asyncio.wait_for(_do_request(), timeout=hard_timeout)

        if redirect_url:
            return str(response.url)
        elif return_cookies:
            cookies_dict = {name: value for name, value in response.cookies.items()}
            return (response.text, cookies_dict) if include_cookies else cookies_dict
        else:
            resp_str = response.text
    except Exception as e:
        resp_str = str(e)

    return resp_str


async def get_response_status(url: str, proxy_addr: OptionalStr = None, headers: OptionalDict = None,
                              timeout: int = 10, abroad: bool = False, verify: bool = False, http2=False) -> bool:

    try:
        proxy_addr = utils.handle_proxy_addr(proxy_addr)
        client_kwargs: Dict[str, Any] = {
            "proxy": proxy_addr,
            "timeout": timeout,
            "verify": verify,
        }
        if proxy_addr:
            client_kwargs["trust_env"] = False
        hard_timeout = max(float(timeout) + 3.0, 5.0)

        async def _do_head():
            async with httpx.AsyncClient(**client_kwargs) as client:
                return await client.head(url, headers=headers, follow_redirects=True)

        response = await asyncio.wait_for(_do_head(), timeout=hard_timeout)
        return response.status_code == 200
    except Exception as e:
        print(e)
    return False
