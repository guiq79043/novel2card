# pipeline/02a_extract_characters.py
# 只擷取角色資料（流程見 core/extraction.py）
#
# 輸出：data/responses/characters/{chunk_name}.json

from core.extraction import run_extraction


def main():
    run_extraction("characters")


if __name__ == "__main__":
    main()
