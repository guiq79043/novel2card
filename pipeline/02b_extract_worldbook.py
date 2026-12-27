# pipeline/02b_extract_worldbook.py
# 只擷取世界書資料（流程見 core/extraction.py）
#
# 輸出：data/responses/worldbook/{chunk_name}.json

from core.extraction import run_extraction


def main():
    run_extraction("world_entries")


if __name__ == "__main__":
    main()
