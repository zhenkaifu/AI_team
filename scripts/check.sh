#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

export AITEAM_DISABLE_CENTRAL_ERROR_LOG=1

echo "==> [1/3] Python 语法编译检查..."
python3 -m py_compile run.py web.py tests/test_*.py

echo "==> [2/3] 前端 ui/index.html 内联 JS 语法检查..."
if command -v node >/dev/null 2>&1; then
  python3 - <<'PY'
import pathlib, re, subprocess, tempfile

html = pathlib.Path("ui/index.html").read_text(encoding="utf-8")
scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
assert scripts, "ui/index.html 中未找到 <script> 标签"
with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
    tf.write("\n".join(scripts))
    tmp_path = pathlib.Path(tf.name)
try:
    res = subprocess.run(["node", "--check", str(tmp_path)], capture_output=True, text=True)
    if res.returncode != 0:
        print(res.stderr)
        raise SystemExit(res.returncode)
finally:
    tmp_path.unlink(missing_ok=True)
print("    ui/index.html JS 语法检查通过")
PY
else
  echo "    (本机未安装 node，跳过 JS 语法检查)"
fi

echo "==> [3/3] 运行全仓库单元测试 + AST 巡检 + 10 场景端到端工作流试车场..."
python3 -m unittest discover -s tests -v

echo ""
echo "✅ AI Team 全量质检 100% 通过！"
