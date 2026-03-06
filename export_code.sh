#!/usr/bin/env bash
# 将项目所有 Python 代码合并到一个文本文件
# 用法: bash export_code.sh [输出文件名]

OUTPUT="${1:-all_code.txt}"
ROOT="$(cd "$(dirname "$0")" && pwd)"

> "$OUTPUT"

find "$ROOT/backend" -name "*.py" | sort | while read -r filepath; do
    relpath="${filepath#$ROOT/}"
    echo "# ============================================================" >> "$OUTPUT"
    echo "# FILE: $relpath" >> "$OUTPUT"
    echo "# ============================================================" >> "$OUTPUT"
    cat "$filepath" >> "$OUTPUT"
    echo "" >> "$OUTPUT"
done

echo "已生成: $OUTPUT"
echo "包含文件数: $(grep -c '^# FILE:' "$OUTPUT")"
