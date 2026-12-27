# core/parallel.py
# 多執行緒併發。時間幾乎都花在等 API 回應，因此用標準庫的執行緒就足夠。
#
# 併發的單位是互不相關的工作（一個 chunk、一個角色、一個條目）；
# 同一個工作內部的多次請求仍依序進行，前綴快取才能命中。

import contextvars
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

import core.logger as log
import core.http_client as http_client
from core.config import get


def max_workers() -> int:
    return max(1, int(get("max_workers", 1) or 1))


def run(
    items: list[str],
    work: Callable[[str], Any],
    done: Callable[[str, Any], None] | None = None,
    *,
    desc: str,
    unit: str = "個",
):
    """
    對每個項目執行 work(item)，同時最多 max_workers 個。

    done(item, 結果) 固定在主執行緒依完成順序呼叫，寫入共用資料時不需要加鎖。
    中斷或發生例外時，會切斷進行中的請求並等所有執行緒結束才返回，
    不會留下在背景繼續寫檔的執行緒。
    """
    workers = min(max_workers(), len(items))
    if workers <= 1:
        for item in log.progress(items, desc=desc, unit=unit):
            result = work(item)
            if done:
                done(item, result)
        return

    log.info(f"同時處理 {workers} {unit}")

    first_error: list[BaseException] = []

    def labelled(item: str):
        log.set_label(item)
        try:
            return work(item)
        except http_client.Aborted:
            raise
        except BaseException as e:
            # 立刻通知其他執行緒，不等主執行緒發現，避免多送請求
            first_error.append(e)
            http_client.abort_all()
            raise

    try:
        with ThreadPoolExecutor(workers) as pool:
            try:
                # 每個工作使用獨立的 context，消耗統計的步驟名稱、日誌標籤才不會互相干擾
                futures = {
                    pool.submit(contextvars.copy_context().run, labelled, item): item
                    for item in items
                }
                for future in log.progress(
                    as_completed(futures), desc=desc, total=len(items), unit=unit,
                ):
                    result = future.result()
                    if done:
                        done(futures[future], result)
            except BaseException as e:
                log.warning("正在停止其他進行中的請求...")
                pool.shutdown(wait=False, cancel_futures=True)
                http_client.abort_all()
                if isinstance(e, http_client.Aborted) and first_error:
                    raise first_error[0] from None  # 回報真正的原因，而不是被連帶中止的
                raise
    finally:
        http_client.reset_abort()  # 此時所有執行緒都已結束
