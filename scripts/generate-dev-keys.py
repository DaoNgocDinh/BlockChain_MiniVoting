"""Script chuẩn bị thư mục dữ liệu và khóa phát triển cho 4 validator.

Đảm bảo:
- 4 thư mục data/node1..data/node4 hoàn toàn độc lập (dùng chính đường dẫn đã chuẩn hóa từ config).
- Thư mục keys/ được tạo và bảo vệ bởi .gitignore.
- Không commit khóa bảo mật thật vào git repository.
"""

import sys
from pathlib import Path

project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from src.network.config import load_cluster_config  # noqa: E402


def main() -> None:
    config = load_cluster_config(project_root / "config" / "nodes.json", project_root=project_root)

    print("=" * 60)
    print("CHUẨN BỊ MÔI TRƯỜNG LƯU TRỮ VÀ KHÓA CHO 4 VALIDATOR")
    print("=" * 60)

    config.ensure_directories()

    for nid, node in config.nodes.items():
        print(f"[+] Thư mục dữ liệu {nid}: {node.data_dir} (DB: {node.db_path})")

    for nid, node in config.nodes.items():
        if not node.key_path.exists():
            node.key_path.write_text(
                f"# Dev key placeholder for {nid}. Replaced during genesis generation.\n",
                encoding="utf-8",
            )
            print(f"[+] Đã tạo placeholder khóa: {node.key_path}")
        else:
            print(f"[*] Khóa {nid} đã tồn tại: {node.key_path}")

    print("\nHoàn tất: Đã thiết lập xong 4 thư mục dữ liệu và đường dẫn khóa tách biệt.")


if __name__ == "__main__":
    main()
