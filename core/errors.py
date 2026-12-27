# core/errors.py


class StepError(Exception):
    """步驟無法完成。訊息直接顯示給使用者，由 run_all.py 判定該步驟失敗。"""
