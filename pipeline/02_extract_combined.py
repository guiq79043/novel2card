# pipeline/02_extract_combined.py
# 讀一次全文，同時擷取角色與世界書資料（流程見 core/extraction.py）
#
# 輸出位置與 02a、02b 完全相同，後續步驟不需要區分資料是怎麼擷取的。

from core.extraction import run_extraction


def main():
    run_extraction("characters", "world_entries")


if __name__ == "__main__":
    main()
